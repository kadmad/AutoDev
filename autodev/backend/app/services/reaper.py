"""Recovery of pipeline runs that were left in an 'active' state with no worker behind them.

If the rq worker (or the whole machine) dies mid-run, the DB row stays in e.g. `developing`
forever. The reaper periodically looks for such orphans and fails them with a clear message so the
user can press Continue. A run is considered orphaned when ALL of these hold:

* its status is one of the worker-driven states (not a human gate),
* no per-run Redis lock exists (a live worker holds it and heartbeats it),
* it is not sitting in / executing from an rq queue,
* it has not been touched for STUCK_RUN_GRACE_SECONDS.
"""
import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.pipeline_run import PipelineRun
from app.models.project import Project
from app.services.redis_service import (
    run_lock_held, queued_run_ids, publish_stage, publish_log, publish_pipeline_event,
)

logger = logging.getLogger(__name__)

WORKER_DRIVEN_STATUSES = ("task_received", "planning", "developing", "creating_mr")
REAP_INTERVAL_SECONDS = 300

ORPHAN_MESSAGE = (
    "Pipeline was interrupted (the worker stopped or restarted while this stage was running). "
    "Use Continue to pick it up again."
)


async def reap_stuck_runs() -> int:
    """Fail orphaned runs. Returns how many were reaped."""
    cutoff = datetime.utcnow() - timedelta(seconds=settings.STUCK_RUN_GRACE_SECONDS)
    reaped = 0
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(PipelineRun, Project.user_id)
            .join(Project, Project.id == PipelineRun.project_id)
            .where(PipelineRun.status.in_(WORKER_DRIVEN_STATUSES), PipelineRun.updated_at < cutoff)
        )
        candidates = result.all()
        if not candidates:
            return 0
        try:
            in_queue = queued_run_ids()
        except Exception as exc:  # Redis down — don't guess
            logger.warning("reaper: could not read queues (%s); skipping this pass", exc)
            return 0
        for run, user_id in candidates:
            rid = str(run.id)
            if rid in in_queue or run_lock_held(rid):
                continue
            stage = run.status
            run.current_stage = stage
            run.status = "failed"
            run.error_message = ORPHAN_MESSAGE
            reaped += 1
            publish_stage(rid, "failed")
            publish_log(rid, f"[Reaper] {ORPHAN_MESSAGE} (was in '{stage}')")
            publish_pipeline_event(str(user_id), rid, "failed", "failed")
        await db.commit()
    if reaped:
        logger.warning("reaper: marked %d orphaned pipeline run(s) as failed", reaped)
    return reaped


async def reaper_loop():
    """Background task: run once at startup (after a short delay) and then every few minutes."""
    await asyncio.sleep(15)
    while True:
        try:
            await reap_stuck_runs()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("reaper pass failed: %s", exc)
        await asyncio.sleep(REAP_INTERVAL_SECONDS)
