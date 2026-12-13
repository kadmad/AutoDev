"""Per-project AI concurrency: one Claude-active pipeline per project."""
from __future__ import annotations

from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline_run import PipelineRun
from app.services.redis_service import AI_BUSY_STATUSES, run_lock_held


async def find_project_ai_blocker(
    db: AsyncSession,
    project_id: UUID,
    *,
    except_run_id: UUID | None = None,
) -> Optional[PipelineRun]:
    """Return the run that is currently using Claude for this project, if any.

    A run blocks when:
      * its status is an AI-busy stage (planning/developing/…), or
      * a worker currently holds its run lock (e.g. Playwright mid-flight at testing).

    Human gates without a live worker do not block. `except_run_id` ignores that run
    (used when the same pipeline is continuing).
    """
    q = select(PipelineRun).where(
        PipelineRun.project_id == project_id,
        PipelineRun.status.in_([*AI_BUSY_STATUSES, "testing"]),
    )
    if except_run_id is not None:
        q = q.where(PipelineRun.id != except_run_id)
    runs = (await db.execute(q)).scalars().all()

    for run in runs:
        if run.status in AI_BUSY_STATUSES:
            return run
        # testing: only block while a worker is actively driving it
        if run.status == "testing" and run_lock_held(str(run.id)):
            return run
    return None


def blocker_detail(blocker: PipelineRun) -> str:
    title = blocker.zoho_task_number or blocker.zoho_task_title or str(blocker.id)[:8]
    return (
        f"This project already has AI work in progress "
        f"({title!r} at stage {blocker.status!r}). "
        f"Wait until that Claude stage finishes (plan review / test review is fine), "
        f"then start the next task. Other projects can still run in parallel."
    )
