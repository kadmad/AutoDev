# CLAUDE.md

Guidance for Claude Code (claude.ai/code) when working in this repository. See `README.md` for the user-facing overview.

## What This Project Does

AutoDev automates the software development lifecycle triggered by Zoho Projects tasks. It runs the Claude Code CLI as a subprocess to do the actual planning, coding and browser testing, then opens GitHub/GitLab PRs and keeps the Zoho task (status + comments) in sync. Everything runs locally on one machine: React UI → FastAPI → Redis/rq worker → `claude` subprocess, with PostgreSQL for state.

Repo root is `one_man_army/`; the app lives in `autodev/` (`backend/`, `frontend/`). Backend tests live in `backend/tests/` (`./venv/bin/python -m pytest -q` / `make test`; Redis must be running). Frontend has no unit tests: verify with `npx tsc --noEmit` + `npm run build` (`frontend/test-results/` is leftover Playwright output with no config).

## Running the Stack

Prereqs: Python 3.11+ (venv at `backend/venv`), Node 18+, PostgreSQL, Redis, `claude` CLI on PATH and logged in.

**Individual services (preferred when PostgreSQL/Redis are Homebrew services — current setup uses `postgresql@17`):**
```bash
# Infrastructure
brew services start postgresql@17
brew services start redis
createdb autodev_db            # first time only

# Backend (from autodev/backend/)
./venv/bin/uvicorn app.main:app --port 8000 --reload --reload-dir app --timeout-graceful-shutdown 5

# rq worker (separate terminal, from autodev/backend/)
OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES ./venv/bin/rq worker pipeline:default pipeline:agents --url redis://localhost:6379

# Frontend (from autodev/frontend/)
npm run dev
```

**First-time install:** `cd backend && python3 -m venv venv && ./venv/bin/pip install -r requirements.txt`; `cd frontend && npm install`; create `backend/.env` (see below).

**`./start.sh` / `make dev` caveat:** both run `docker compose up -d` (Postgres 15 as `autodev:autodev_password` on :5432, Redis 7), then start the backend (via `api_watchdog.sh`, which health-checks `/api/v1/setup/status` and restarts uvicorn), the worker, and Vite. That conflicts with a Homebrew Postgres already bound to :5432 and with the `.env` `DATABASE_URL` below. Both scripts copy `backend/.env.example` to `.env` if missing; that example carries the docker `DATABASE_URL` and no Zoho/GitHub keys. Use the individual commands above, or switch `DATABASE_URL` to the docker credentials.

**Ports:** Frontend 3000 · Backend 8000 · API docs http://localhost:8000/docs · health `GET /health`. A `{"completed": false}` from `GET /api/v1/setup/status` means no user exists yet — open the UI and go through `/setup`.

## Database

Local Homebrew PostgreSQL as the macOS user, no password. `backend/.env`:
```
DATABASE_URL=postgresql+asyncpg://kaushikdevmurari@localhost/autodev_db
```
(The default in `config.py` is the docker-compose credentials; `.env` overrides it.)

**Schema management:** `init_db()` (called from the FastAPI lifespan in `main.py`) runs `Base.metadata.create_all` and then a hard-coded list of `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` statements in `database.py`. **Alembic is scaffolded but unused.** When you add a column to an existing model you must also append an `ALTER TABLE ... IF NOT EXISTS` line to that list, otherwise existing databases won't get it (`create_all` never alters existing tables). `init_db()` also imports models explicitly — add new model modules there.

Reset: `dropdb autodev_db && createdb autodev_db`.

When adding a new SQLAlchemy model, import it in `app/workers/pipeline_worker.py` too so rq workers can resolve relationship strings (`User.git_configs` refers to `"GitConfig"` by string, so `models/git_config.py` must be imported somewhere or mapper configuration fails — the API imports it via `api/v1/github.py`, the worker imports it explicitly in `pipeline_worker.py`; `init_db()`'s import line omits it).

Tables: `users`, `zoho_configs`, `git_configs`, `projects`, `pipeline_runs`, `plans` (versioned), `agent_runs` (holds `claude_session_id`), `test_results` (`scenarios` JSON text), `merge_requests`.

## Backend Architecture

```
app/
├── main.py            — FastAPI app; CORS; api_router at /api/v1; task_assign, ws_router, github_webhook mounted at root
├── config.py          — pydantic-settings (.env; extra keys ignored)
├── database.py        — async engine, AsyncSessionLocal, get_db, init_db() (create_all + ALTERs)
├── dependencies.py    — get_current_user (JWT bearer, HS256), get_optional_user
├── api/
│   ├── task_assign.py       — POST /task-assign  (Zoho trigger; guarded by services/webhook_auth: X-AutoDev-Token or loopback-only)
│   ├── github_webhook.py    — POST /github-webhook (HMAC via GITHUB_WEBHOOK_SECRET; if unset → same guard as task-assign)
│   └── v1/                  — setup, users, projects, pipelines, plans, tests, gitlab, zoho, github, claude_setup, websocket
├── agents/            — orchestrator.py (state machine) + one agent per job (see below)
├── services/          — claude_service (CLI subprocess), redis_service (queue, cancel flag, run lock, pid registry, logs),
│                        zoho_service, github_service (git helpers), gitlab_service, crypto (Fernet), redaction,
│                        oauth_state, webhook_auth, reaper (stuck-run recovery)
├── models/ schemas/   — SQLAlchemy models / Pydantic schemas
└── workers/pipeline_worker.py — sync rq entry `run_pipeline(run_id, project_id)` → asyncio.run(orchestrator)
```

Auth model: single-user-ish. `POST /api/v1/setup` creates the first user + `ZohoConfig` and returns 409 afterwards; `POST /api/v1/login` thereafter. Passwords use `bcrypt` directly (in a threadpool). JWT subject = user id, 60 min default.

### Agents (`app/agents/`)

All extend `BaseAgent` (`base.py`: `publish_log`, `_create_agent_run`, `_record_agent_run`; return `AgentResult`).

| File | `agent_type` | Used for |
|---|---|---|
| `planner.py` | `planner` | Markdown plan incl. Playwright / manual / API test scenarios (Claude with `--allowedTools Read,Glob,Grep,Write,Edit`) |
| `monolithic_developer.py` | `monolithic_dev` | Single-directory projects |
| `backend_developer.py` / `frontend_developer.py` | `backend_dev` / `frontend_dev` | Split projects, run in parallel via `asyncio.gather` |
| `browser_test_agent.py` | `browser_test` | Claude + Playwright MCP (`npx @playwright/mcp@latest --headless`) against the per-run test server |
| `pr_creator.py` | `pr_creator` | Commit/push + open GitHub PR / GitLab MR |
| `zoho_updater.py` | — | Status/comment updates on the Zoho task (called via `_update_zoho` in the orchestrator) |
| `test_writer.py`, `test_runner.py`, `zoho_watcher.py` | — | **Not wired into the orchestrator** (legacy; the watcher's polling is unused — Zoho triggers via webhook) |

## Pipeline State Machine

```
task_received → planning → plan_review ⏸ → developing → testing ⏸ → creating_mr → pr_open ⏸ → completed
                                                                                    (any stage) → failed
                                                              PR closed unmerged → closed
```

Statuses actually written: `task_received, planning, plan_review, developing, testing, creating_mr, pr_open, completed, failed, closed`. (`mr_open` / `test_review` appear only in compatibility checks and the Zoho status map; the frontend `PipelineStages.tsx` uses `pr_open`.)

`orchestrator._orchestrate()` is a sequence of `if run.status == ...` blocks that falls through stage to stage until it hits a human gate (returns) or the end. Each rq job is one pass.

**Critical pattern — human gate re-enqueue:** The rq job exits at each `⏸` stage. When a human approves via the UI, the API endpoint must set the new status **and** call `enqueue_pipeline(run_id, project_id)`. Every endpoint in `plans.py` (approve/replan/refine) and `tests.py` (approve/skip/rework) that advances the pipeline, plus `pipelines.py` `resume`/`continue`, does this. Missing it silently stops the pipeline.

```python
from app.services.redis_service import enqueue_pipeline
enqueue_pipeline(str(run.id), str(run.project_id))   # queue "pipeline:default", job_timeout=3600
```

**Auto mode:** `human_intervention=False` (per project, copied to each run and toggleable via `PATCH /pipelines/{id}/human-intervention`) auto-approves the plan and skips the test gate unless Playwright scenarios fail; manual scenarios are dropped in auto mode.

### Workspace (multi-repo) projects
`project.workspace_file` (a `.code-workspace` file or a dir of repos) switches the orchestrator to workspace branches; everything lives in `services/workspace.py` + `orchestrator._do_workspace_development` / `_create_workspace_mrs`. Planning runs from the workspace root with `run_claude(add_dirs=…)` for all repos; the plan's `## Affected Repositories` picks repos (`select_affected_repos`); each gets a worktree under `settings.WORKSPACES_DIR/<run12>/<repo>` stored in `run.workspace_repos` (`worktree_path` = staging dir); one `MonolithicDeveloperAgent(workspace_repos=…)` session edits all; PRs are opened per *changed* repo (`MergeRequest.repo_name`, `repo_type='workspace'`), idempotently, and `_fail(cleanup=False)` keeps worktrees so a retry can finish missing PRs. The GitHub webhook matches PRs by `mr_url` first (all repos share the branch name) and completes the run only when every MR is resolved. `cleanup_run_resources`, `/diff`, `/resume`, `resolve_test_cwd` and claude-setup's repo allow-list are workspace-aware.

### Imported Zoho tasks
Status `imported` = saved, never enqueued, ignored by the reaper. `POST /pipelines/{id}/start` flips it to `task_received` + `enqueue_pipeline`. Import sources: `import-open` (`zoho_service.fetch_open_tasks`, filters open + assigned to the connected user, uses the project's Zoho portal/project only when BOTH are set), `import-url` (`parse_task_url` + `fetch_task`), and the project toggle `import_open_tasks` (frontend calls `import-open` once after save; manual = no fetch). Dedupe: any existing run for the same `zoho_task_id` in the project. The `/task-assign` webhook reports an imported task as waiting instead of starting it.

### Stage details worth knowing

- **Planning** — resumes a prior planner Claude session if one exists (`_get_resume_session_id`); stores a new versioned `Plan`; posts the plan to Zoho as a comment.
- **Developing** — pre-computes the branch name (`PRCreatorAgent.make_branch_name`), then creates a **git worktree** (`autodev/<12-char run id>` branch, path stored on `run.worktree_path`) so concurrent runs are isolated. **Dual-repo projects** (separate `frontend_repo_full_name` / `backend_repo_full_name`) skip worktrees and make a feature branch in each repo from `frontend_base_branch` / `backend_base_branch`. After agents finish, `_undo_agent_commits` resets any commits they made (changes stay uncommitted; PRCreator does the committing).
- **Testing** — parses scenarios out of the plan text (`_extract_scenarios_from_plan`, `_parse_api_scenarios_from_plan`). If the project has `server_start_command` + `server_port`, starts the app on a per-run port (`_get_run_port`) in the worktree, runs Playwright scenarios via `BrowserTestAgent`, API scenarios via curl (+ `mongosh` verification), and keeps the server alive for manual scenarios (pid in `/tmp/autodev-testpid-<run8>`). Without a server config these are marked skipped. `tests/retry-playwright` re-runs selected scenarios.
- **Creating MR** — kills the test server, loads the user's `GitConfig` (preferring `project.git_provider`), runs `PRCreatorAgent`, stores `MergeRequest` rows (one per repo for dual-repo, `repo_type`), moves to `pr_open`. If no git provider is configured → straight to `completed`.
- **PR open** — `github_webhook.py` flips the run to `completed` (merged) or `closed`; `POST /pipelines/{id}/mr/confirm-merge` does it manually (completes only when all MRs are merged).
- **Failure** — `_fail()` sets `failed` + `error_message`; token/usage-limit output is detected (`is_token_exhausted`, `extract_retry_hint`) and surfaced with a retry time. `continue` restores `current_stage` without deleting data; `resume` (from `planning`/`developing`/`testing`) deletes downstream data first.
- **Zoho sync** — `PIPELINE_STAGE_TO_ZOHO_STATUS` in `zoho_service.py` maps stages to Zoho status ids; `_update_zoho` posts comments at key stages.

## Live Log Streaming

`services/redis_service.py`:
1. **Redis list** `pipeline:logbuf:{run_id}` (2h TTL) — every `publish_log` / `publish_stage` appends here for replay
2. **Pub/sub** `pipeline:logs:{run_id}` and `pipeline:status:{run_id}` — live delivery
3. **User channel** `user:pipelines:{user_id}` via `publish_pipeline_event` — dashboard updates over `WS /ws/pipelines?token=<jwt>`

`WS /ws/pipeline/{run_id}?token=<jwt>` (root, not under `/api/v1`) requires a valid JWT and ownership of the run (close `4001` unauthenticated / `4003` not yours), then replays the buffer and subscribes live. `publish_log` redacts tokens/URL credentials before buffering. Agents call `self.publish_log(line)`; orchestrator code calls `publish_log(run_id, ...)` directly.

## Claude CLI Subprocess

`services/claude_service.py::run_claude()` runs `claude --print --dangerously-skip-permissions --output-format stream-json --verbose` (plus `--allowedTools` in plan mode, `--mcp-config`, `--resume <id>` / `--session-id <id>`). Returns `(output, exit_code, session_id)`.

- **`CLAUDECODE` env var is stripped** (`_clean_env()`) — otherwise nested `claude` calls are blocked when AutoDev itself is launched from Claude Code.
- **Prompt goes via stdin**, not as a positional arg — `--allowedTools` would otherwise swallow it.
- Spawned with `start_new_session=True` so the whole process group can be killed; stdout reader limit is 20 MB (Playwright screenshots).
- Session ids are saved on `agent_runs.claude_session_id` to resume after token exhaustion or user "continue".

## Cancel, locks, recovery (read before touching the worker/orchestrator)

- `pipeline_worker.run_pipeline` takes `pipeline:lock:{run_id}` (TTL 120 s, heartbeat thread every 30 s, `thread_local=False`); a duplicate job waits 45 s then skips. API `/continue` & `/resume` return 409 while the lock is held or the run is queued (`redis_service.queued_run_ids()`).
- Cancel = `set_cancelled` (Redis flag) + `kill_registered_processes` (every `run_claude(run_id=...)` registers its process group in `pipeline:pids:{run_id}`) + status `failed` / "Cancelled by user". The orchestrator raises `PipelineCancelled` from `_raise_if_cancelled` at stage starts and in `_transition`, and `_fail` rewrites the error to "Cancelled by user". `enqueue_pipeline` clears the flag, so any fresh enqueue (continue/resume/approve) starts clean.
- `services/reaper.py` (task started in `main.py` lifespan) fails orphaned worker-driven runs (no lock, not queued, stale `updated_at`). Human-gate statuses are never reaped.
- rq needs a **non-decoding** Redis connection (`rq_connection`); `redis_client` uses `decode_responses=True`. Never pass `redis_client` to rq.
- Test-server ports: `_get_run_port` skips `PROTECTED_PORTS` and `_kill_port` refuses them (and its own PID/parent).
- Worktrees start from the project's base branch (`_create_worktree(project_dir, run_id, base_branch)`), `.autodev_worktrees/` is added to `.git/info/exclude`. `commit_to_feature_branch` commits in place when already on the branch; otherwise it uses a uniquely-named stash (the stash is shared across worktrees). `resolve_test_cwd(run, project)` is the single source of truth for where tests/servers run.

## Security notes

- Tokens (GitConfig access/refresh, ZohoConfig, `Project.gitlab_token`) use `EncryptedText` (Fernet key = sha256(`ENCRYPTION_KEY`), stored `enc:v1:...`, legacy plaintext still readable). Never log them; use `services/redaction.redact()` for any text containing git output/URLs.
- OAuth callbacks require a signed `state` (`services/oauth_state.py`). Zoho `accounts-server` is only honoured if it matches `accounts.zoho.<known tld>`; refresh/userinfo derive the host from the config's `api_domain`.
- `claude-setup` endpoints only accept a `repo_dir` that equals one of the project's configured directories; plan/file *refine* calls run Claude with `disable_tools=True` (`--tools ""`) in an empty temp dir.
- LLM-written API-test scenarios are validated before use: HTTP method allow-list, URL must start with `/`, curl uses `--data-raw`, and mongosh checks only run for plain JSON filters + simple identifiers (`_normalise_mongo_filter`, embedded via `JSON.parse`).
- Playwright MCP is pinned (`PLAYWRIGHT_MCP_VERSION`); SQL logging is off unless `SQL_ECHO=True` and bind parameters are hidden.

## GitHub / GitLab / Zoho Integration

- **GitConfig** (`models/git_config.py`) — OAuth tokens per user per provider (unique `(user_id, provider)`). GitHub OAuth redirect: `http://localhost:3000/github-callback`; Zoho: `/zoho-callback` (both are frontend routes that POST the code to `/api/v1/{github,zoho}/auth/callback`).
- **`github_service.commit_to_feature_branch()` + `push_to_remote()`** use a token-embedded remote URL (GitHub: `https://{token}@github.com/{owner}/{repo}.git`; GitLab: `https://oauth2:{token}@host/...` from `GitLabService.get_project()["http_url_to_repo"]`) and git subprocesses in the run's worktree/project dir — it must be a git repo. GitLab now pushes the branch before opening the MR. Error text is redacted.
- **Zoho triggers:** `POST /task-assign?task_owner=&description=&task_id=&platform=zoho` (needs `X-AutoDev-Token` unless called from localhost; project resolved by Zoho project id → Zoho name → project name → first project) or `POST /api/v1/webhooks/zoho`. Tasks already running (same `zoho_task_id`) are ignored.
- **Claude setup** (`api/v1/claude_setup.py`, UI page `ClaudeSetup.tsx`) — generates/edits/pushes `CLAUDE.md` + `.claude/commands/*.md` for a *target* project's repo; generation status is in-memory only.
- Project fields that drive behavior: `monolithic_dir` | `backend_dir`/`frontend_dir`, `*_tech`, `base_branch`, `git_provider`, `repo_full_name`, `server_start_command`, `server_port`, `pr_checklist`, `human_intervention`, `zoho_*`.

## Frontend Architecture

Vite 7 + React 18 + React Router 7 + TypeScript + Tailwind (Node 20.19+). `vite.config.ts` serves on 3000 and proxies `/api` → `localhost:8000` and `/ws` → `ws://localhost:8000`. `frontend/.env` may set `VITE_BACKEND_URL` to bypass the proxy (`api.ts` then calls the backend directly, and `makeWsUrl()` derives the WS URL from it).

- **Routing (`App.tsx`)** — public: `/login`, `/setup`, `/zoho-callback`, `/github-callback`; with a token: `/`, `/projects`, `/projects/new`, `/projects/:id/edit`, `/projects/:id/claude-setup`, `/pipelines/:runId`, `/settings` inside `Layout`.
- **`AuthContext`** — JWT in `localStorage["autodev_token"]`, shared via context. Login state changes in `App.tsx` only propagate if this context is used; per-component `useState` for auth does not.
- **`services/api.ts`** — one axios instance with bearer interceptor; 401 → redirect to `/login` (except for the `/login` and `/setup` calls themselves, so their error messages stay visible); `apiErrorMessage()` formats FastAPI errors. Typed clients per area.
- **Key pages/components** — `Dashboard` (runs table, stats, trigger modal, live updates), `PipelineDetail` (stage tracker, plan review, test results, MR info, logs), `PlanReview`, `TestResults`, `LogStream` (always opens the WS on mount so history replays; green dot = live), `PipelineStages`, `ProjectForm`, `Settings` (Zoho/GitHub connections), `Setup` (3-step first-run wizard).
- Build: `npm run build` (`tsc && vite build`).

## Environment Variables (`backend/.env`, git-ignored)

```
DATABASE_URL=postgresql+asyncpg://<mac-user>@localhost/autodev_db
REDIS_URL=redis://localhost:6379
SECRET_KEY=...                    # JWT signing + OAuth state (min 32 chars)
ENCRYPTION_KEY=...                # token encryption at rest; changing it invalidates stored tokens
TASK_ASSIGN_SECRET=               # empty = local-only inbound endpoints; set = X-AutoDev-Token required
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=60
CORS_ORIGINS=http://localhost:3000
ZOHO_CLIENT_ID=...  ZOHO_CLIENT_SECRET=...  ZOHO_REDIRECT_URI=http://localhost:3000/zoho-callback
GITHUB_CLIENT_ID=...  GITHUB_CLIENT_SECRET=...  GITHUB_REDIRECT_URI=http://localhost:3000/github-callback
GITHUB_WEBHOOK_SECRET=...         # HMAC for /github-webhook; when empty the local-only/TASK_ASSIGN_SECRET guard applies
APP_ENV=development
DEBUG=True
SQL_ECHO=False                    # True = SQLAlchemy statement logging (very noisy)
# optional: ZOHO_ACCOUNTS_URL, PIPELINE_JOB_TIMEOUT=7200, STUCK_RUN_GRACE_SECONDS=300, PLAYWRIGHT_MCP_VERSION=0.0.87
```

Never commit real secrets; `.env` files are in `.gitignore`.

## Conventions / Gotchas

- Backend is fully async (SQLAlchemy asyncpg). The orchestrator opens its own `AsyncSessionLocal` sessions; after long operations (browser tests) use a fresh session and `await db.refresh(run)` because inner sessions don't update the outer `run` object.
- `uvicorn --reload` should watch only `app/` (`--reload-dir app`) so project worktrees/logs don't trigger reloads; add `--timeout-graceful-shutdown 5` (open WebSockets otherwise block reloads forever). Installing packages into `venv/` also triggers a reload.
- Logs: when started via `make dev`: `/tmp/autodev-{backend,worker,frontend}.log`; watchdog uses `/tmp/uvicorn.log`; per-run test server logs `/tmp/autodev-srv-<run8>.log`.
- `POST /pipelines/trigger` etc. return models with relationships: eager-load them (`db.refresh(run, attribute_names=["merge_requests"])`) or response validation raises `MissingGreenlet`.
- Dev DB state: a fresh DB has no users; the first `/setup` call creates the only account.
