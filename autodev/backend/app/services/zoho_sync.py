"""Keep each run's mirror of its Zoho task (status + priority) up to date.

Sources:
- import (import-open / import-url) — from the fetched task
- AutoDev's own status moves (ZohoUpdater / task-assign) — the status Zoho confirmed
- POST /zoho-task-updated webhook and the per-run "refresh" button — re-read from the Zoho API
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pipeline_run import PipelineRun
from app.models.project import Project
from app.models.user import ZohoConfig
from app.services.redis_service import publish_pipeline_event
from app.services.zoho_service import ZohoImportError, fetch_task


def zoho_fields(run: PipelineRun) -> dict:
    return {
        "zoho_status": run.zoho_status,
        "zoho_priority": run.zoho_priority,
        "zoho_synced_at": run.zoho_synced_at.isoformat() if run.zoho_synced_at else None,
    }


def apply_task_fields(run: PipelineRun, status: Optional[str], priority: Optional[str]) -> bool:
    """Set the mirrored fields; returns True when something changed. Blank values never erase."""
    changed = False
    if status and status != run.zoho_status:
        run.zoho_status = status[:100]
        changed = True
    if priority and priority != run.zoho_priority:
        run.zoho_priority = priority[:50]
        changed = True
    run.zoho_synced_at = datetime.utcnow()
    return changed


def notify(run: PipelineRun, user_id) -> None:
    """Push the new Zoho fields to the user's dashboard over the live channel."""
    publish_pipeline_event(str(user_id), str(run.id), run.status, run.current_stage or run.status, extra=zoho_fields(run))


async def record_zoho_status(run_id: str, status: str) -> None:
    """Store a status AutoDev itself just set in Zoho (best effort, own session)."""
    if not status or status.strip().rstrip("%").isdigit():  # a bare percent isn't a status name
        return
    from app.database import AsyncSessionLocal
    import uuid

    async with AsyncSessionLocal() as db:
        run = await db.scalar(select(PipelineRun).where(PipelineRun.id == uuid.UUID(str(run_id))))
        if not run:
            return
        apply_task_fields(run, status, None)
        await db.commit()
        project = await db.scalar(select(Project).where(Project.id == run.project_id))
        if project:
            notify(run, project.user_id)


async def sync_runs_for_task(
    db: AsyncSession,
    task_id: str,
    *,
    hint_status: Optional[str] = None,
    hint_priority: Optional[str] = None,
    only_run_id=None,
) -> tuple[list[PipelineRun], list[str]]:
    """Re-read a Zoho task and update every run that mirrors it.

    The Zoho API is the source of truth; `hint_*` (values a webhook sent along) are only used when
    the API can't be reached. Returns (updated runs, warnings)."""
    q = select(PipelineRun).where(PipelineRun.zoho_task_id == str(task_id))
    if only_run_id is not None:
        q = q.where(PipelineRun.id == only_run_id)
    runs = list((await db.execute(q)).scalars().all())
    warnings: list[str] = []
    if not runs:
        return [], [f"No AutoDev run is linked to Zoho task {task_id}"]

    projects: dict = {}
    for run in runs:
        projects.setdefault(run.project_id, []).append(run)

    updated: list[PipelineRun] = []
    for project_id, project_runs in projects.items():
        project = await db.scalar(select(Project).where(Project.id == project_id))
        if not project:
            continue
        status, priority = hint_status, hint_priority
        config = await db.scalar(select(ZohoConfig).where(ZohoConfig.user_id == project.user_id))
        if config:
            try:
                both = project.zoho_portal_name and project.zoho_project_id
                task = await fetch_task(
                    config, db, str(task_id),
                    portal=project.zoho_portal_name if both else None,
                    project_id=project.zoho_project_id if both else None,
                )
                status = task.get("status") or status
                priority = task.get("priority") or priority
            except ZohoImportError as exc:
                warnings.append(f"{project.name}: {exc}" + (" — used the values sent by the webhook" if (hint_status or hint_priority) else ""))
        else:
            warnings.append(f"{project.name}: Zoho is not connected")
        for run in project_runs:
            apply_task_fields(run, status, priority)
            updated.append(run)
        await db.commit()
        for run in project_runs:
            notify(run, project.user_id)
    return updated, warnings
