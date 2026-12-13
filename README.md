# AutoDev

Automates the dev lifecycle for Zoho Projects tasks using the Claude Code CLI:
**task → plan → (review) → develop → test → (review) → GitHub/GitLab PR → merged → Zoho updated.**

The application lives in [`autodev/`](autodev/):

- **[autodev/README.md](autodev/README.md)** — architecture, how the pipeline works, setup, configuration, API overview, troubleshooting
- **[autodev/CLAUDE.md](autodev/CLAUDE.md)** — implementation notes and gotchas for Claude Code / contributors

## Run locally

```bash
brew services start postgresql@17 && brew services start redis
createdb autodev_db                                   # first time only

cd autodev/backend
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt   # first time only
cp -n .env.example .env   # then edit (see autodev/README.md → Configuration)

# terminal 1 — API (http://localhost:8000, docs at /docs)
./venv/bin/uvicorn app.main:app --port 8000 --reload --reload-dir app --timeout-graceful-shutdown 5

# terminal 2 — pipeline worker
OBJC_DISABLE_INITIALIZE_FORK_SAFETY=YES ./venv/bin/rq worker pipeline:default pipeline:agents --url redis://localhost:6379

# terminal 3 — UI (http://localhost:3000)
cd ../frontend && npm install && npm run dev
```

Open http://localhost:3000 and complete the one-time `/setup` wizard (the first user is created there).

Requires Python 3.11+, Node 20.19+, PostgreSQL, Redis and the `claude` CLI logged in.

Tests: `cd autodev/backend && ./venv/bin/python -m pytest -q`. If you expose the API through a tunnel, set `TASK_ASSIGN_SECRET` (see [Securing inbound endpoints](autodev/README.md#securing-inbound-endpoints)).
