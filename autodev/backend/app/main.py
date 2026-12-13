import asyncio
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from app.config import settings
from app.database import init_db
from app.api.v1.router import api_router
from app.api.task_assign import router as task_assign_router
from app.api.v1.websocket import router as ws_router
from app.api.github_webhook import router as github_webhook_router
from app.services.reaper import reaper_loop

logger = logging.getLogger("autodev")

_INSECURE_DEFAULTS = {
    "SECRET_KEY": ("change-me", "changeme", "secret", "your-secret-key"),
    "ENCRYPTION_KEY": ("change-me", "changeme", "your-encryption-key", "your-32-byte"),
}


def _warn_insecure_config():
    for name, bad in _INSECURE_DEFAULTS.items():
        value = str(getattr(settings, name, "") or "")
        if not value or value.lower().startswith(bad) or len(value) < 16:
            logger.warning("%s is empty, short or a placeholder — set a strong random value in .env", name)
    if not settings.TASK_ASSIGN_SECRET:
        logger.warning(
            "TASK_ASSIGN_SECRET is not set: /task-assign and webhooks accept only requests with no "
            "proxy/forwarding headers (i.e. local callers). Set it before exposing the API."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    _warn_insecure_config()
    await init_db()
    reaper_task = asyncio.create_task(reaper_loop())
    try:
        yield
    finally:
        # Shutdown
        reaper_task.cancel()
        try:
            await reaper_task
        except (asyncio.CancelledError, Exception):
            pass


app = FastAPI(
    title="AutoDev",
    description="Product Lifecycle Automation System",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router, prefix="/api/v1")
app.include_router(task_assign_router, tags=["task-assign"])   # /task-assign at root
app.include_router(ws_router)                                  # /ws/pipeline/{run_id} at root
app.include_router(github_webhook_router, tags=["github"])     # /github-webhook at root


@app.get("/health")
async def health():
    return {"status": "ok", "version": "1.0.0"}
