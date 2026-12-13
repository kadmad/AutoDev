# AutoDev

AutoDev automates the software development lifecycle for tasks that arrive from **Zoho Projects**.
When a task is assigned, AutoDev drives the [Claude Code](https://claude.ai/code) CLI through a staged
pipeline — **plan → develop → test → open a PR** — pausing at human review gates, and keeps the Zoho
task (status + comments) in sync throughout. Everything runs locally on one machine.

```
Zoho task assigned ──► AutoDev ──► Claude plans ──► you review ──► Claude codes ──► tests ──► you review ──► GitHub/GitLab PR ──► merged ──► Zoho task done
```

## Contents

- [Architecture](#architecture)
- [How a pipeline works](#how-a-pipeline-works)
- [Prerequisites](#prerequisites)
- [Quick start (local)](#quick-start-local)
- [First-run setup in the UI](#first-run-setup-in-the-ui)
- [Configuration](#configuration)
- [Running services individually](#running-services-individually)
- [Project layout](#project-layout)
- [API overview](#api-overview)
- [Triggering a pipeline](#triggering-a-pipeline)
- [Troubleshooting](#troubleshooting)

## Architecture

```
                       ┌──────────────────────────┐
  Browser  ───────────►│ React + Vite  (:3000)    │
                       │  proxies /api and /ws    │
                       └────────────┬─────────────┘
                                    │
                       ┌────────────▼─────────────┐        ┌───────────────┐
  Zoho / GitHub ──────►│ FastAPI backend (:5001)  │◄──────►│ PostgreSQL    │
  webhooks             │  REST + WebSockets       │        │ (autodev_db)  │
                       └────────────┬─────────────┘        └───────────────┘
                                    │ enqueue job / pub-sub logs
                       ┌────────────▼─────────────┐
                       │ Redis                    │  rq queues + live log buffer
                       └────────────┬─────────────┘
                                    │
                       ┌────────────▼─────────────┐        ┌───────────────┐
                       │ rq worker                │───────►│ `claude` CLI  │
                       │  orchestrator + agents   │        │ (subprocess)  │
                       └──────────────────────────┘        └───────────────┘
```

| Component | Tech | Role |
|---|---|---|
| Frontend | React 18, TypeScript, Vite, Tailwind | Dashboard, project config, plan/test review, live logs |
| Backend API | FastAPI, async SQLAlchemy, asyncpg | Auth, CRUD, approval endpoints, webhooks, WebSockets |
| Worker | rq (Redis Queue) | Runs the async orchestrator, one job per pipeline step |
| Database | PostgreSQL | Users, projects, runs, plans, agent runs, tests, MRs |
| Redis | Redis | Job queues, log replay buffer, pub/sub for live updates |
| Claude | `claude` CLI subprocess | Does the real planning, coding, browser testing, PR text |

## How a pipeline works

### State machine

```
task_received → planning → plan_review ⏸ → developing → testing ⏸ → creating_mr → pr_open ⏸ → completed
                                                                                     │
                                          any stage ───────────────────────────► failed / closed
```

`⏸` = human gate. With a project/run flag **`human_intervention = false`** ("auto mode") the plan and
test gates are skipped automatically (the testing gate is still held if Playwright scenarios fail).

| Stage | What happens |
|---|---|
| `task_received` | Created by the Zoho webhook (`POST /task-assign`), the Zoho webhook (`/api/v1/webhooks/zoho`), or the UI "Trigger Pipeline" button. Zoho task is moved to *In Progress*. |
| `planning` | `PlannerAgent` runs Claude (read/search/write tools only) in the project directory and produces a markdown plan containing backend/frontend changes plus **Playwright**, **manual** and **API** test scenarios. |
| `plan_review` ⏸ | You approve, refine (feedback to the same Claude session) or re-plan in the UI. The plan is posted to Zoho as a comment. |
| `developing` | Creates an isolated **git worktree** (`autodev/<run-id>` branch) and runs developer agents: one `MonolithicDeveloperAgent`, or `BackendDeveloperAgent` + `FrontendDeveloperAgent` in parallel. Dual-repo projects skip worktrees and use a feature branch in each repo. Any commits the agents make are undone so the changes stay as working-tree edits. |
| `testing` ⏸ | Scenarios are extracted from the plan. If the project has a `server_start_command` + `server_port`, the app is started on a per-run port; `BrowserTestAgent` drives Playwright MCP through Claude for the Playwright scenarios, and API scenarios run via curl (+ MongoDB checks). Manual scenarios keep the server alive for you. You approve, skip, retry Playwright, or request rework (back to `developing`). |
| `creating_mr` | `PRCreatorAgent` commits, pushes the branch and opens a GitHub PR / GitLab MR whose description includes the plan, checklist and test results. If no git provider is configured the run goes straight to `completed`. |
| `pr_open` ⏸ | Waits for the PR to be merged. The **GitHub webhook** (`POST /github-webhook`) marks the run `completed` on merge or `closed` if closed unmerged, and mirrors review comments to the log/Zoho. |
| `completed` / `failed` | Terminal. Failed runs can be **continued** (keep data, resume the saved Claude session) or **resumed** from `planning` / `developing` / `testing` (clears later data). |

### Multi-repo projects (VS Code workspace)

Instead of a monolithic / frontend+backend directory, a project can point at a **`.code-workspace` file** (or a
directory that directly contains several repos). Each workspace folder is mapped to the git repo that contains it
(`app/services/workspace.py`; JSONC, relative paths and `uri` folders are handled). Then:

- **planning** — Claude runs from the workspace folder with `--add-dir` for every repo and must start its plan with
  `## Affected Repositories` (`- <repo> — why`). Plan file paths are written `<repo>/<path>`.
- **developing** — the affected repos (from that section; else repos named anywhere in the plan; else all) each get an
  isolated worktree/branch (`autodev/<run-id>`, based on the project's base branch if it exists there, otherwise the
  repo's default branch) under `~/.autodev/workspaces/<run-id>/<repo>/` (`WORKSPACES_DIR`). One Claude session edits
  all of them.
- **testing** — the server command runs from the staging directory, so use `cd <repo> && <start cmd>`.
- **creating_mr** — one PR/MR **per repository that actually changed**, on that repo's own `origin` (GitHub or GitLab
  detected from the remote). Retrying only creates the missing ones. The run completes when **all** PRs are merged.

### Importing existing Zoho tasks

Tasks that were assigned before AutoDev was connected can be brought in **without starting them**: they are saved as
runs with status `imported`, shown on the dashboard with a **Start** button, and only enter the pipeline
(`task_received → planning …`) when you start each one.

- **Auto / Manual toggle** on the project (*Zoho Project → Tasks already assigned to you*): *Auto-import* fetches
  your open tasks for the project's Zoho portal/project right after the project is saved; *Manual* fetches nothing.
- **By URL** (any time): Dashboard → *Import from Zoho* → paste a task URL
  (`…/portal/<p>#zp/projects/<id>/tasks/<id>`), or *Fetch all my open tasks*.
- Open = not completed/closed and assigned to the connected Zoho user. Re-importing skips tasks already in the project.
  API: `POST /pipelines/import-open`, `POST /pipelines/import-url`, `POST /pipelines/{id}/start`.

### Human-gate re-enqueue (important)

The rq job **exits** at every `⏸` stage. Approving in the UI must re-enqueue the job, otherwise the
pipeline silently stops:

```python
from app.services.redis_service import enqueue_pipeline
enqueue_pipeline(str(run.id), str(run.project_id))
```

### Cancel, duplicate protection and crash recovery

* **Cancel** (`POST /pipelines/{id}/cancel`) really stops the work: it sets a Redis cancel flag, `SIGKILL`s every
  `claude` process group registered for the run (`pipeline:pids:{run_id}`), stops the run's test server and removes
  its worktree. The orchestrator re-checks the flag before each stage and before every status transition, so a
  cancelled run can never be advanced afterwards. The run ends as `failed` with *"Cancelled by user"*; **Continue**
  or **Resume** clears the flag.
* **One job per run.** The worker takes a per-run Redis lock (`pipeline:lock:{run_id}`, 120 s TTL, heartbeat every
  30 s). A duplicate job waits up to 45 s and then skips itself; `/continue` and `/resume` return **409** while a job
  is running or queued.
* **Stuck-run reaper.** If the worker/machine dies mid-stage the row would stay in `developing` forever. A background
  task in the API (startup + every 5 min) fails runs in `task_received/planning/developing/creating_mr` that have no
  lock, are not in a queue and were last updated more than `STUCK_RUN_GRACE_SECONDS` (300) ago, with a message to
  press **Continue**.
* Claude calls have timeouts (`PIPELINE_JOB_TIMEOUT`, default 2 h per worker job).

### Live logs

Every agent log line is (1) appended to a Redis list `pipeline:logbuf:{run_id}` (2 h TTL, for replay) and
(2) published on `pipeline:logs:{run_id}`. The WebSocket `/ws/pipeline/{run_id}` replays the buffer on
connect and then streams live events, so logs are visible even when you open a run mid-way or after it
finished. **Both WebSockets need `?token=<jwt>`**: `/ws/pipeline/{run_id}` closes with code `4001` when the token is
missing/invalid and `4003` when the run belongs to another user. Log lines are scrubbed of tokens/credentials
(`services/redaction.py`) before they are buffered or streamed.

### Token / rate-limit handling

If Claude reports a usage/context limit the run fails with a clear message and the retry hint (e.g.
"resets 3:30am"). The Claude session id is stored on each `agent_runs` row so **Continue** resumes the same
session instead of starting over.

## Prerequisites

- macOS or Linux
- **Python 3.11+** (venv is created with `python3 -m venv`)
- **Node.js 18+** and npm
- **PostgreSQL** running locally — Homebrew (`brew install postgresql@17`) or the bundled Docker compose
- **Redis** running locally — Homebrew (`brew install redis`) or the bundled Docker compose
- **Claude Code CLI** (`claude`) installed and logged in — the worker shells out to it
- `git` (the worktree and branch logic shells out to it)
- Optional: Zoho Projects OAuth app, GitHub OAuth app, `npx` (for the Playwright MCP server), `mongosh` (API test DB checks)

## Quick start (local)

All commands from the `autodev/` directory.

```bash
# 1. Infrastructure (pick ONE)
brew services start postgresql@17 && brew services start redis     # Homebrew
#   or: docker compose up -d                                       # Docker (see note below)

# 2. Database (Homebrew Postgres, no password, owned by your macOS user)
createdb autodev_db

# 3. Backend dependencies + env
cd backend
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp -n .env.example .env     # then edit — see "Configuration" below (the example uses Docker DB credentials)
cd ..

# 4. Frontend dependencies
cd frontend && npm install && cd ..

# 5. Run everything
./start.sh          # infra via docker + backend watchdog + worker + frontend
# or: make dev      # same idea using the Makefile
```

Then open **http://localhost:3000** (API docs at http://localhost:5001/docs).

> **Homebrew vs Docker.** `start.sh` / `make dev` call `docker compose up`, which starts Postgres on
> `autodev:autodev_password` — that does **not** match a Homebrew-style `DATABASE_URL` in `backend/.env`.
> If you use Homebrew services, skip those scripts and run the three processes yourself
> ([below](#running-services-individually)). If you use Docker, set
> `DATABASE_URL=postgresql+asyncpg://autodev:autodev_password@localhost:5432/autodev_db`.

Tables are created automatically on backend startup (`init_db()`); there is no manual migration step.

## First-run setup in the UI

1. Visit http://localhost:3000 — with an empty database you are sent to **/setup**.
2. **Create account** (name, email, password) → `POST /api/v1/setup`. This only works once; afterwards use `/login`.
3. **Zoho details** (portal name, project id, optional webhook secret) → stored in `zoho_configs`.
4. **Connect** Zoho (OAuth → `/zoho-callback`) and GitHub (OAuth → `/github-callback`) from the setup flow or **Settings**.
5. **Projects → New project**: point at the local repo directory (monolithic, or separate frontend/backend dirs),
   tech stack, base branch, test command, optional `server_start_command` + `server_port` (needed for browser/API
   tests), git provider + `owner/repo`, linked Zoho project, and the `human_intervention` toggle.
6. Optional: **Projects → Claude setup** generates/edits `CLAUDE.md` and `.claude/commands/*.md` for the target repo and
   can push them to GitHub.
7. From the **Dashboard**, use **Trigger Pipeline** to run a task manually, or let Zoho trigger it (below).

## Configuration

`backend/.env` (read by `app/config.py`; unknown keys are ignored, `.env` is git-ignored):

```env
# Database — Homebrew Postgres as the local user (no password)
DATABASE_URL=postgresql+asyncpg://<your-mac-user>@localhost/autodev_db
REDIS_URL=redis://localhost:6379

# Security
SECRET_KEY=<random, 32+ chars>          # JWT signing + OAuth state
ENCRYPTION_KEY=<any long random string> # OAuth/GitLab tokens are Fernet-encrypted in the DB with a key derived
                                        # from this. Changing it makes stored tokens unreadable -> reconnect.
ALGORITHM=HS256
TASK_ASSIGN_SECRET=                     # see "Securing inbound endpoints" below
ACCESS_TOKEN_EXPIRE_MINUTES=60

# CORS
CORS_ORIGINS=http://localhost:3000

# Zoho OAuth
ZOHO_CLIENT_ID=...
ZOHO_CLIENT_SECRET=...
ZOHO_REDIRECT_URI=http://localhost:3000/zoho-callback

# GitHub OAuth
GITHUB_CLIENT_ID=...
GITHUB_CLIENT_SECRET=...
GITHUB_REDIRECT_URI=http://localhost:3000/github-callback
GITHUB_WEBHOOK_SECRET=...               # must match the secret set on the GitHub webhook

# App
APP_ENV=development
DEBUG=True
SQL_ECHO=False                          # True = log every SQL statement (bind parameters are always hidden)
# Optional: ZOHO_ACCOUNTS_URL (other data centres, e.g. https://accounts.zoho.in), PIPELINE_JOB_TIMEOUT,
# STUCK_RUN_GRACE_SECONDS, PLAYWRIGHT_MCP_VERSION (pinned @playwright/mcp used by browser tests)
```

**Secrets at rest:** GitHub/GitLab/Zoho tokens and a project's GitLab token are stored as `enc:v1:<fernet>`
(`models/types.py::EncryptedText`). Existing plaintext rows are still read and are re-encrypted the next time
they are written. API responses never include them.

### Securing inbound endpoints

`POST /task-assign`, `POST /api/v1/webhooks/zoho` (when no Zoho webhook secret header is sent) and
`POST /github-webhook` (when `GITHUB_WEBHOOK_SECRET` is empty) start pipelines that run Claude with permissions
skipped, so they are never open to the internet:

| `TASK_ASSIGN_SECRET` | Behaviour |
|---|---|
| empty (default) | **Local-only**: only direct loopback callers are accepted. Anything carrying proxy headers (`X-Forwarded-For`, `CF-Connecting-IP`, ...) or coming from another host gets **403**. Plain `curl localhost:5001/task-assign ...` keeps working. |
| set | Caller must send `X-AutoDev-Token: <secret>` (or `?token=<secret>`), otherwise **401**. Required as soon as you expose the API through a tunnel. |

GitHub deliveries use their HMAC signature (`GITHUB_WEBHOOK_SECRET`) and need no extra token. Re-deliveries for a
Zoho task that already has an unfinished pipeline are ignored.

**OAuth:** the GitHub/Zoho connect flows use a signed, 10-minute `state` bound to the user and provider; callbacks
without a valid state are rejected (CSRF). Zoho data centres other than `.com` are supported via the
`accounts-server` the redirect reports (only genuine `accounts.zoho.<tld>` hosts are accepted).

`frontend/.env` (optional): `VITE_BACKEND_URL=http://localhost:5001` makes the UI call the backend directly
instead of going through the Vite proxy (leave it unset to use the proxy).

## Running services individually

Open three terminals.

```bash
# Backend (from autodev/backend)
./venv/bin/uvicorn app.main:app --port 5001 --reload --reload-dir app --timeout-graceful-shutdown 5

# Worker (from autodev/backend) — the env var avoids a macOS fork crash
OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES ./venv/bin/rq worker pipeline:default pipeline:agents --url redis://localhost:6379

# Frontend (from autodev/frontend)
npm run dev
```

Useful Make targets: `make install`, `make dev`, `make backend`, `make worker`, `make frontend`,
`make infra-up|infra-down`, `make db-reset`, `make stop`, `make clean`.
(`make env` and `start.sh` copy `backend/.env.example` → `backend/.env` if missing. The example has the Docker `DATABASE_URL` and no Zoho/GitHub keys — add those yourself.)

Reset the database: `dropdb autodev_db && createdb autodev_db`.

Health checks: `curl localhost:5001/health` · `curl localhost:5001/api/v1/setup/status` (`{"completed": true}` once a user exists).

## Project layout

```
autodev/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app, CORS, routers, lifespan → init_db()
│   │   ├── config.py            # pydantic-settings (reads .env)
│   │   ├── database.py          # async engine, sessions, init_db() (create_all + ALTER ... IF NOT EXISTS)
│   │   ├── dependencies.py      # get_current_user (JWT bearer)
│   │   ├── api/
│   │   │   ├── task_assign.py   # POST /task-assign   (Zoho trigger, no JWT)
│   │   │   ├── github_webhook.py# POST /github-webhook (PR merged/closed/review events)
│   │   │   └── v1/              # setup, users, projects, pipelines, plans, tests, gitlab, zoho,
│   │   │                        # github, claude_setup, websocket
│   │   ├── agents/              # orchestrator.py + planner, *_developer, browser_test_agent,
│   │   │                        # pr_creator, zoho_updater (base.py = BaseAgent/AgentResult)
│   │   ├── services/            # claude_service (CLI subprocess), redis_service, zoho/github/gitlab clients
│   │   ├── models/              # SQLAlchemy models
│   │   ├── schemas/             # Pydantic request/response models
│   │   └── workers/pipeline_worker.py  # sync rq entry → asyncio.run(orchestrator)
│   ├── api_watchdog.sh          # restarts uvicorn if its health check hangs (used by start.sh)
│   ├── alembic/                 # scaffolding only — not used; schema is managed by init_db()
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── App.tsx              # routes (public: login/setup/OAuth callbacks; private: the rest)
│   │   ├── context/AuthContext  # JWT in localStorage (`autodev_token`)
│   │   ├── services/api.ts      # axios instance + typed API clients + makeWsUrl()
│   │   ├── pages/               # Dashboard, Projects, ProjectForm, PipelineDetail, PlanReview,
│   │   │                        # TestResults, Settings, ClaudeSetup, Setup, Login, *Callback
│   │   └── components/          # Layout, LogStream, PipelineStages, StatusBadge, PlanContent, ...
│   └── vite.config.ts           # port 3000; proxies /api → :5001 and /ws → ws://:5001
├── docker-compose.yml           # Postgres 15 + Redis 7 (alternative to Homebrew)
├── Makefile · start.sh
└── CLAUDE.md                    # guidance for Claude Code working in this repo
```

### Data model

`users` · `zoho_configs` · `git_configs` (OAuth tokens per user/provider) · `projects` ·
`pipeline_runs` · `plans` (versioned) · `agent_runs` (per agent, stores `claude_session_id`) ·
`test_results` · `merge_requests` (`repo_name` for workspace PRs). Workspace runs keep their per-repo worktrees in `pipeline_runs.workspace_repos` (JSON); `projects.workspace_file` and `projects.import_open_tasks` configure the two features above.

## API overview

All `/api/v1/*` routes require `Authorization: Bearer <jwt>` except `setup`, `login`, `setup/status` and the webhooks.
Interactive docs: http://localhost:5001/docs.

| Area | Endpoints |
|---|---|
| Auth | `POST /setup`, `POST /login`, `GET /setup/status`, `GET/PUT /users/me`, `GET/PUT /users/me/zoho` |
| Projects | `GET/POST /projects`, `GET/PUT/DELETE /projects/{id}`, `GET /projects/tech-stacks`, `POST /projects/workspace/preview`, `GET /projects/{id}/workspace` |
| Pipelines | `GET /pipelines`, `POST /pipelines/trigger`, `POST /pipelines/import-open`, `POST /pipelines/import-url`, `POST /pipelines/{id}/start`, `GET/DELETE /pipelines/{id}`, `cancel`, `resume`, `continue`, `archive`/`unarchive`, `bulk-*`, `human-intervention`, `logs`, `diff`, `test-server/{start,stop,status}` |
| Plan gate | `GET /pipelines/{id}/plan`, `plan/approve`, `plan/refine`, `plan/replan` |
| Test gate | `GET /pipelines/{id}/tests`, `tests/scenarios`, `tests/approve`, `tests/skip`, `tests/rework`, `tests/retry-playwright`, `tests/stop-playwright` |
| PR / MR | `GET /pipelines/{id}/mr`, `POST /pipelines/{id}/mr/confirm-merge` |
| Integrations | `/zoho/auth/*`, `/zoho/portals[...]`, `/github/auth/*`, `/github/repos`, `/projects/{id}/claude-setup/*` |
| Webhooks (root, no JWT; see *Securing inbound endpoints*) | `POST /task-assign`, `POST /github-webhook`, `POST /api/v1/webhooks/zoho` |
| WebSockets (root, `?token=<jwt>` required) | `/ws/pipeline/{run_id}`, `/ws/pipelines` |

## Triggering a pipeline

**From the UI:** Dashboard → *Trigger Pipeline*.

**From Zoho** (webhook/custom function on task assignment):

```
POST http://<host>:5001/task-assign?task_owner=<email>&description=<text>&task_id=<zoho task id>&platform=zoho
     (+ header  X-AutoDev-Token: <TASK_ASSIGN_SECRET>  whenever the request is not from localhost)
```

The owner is matched to an AutoDev user (by AutoDev email or linked Zoho email), then to a project by Zoho
project id → Zoho project name → AutoDev project name → the user's first project. For a public URL during local
development, tunnel with e.g. `cloudflared`.

**GitHub webhook:** repo → Settings → Webhooks → payload URL `http://<host>:5001/github-webhook`, content type
`application/json`, secret = `GITHUB_WEBHOOK_SECRET`, events: Pull requests, reviews, review comments, issue comments.

## Tests

```bash
cd autodev/backend && ./venv/bin/python -m pytest -q      # or: make test
```

Covers plan/scenario parsing, secret encryption + redaction, OAuth state, Zoho host allow-list, inbound-auth
guards, WebSocket auth, route order, Mongo/port helpers, git worktree/commit/push flow (temp repos) and the
cancel flag / run lock / process registry (needs the local Redis). Frontend: `npx tsc --noEmit` and `npm run build`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Backend fails on startup with a DB error | Postgres not running or `autodev_db` missing: `createdb autodev_db`; check `DATABASE_URL`. |
| Pipeline stays in `task_received` | The rq worker isn't running, or Redis is down (`redis-cli ping`). |
| Pipeline stops after you approve something | The approval endpoint didn't call `enqueue_pipeline` (see human-gate note). |
| Worker crashes on macOS with an Objective-C fork error | Start it with `OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES`. |
| Planner/developer fails immediately | `claude` not on the worker's `PATH` or not logged in; run `claude` once in a terminal. |
| Nested-Claude error | Handled — `CLAUDECODE` is stripped before spawning; don't re-add it. |
| Push to GitHub fails | The project directory must already be a git repo with a reachable remote; reconnect GitHub in Settings. |
| UI redirects to `/login` unexpectedly | JWT expired (60 min default) or `SECRET_KEY` changed. |
| Port 5001/3000 busy | `lsof -ti:5001 \| xargs kill` (or `make stop`). |
| `403 This endpoint only accepts local requests` | You called `/task-assign`/a webhook through a tunnel without `TASK_ASSIGN_SECRET`. Set it and send `X-AutoDev-Token`. |
| Run shows *"Pipeline was interrupted ..."* | The worker died mid-stage; the reaper failed it. Press **Continue**. |
| Stored GitHub/Zoho tokens suddenly "expired" | `ENCRYPTION_KEY` was changed (tokens can't be decrypted): reconnect the integration. |
| Worktree left behind after a failed run | Delete the `autodev/<run-id>` worktree with `git worktree remove` in the target repo. |
