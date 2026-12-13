from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from sqlalchemy.orm import selectinload
from uuid import UUID
from typing import List, Optional
from pydantic import BaseModel
import asyncio
import os
from datetime import datetime

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User, ZohoConfig
from app.models.project import Project
from app.models.pipeline_run import PipelineRun
from app.models.agent_run import AgentRun
from app.models.plan import Plan
from app.models.test_result import TestResult
from app.models.merge_request import MergeRequest
from app.schemas.pipeline import (
    PipelineTriggerRequest,
    ImportUrlRequest,
    ImportOpenRequest,
    PipelineRunResponse,
    PipelineRunSummary,
)
from app.services.zoho_service import fetch_open_tasks, fetch_task, parse_task_url, ZohoImportError, mark_task_in_progress
from app.services.project_concurrency import find_project_ai_blocker, blocker_detail
from app.services.redis_service import (
    enqueue_pipeline, set_cancelled, clear_cancelled, kill_registered_processes,
    run_lock_held, queued_run_ids, publish_stage, publish_log, publish_pipeline_event,
)

router = APIRouter()

# ── Manual test server management ─────────────────────────────────────────────
# Tracks servers started on-demand for manual testing. Lives in the FastAPI
# process; survives across requests within the same server session.
_test_servers: dict[str, list[asyncio.subprocess.Process]] = {}


# ── Collection routes (no path param) — MUST come before /{run_id} routes ──

@router.get("/pipelines", response_model=list[PipelineRunSummary])
async def list_pipelines(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    limit: int = 500,
    offset: int = 0,
    archived: bool = Query(False),
):
    result = await db.execute(
        select(PipelineRun)
        .options(selectinload(PipelineRun.merge_requests))
        .join(Project)
        .where(Project.user_id == current_user.id, PipelineRun.archived == archived)
        .order_by(PipelineRun.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return result.scalars().all()


@router.post("/pipelines/trigger", response_model=PipelineRunSummary, status_code=201)
async def trigger_pipeline(
    data: PipelineTriggerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Project).where(Project.id == data.project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    await _ensure_project_ai_idle(db, project.id)

    run = PipelineRun(
        project_id=data.project_id,
        triggered_by_user_id=current_user.id,
        zoho_task_id=data.zoho_task_id,
        zoho_task_number=data.zoho_task_number or None,
        zoho_task_title=data.zoho_task_title,
        zoho_task_description=data.zoho_task_description,
        status="task_received",
        current_stage="task_received",
        human_intervention=project.human_intervention,
    )
    db.add(run)
    await db.commit()
    # PipelineRunSummary serialises `merge_requests`: load it eagerly (a lazy load during response
    # validation raises MissingGreenlet and turned every successful trigger into a 500).
    await db.refresh(run)
    await db.refresh(run, attribute_names=["merge_requests"])
    try:
        await mark_task_in_progress(
            db,
            user_id=current_user.id,
            zoho_task_id=run.zoho_task_id,
            portal_name=project.zoho_portal_name,
            project_id=project.zoho_project_id,
            comment="AutoDev: pipeline started — status set to In Progress.",
        )
    except Exception as exc:  # noqa: BLE001
        publish_log(str(run.id), f"[Trigger] Could not set Zoho In Progress: {exc}")
    enqueue_pipeline(str(run.id), str(project.id))
    return run


# ── Importing existing Zoho tasks (saved as "imported" — never started automatically) ──

async def _zoho_config_for(db: AsyncSession, user: User) -> ZohoConfig:
    config = (await db.execute(select(ZohoConfig).where(ZohoConfig.user_id == user.id))).scalar_one_or_none()
    if not config:
        raise HTTPException(status_code=400, detail="Zoho is not connected. Connect Zoho in Settings first.")
    return config


def _zoho_scope(project: Project) -> tuple[Optional[str], Optional[str]]:
    """Per-project portal/project override — only when BOTH are set (else the account-level config)."""
    if project.zoho_portal_name and project.zoho_project_id:
        return project.zoho_portal_name, project.zoho_project_id
    return None, None


async def _owned_project(db: AsyncSession, user: User, project_id: UUID) -> Project:
    project = (await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == user.id)
    )).scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


async def _import_task(db: AsyncSession, project: Project, user: User, task: dict) -> Optional[PipelineRun]:
    """Create an 'imported' run for a normalised Zoho task unless this project already has one
    (an existing run just gets its Zoho status/priority refreshed)."""
    from app.services.zoho_sync import apply_task_fields
    existing = (await db.execute(
        select(PipelineRun).where(
            PipelineRun.project_id == project.id, PipelineRun.zoho_task_id == task["task_id"]
        ).limit(1)
    )).scalar_one_or_none()
    if existing:
        apply_task_fields(existing, task.get("status"), task.get("priority"))
        return None
    run = PipelineRun(
        project_id=project.id,
        triggered_by_user_id=user.id,
        zoho_task_id=task["task_id"],
        zoho_task_number=task.get("task_number") or None,
        zoho_task_title=task.get("title") or f"Zoho task {task['task_id']}",
        zoho_task_description=task.get("description") or task.get("title") or "",
        status="imported",
        current_stage="imported",
        human_intervention=project.human_intervention,
        zoho_status=(task.get("status") or None),
        zoho_priority=(task.get("priority") or None),
        zoho_synced_at=datetime.utcnow(),
    )
    db.add(run)
    return run


@router.post("/pipelines/import-open")
async def import_open_tasks(
    data: ImportOpenRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch the developer's open Zoho tasks for the project and save them as 'imported' runs."""
    project = await _owned_project(db, current_user, data.project_id)
    config = await _zoho_config_for(db, current_user)
    try:
        portal, zpid = _zoho_scope(project)
        # Request override wins; else project setting; blank = all non-closed assigned to you
        status_filter = data.statuses if data.statuses is not None else getattr(project, "zoho_import_statuses", None)
        if data.statuses is not None:
            project.zoho_import_statuses = (data.statuses.strip() or None)
        tasks, warnings = await fetch_open_tasks(
            config, db,
            portal=portal,
            project_id=zpid,
            status_filter=status_filter,
        )
    except ZohoImportError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    created = []
    for t in tasks:
        run = await _import_task(db, project, current_user, t)
        if run:
            created.append(run)
    await db.commit()
    for run in created:
        publish_pipeline_event(str(current_user.id), str(run.id), "imported", "imported")
    return {
        "found": len(tasks),
        "imported": len(created),
        "skipped_existing": len(tasks) - len(created),
        "warnings": warnings,
    }


@router.post("/pipelines/import-url", status_code=201)
async def import_task_by_url(
    data: ImportUrlRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import one existing Zoho task by pasting its URL (saved as 'imported', not started)."""
    try:
        ref = parse_task_url(data.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    project = await _owned_project(db, current_user, data.project_id)
    # The URL names its Zoho project: route to whichever of the user's projects maps to it.
    if ref["project_id"] and project.zoho_project_id and ref["project_id"] != str(project.zoho_project_id):
        other = (await db.execute(
            select(Project).where(
                Project.user_id == current_user.id, Project.zoho_project_id == ref["project_id"]
            ).limit(1)
        )).scalar_one_or_none()
        if not other:
            raise HTTPException(
                status_code=400,
                detail="That task belongs to a different Zoho project than the one selected here.",
            )
        project = other
    config = await _zoho_config_for(db, current_user)
    try:
        portal, zpid = _zoho_scope(project)
        task = await fetch_task(config, db, ref["task_id"], portal=portal, project_id=zpid or ref["project_id"])
    except ZohoImportError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    run = await _import_task(db, project, current_user, task)
    if not run:
        raise HTTPException(status_code=409, detail="That task is already in AutoDev.")
    await db.commit()
    await db.refresh(run)
    await db.refresh(run, attribute_names=["merge_requests"])
    publish_pipeline_event(str(current_user.id), str(run.id), "imported", "imported")
    return PipelineRunSummary.model_validate(run, from_attributes=True)


@router.post("/pipelines/{run_id}/start", response_model=PipelineRunSummary)
async def start_imported_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Start an imported task: it enters the normal pipeline (planning first)."""
    result = await db.execute(
        select(PipelineRun).join(Project).where(
            PipelineRun.id == run_id, Project.user_id == current_user.id
        )
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    if run.status != "imported":
        raise HTTPException(status_code=409, detail="Only imported tasks can be started this way.")

    project = await db.get(Project, run.project_id)
    await _ensure_project_ai_idle(db, run.project_id, except_run_id=run.id)
    # Flip Zoho to In Progress immediately — don't wait for the worker to reach planning
    zoho_note = None
    try:
        confirmed = await mark_task_in_progress(
            db,
            user_id=current_user.id,
            zoho_task_id=run.zoho_task_id,
            portal_name=project.zoho_portal_name if project else None,
            project_id=project.zoho_project_id if project else None,
            comment="AutoDev: you started this task — status set to In Progress.",
        )
        if confirmed:
            zoho_note = confirmed
            publish_log(str(run.id), f"[Start] Zoho status → {confirmed!r}")
    except Exception as exc:  # noqa: BLE001 — starting the pipeline matters more than Zoho
        publish_log(str(run.id), f"[Start] Could not set Zoho In Progress: {exc}")

    run.status = "task_received"
    run.current_stage = "task_received"
    run.error_message = None
    await db.commit()
    await db.refresh(run)
    await db.refresh(run, attribute_names=["merge_requests"])
    enqueue_pipeline(str(run.id), str(run.project_id))
    publish_pipeline_event(str(current_user.id), str(run.id), "task_received", "task_received")
    # Attach a non-persisted hint for the UI (response model may ignore unknown fields — fine)
    return run



@router.post("/pipelines/{run_id}/create-prs", response_model=PipelineRunSummary)
async def create_prs_from_local(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Opt-in: open PRs for a run that stopped at local_ready (auto-create PR was off)."""
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .options(selectinload(PipelineRun.project))
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    if run.status != "local_ready":
        raise HTTPException(status_code=409, detail="Only runs waiting at local_ready can create PRs this way.")
    project = run.project
    if project and not getattr(project, "create_feature_branch", True):
        raise HTTPException(
            status_code=400,
            detail="This project writes on the current branch (create feature branch is off). "
                   "Turn that on and re-run from developing to open PRs.",
        )
    _ensure_not_running(run)
    await _ensure_project_ai_idle(db, run.project_id, except_run_id=run.id)
    if run.workspace_repos:
        missing = [e["name"] for e in run.workspace_repos if not os.path.isdir(e.get("worktree_path") or "")]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"Local worktrees missing for: {', '.join(missing)}. Resume from developing instead.",
            )
    elif run.worktree_path and not os.path.isdir(run.worktree_path):
        raise HTTPException(status_code=400, detail="Local worktree is gone — resume from developing instead.")

    run.status = "creating_mr"
    run.current_stage = "creating_mr"
    run.error_message = None
    await db.commit()
    await db.refresh(run)
    await db.refresh(run, attribute_names=["merge_requests"])
    enqueue_pipeline(str(run.id), str(run.project_id))
    publish_pipeline_event(str(current_user.id), str(run.id), "creating_mr", "creating_mr")
    return run


@router.patch("/pipelines/{run_id}/human-intervention")
async def toggle_human_intervention(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun).join(Project).where(
            PipelineRun.id == run_id, Project.user_id == current_user.id
        )
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    run.human_intervention = not run.human_intervention
    await db.commit()

    # If switched to automatic while paused at a human gate, auto-advance
    if not run.human_intervention:
        from datetime import datetime
        if run.status == "plan_review":
            # Auto-approve the latest plan and move to developing
            plan_result = await db.execute(
                select(Plan)
                .where(Plan.pipeline_run_id == run.id)
                .order_by(Plan.version.desc())
                .limit(1)
            )
            plan = plan_result.scalar_one_or_none()
            if plan and not plan.approved_at:
                plan.approved_at = datetime.utcnow()
            # Transition to developing so the orchestrator has a stage to pick up
            run.status = "developing"
            run.current_stage = "developing"
            await db.commit()
            enqueue_pipeline(str(run.id), str(run.project_id))

        elif run.status in ("testing", "test_review"):
            from app.agents.orchestrator import next_stage_after_tests, finish_without_pr
            project = await db.get(Project, run.project_id)
            nxt = next_stage_after_tests(project) if project else "local_ready"
            if nxt == "local_ready" and project:
                await finish_without_pr(db, run, project, "auto mode — auto-create PR is off")
            else:
                run.status = "creating_mr"
                run.current_stage = "creating_mr"
                await db.commit()
                enqueue_pipeline(str(run.id), str(run.project_id))

    return {"human_intervention": run.human_intervention}


class BulkDeleteRequest(BaseModel):
    run_ids: Optional[List[UUID]] = None  # None = delete all completed+failed
    statuses: Optional[List[str]] = None  # e.g. ["completed", "failed"]


@router.post("/pipelines/bulk-delete")
async def bulk_delete_pipelines(
    data: BulkDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    proj_result = await db.execute(
        select(Project.id).where(Project.user_id == current_user.id)
    )
    project_ids = list(proj_result.scalars().all())

    query = select(PipelineRun).where(PipelineRun.project_id.in_(project_ids))
    if data.run_ids:
        query = query.where(PipelineRun.id.in_(data.run_ids))
    else:
        allowed = data.statuses or ["completed", "failed"]
        query = query.where(PipelineRun.status.in_(allowed))

    result = await db.execute(query)
    runs = result.scalars().all()

    # Explicit IDs: delete all. No IDs (bulk clean-up): only completed/failed.
    to_delete = runs if data.run_ids else [r for r in runs if r.status in ("completed", "failed")]
    for run in to_delete:
        await db.delete(run)
    await db.commit()
    return {"deleted": len(to_delete)}


class BulkArchiveRequest(BaseModel):
    run_ids: Optional[List[UUID]] = None  # None = archive all completed+failed


@router.post("/pipelines/bulk-archive")
async def bulk_archive_pipelines(
    data: BulkArchiveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    proj_result = await db.execute(
        select(Project.id).where(Project.user_id == current_user.id)
    )
    project_ids = list(proj_result.scalars().all())

    query = select(PipelineRun).where(
        PipelineRun.project_id.in_(project_ids),
        PipelineRun.archived == False,  # noqa: E712
    )
    if data.run_ids:
        query = query.where(PipelineRun.id.in_(data.run_ids))
    else:
        query = query.where(PipelineRun.status.in_(["completed", "failed"]))

    result = await db.execute(query)
    runs = result.scalars().all()

    # Explicit IDs: archive all. No IDs: only completed/failed.
    to_archive = runs if data.run_ids else [r for r in runs if r.status in ("completed", "failed")]
    for run in to_archive:
        run.archived = True
    await db.commit()
    return {"archived": len(to_archive)}


@router.post("/pipelines/bulk-unarchive")
async def bulk_unarchive_pipelines(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    proj_result = await db.execute(
        select(Project.id).where(Project.user_id == current_user.id)
    )
    project_ids = list(proj_result.scalars().all())

    result = await db.execute(
        select(PipelineRun).where(
            PipelineRun.project_id.in_(project_ids),
            PipelineRun.archived == True,  # noqa: E712
        )
    )
    runs = result.scalars().all()
    for run in runs:
        run.archived = False
    await db.commit()
    return {"unarchived": len(runs)}


# ── Per-run routes — parameterised, must come AFTER all static paths ──

@router.get("/pipelines/{run_id}/diff")
async def get_pipeline_diff(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return list of files changed in the pipeline's feature branch vs base branch."""
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")

    proj_result = await db.execute(select(Project).where(Project.id == run.project_id))
    project = proj_result.scalar_one_or_none()

    from app.services.github_service import get_changed_files
    # Prefer the run's isolated worktree; otherwise look at every configured project directory
    # (monolithic, or backend + frontend for split projects) and merge the results.
    is_ws = bool(run.workspace_repos)
    if is_ws:
        dirs = [e["worktree_path"] for e in run.workspace_repos if os.path.isdir(e.get("worktree_path", ""))]
    elif run.worktree_path and os.path.isdir(run.worktree_path):
        dirs = [run.worktree_path]
    else:
        dirs = [d for d in dict.fromkeys(
            [project.monolithic_dir, project.backend_dir, project.frontend_dir]
        ) if d and os.path.isdir(d)]
    files = []
    seen = set()
    for d in dirs:
        for f in await get_changed_files(d):
            prefixed = len(dirs) > 1 or is_ws
            key = (d if prefixed else "", f["path"])
            if key in seen:
                continue
            seen.add(key)
            if prefixed:
                f = {**f, "path": f"{os.path.basename(d.rstrip('/'))}/{f['path']}"}
            files.append(f)

    total_add = sum(f["additions"] for f in files)
    total_del = sum(f["deletions"] for f in files)
    n = len(files)
    summary = f"{n} file{'s' if n != 1 else ''} changed"
    if total_add or total_del:
        summary += f", +{total_add} −{total_del}"

    return {"files": files, "summary": summary}


@router.get("/pipelines/{run_id}", response_model=PipelineRunResponse)
async def get_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun)
        .options(
            selectinload(PipelineRun.plans),
            selectinload(PipelineRun.agent_runs),
            selectinload(PipelineRun.test_results),
            selectinload(PipelineRun.merge_requests),
            selectinload(PipelineRun.project),
        )
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    resp = PipelineRunResponse.model_validate(run)
    resp.server_port = run.project.server_port if run.project else None
    if run.project is not None:
        resp.create_feature_branch = getattr(run.project, "create_feature_branch", True)
    # Compute the active test server URL when the pipeline is at the testing/test_review gate
    if run.status in ("testing", "test_review") and run.project:
        from app.agents.orchestrator import (
            _get_run_port, _uses_workspace_services, _primary_test_port,
        )
        if _uses_workspace_services(run.project):
            primary = _primary_test_port(run.project)
            if primary:
                resp.server_port = primary
                resp.test_server_url = f"http://localhost:{primary}"
        elif run.project.server_port and run.project.server_start_command:
            run_port = _get_run_port(str(run.id), run.project.server_port)
            resp.server_port = run_port
            resp.test_server_url = f"http://localhost:{run_port}"
        elif run.project.server_port:
            # User-run server (no start command): exactly the configured port
            resp.server_port = run.project.server_port
            resp.test_server_url = f"http://localhost:{run.project.server_port}"
    return resp


@router.post("/pipelines/{run_id}/cancel")
async def cancel_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    if run.status in ("completed", "failed"):
        raise HTTPException(status_code=400, detail="Pipeline already finished")

    rid = str(run.id)
    # 1. Flag the run so the orchestrator stops at its next checkpoint and won't advance stages
    set_cancelled(rid)
    # 2. Kill any Claude / agent subprocess currently working on it
    killed = kill_registered_processes(rid)
    # 3. Mark it failed immediately so the UI reflects the cancel
    run.status = "failed"
    run.error_message = "Cancelled by user"
    await db.commit()

    # 4. Tear down the test server + worktree. If a worker job is active it does this itself when it
    #    notices the cancel; for runs parked at a human gate nothing is running, so do it here.
    project = await db.scalar(select(Project).where(Project.id == run.project_id))
    if project and not run_lock_held(rid):
        from app.agents.orchestrator import cleanup_run_resources
        await cleanup_run_resources(run, project)
        run.worktree_path = None
        await db.commit()

    publish_stage(rid, "failed")
    publish_log(rid, f"[Orchestrator] Pipeline cancelled by user ({killed} process group(s) stopped)")
    if project:
        publish_pipeline_event(str(project.user_id), rid, "failed", "failed")
    return {"status": "cancelled", "processes_stopped": killed}


async def _drop_workspace(run: PipelineRun):
    """Remove a workspace run's per-repo worktrees/branches and forget them (no-op for other runs)."""
    if run.workspace_repos:
        from app.services.workspace import cleanup_workspace
        await cleanup_workspace(run.workspace_repos, run.worktree_path)
        run.workspace_repos = None


async def _ensure_project_ai_idle(db: AsyncSession, project_id: UUID, *, except_run_id: UUID | None = None):
    """409 if another pipeline on this project is mid Claude/agent work."""
    blocker = await find_project_ai_blocker(db, project_id, except_run_id=except_run_id)
    if blocker:
        raise HTTPException(status_code=409, detail=blocker_detail(blocker))


def _ensure_not_running(run: PipelineRun):
    """409 if a worker job for this run is queued or executing (prevents duplicate pipelines)."""
    rid = str(run.id)
    if run_lock_held(rid) or rid in queued_run_ids():
        raise HTTPException(
            status_code=409,
            detail="This pipeline is already running or queued. Cancel it first, or wait for it to finish.",
        )


class ResumeRequest(BaseModel):
    from_state: str = "planning"  # "planning" | "developing" | "testing"


@router.post("/pipelines/{run_id}/resume")
async def resume_pipeline(
    run_id: UUID,
    data: ResumeRequest = ResumeRequest(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    import os

    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    if run.status not in ("failed", "completed"):
        raise HTTPException(status_code=400, detail="Only failed or completed pipelines can be resumed")
    _ensure_not_running(run)

    from_state = data.from_state
    if from_state not in ("planning", "developing", "testing"):
        raise HTTPException(status_code=400, detail="from_state must be one of: planning, developing, testing")

    # Validate prerequisites for each resume state
    if from_state == "developing":
        plan = await db.scalar(select(Plan).where(Plan.pipeline_run_id == run.id).limit(1))
        if not plan:
            raise HTTPException(status_code=400, detail="No plan exists — cannot resume from developing")

    if from_state == "testing":
        agent_run = await db.scalar(select(AgentRun).where(AgentRun.pipeline_run_id == run.id).limit(1))
        if not agent_run:
            raise HTTPException(status_code=400, detail="No agent runs exist — cannot resume from testing")
        if (not run.worktree_path or not os.path.isdir(run.worktree_path)) and run.workspace_repos:
            # In-place workspace runs keep their code in the live checkouts; only the staging dir of
            # repo symlinks was removed (e.g. by cancel), so rebuild it.
            from app.services.workspace import restore_inplace_staging
            staging = restore_inplace_staging(str(run.id), run.workspace_repos)
            if staging:
                run.worktree_path = staging
        if not run.worktree_path or not os.path.isdir(run.worktree_path):
            raise HTTPException(
                status_code=400,
                detail="Code worktree is no longer available — resume from developing instead"
            )

    # Clear data based on chosen state
    if from_state == "planning":
        await db.execute(delete(Plan).where(Plan.pipeline_run_id == run.id))
        await db.execute(delete(AgentRun).where(AgentRun.pipeline_run_id == run.id))
        await db.execute(delete(TestResult).where(TestResult.pipeline_run_id == run.id))
        await db.execute(delete(MergeRequest).where(MergeRequest.pipeline_run_id == run.id))
        await _drop_workspace(run)
        run.status = "task_received"
        run.current_stage = "task_received"
        run.feature_branch = None
        run.worktree_path = None
        run.worktree_branch = None

    elif from_state == "developing":
        # Clean up existing worktree directory before resetting, so _create_worktree
        # can recreate it cleanly on the next run (same path derived from run_id).
        if run.workspace_repos:
            await _drop_workspace(run)
        elif run.worktree_path:
            import shutil
            if os.path.isdir(run.worktree_path):
                shutil.rmtree(run.worktree_path, ignore_errors=True)
        await db.execute(delete(AgentRun).where(AgentRun.pipeline_run_id == run.id))
        await db.execute(delete(TestResult).where(TestResult.pipeline_run_id == run.id))
        await db.execute(delete(MergeRequest).where(MergeRequest.pipeline_run_id == run.id))
        run.status = "developing"
        run.current_stage = "developing"
        run.feature_branch = None
        run.worktree_path = None
        run.worktree_branch = None

    elif from_state == "testing":
        await db.execute(delete(TestResult).where(TestResult.pipeline_run_id == run.id))
        await db.execute(delete(MergeRequest).where(MergeRequest.pipeline_run_id == run.id))
        run.status = "testing"
        run.current_stage = "testing"
        # Keep worktree_path/worktree_branch — code is still there

    run.error_message = None
    await db.commit()
    clear_cancelled(str(run.id))
    await _ensure_project_ai_idle(db, run.project_id, except_run_id=run.id)
    enqueue_pipeline(str(run.id), str(run.project_id))
    return {"status": "resumed", "from_state": from_state}


@router.post("/pipelines/{run_id}/continue")
async def continue_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Resume a stopped/stuck pipeline from its current stage without clearing any data.
    Unlike /resume, this does NOT delete plans, agent runs, or test results — Claude
    can pick up from the saved session ID if one exists.
    """
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    if run.status == "completed":
        raise HTTPException(status_code=400, detail="Pipeline already completed")
    _ensure_not_running(run)

    # Determine which stage to restore to
    # If currently failed, restore to current_stage (where it actually stopped)
    restore_status = run.status
    if run.status == "failed":
        restore_status = run.current_stage or "task_received"
        # Guard: don't restore to a terminal / invalid stage
        valid_resume_stages = {
            "task_received", "planning", "plan_review",
            "developing", "testing", "test_review",
            "creating_mr", "pr_open", "mr_open",
        }
        if restore_status not in valid_resume_stages:
            restore_status = "task_received"

    run.status = restore_status
    run.error_message = None
    await db.commit()
    clear_cancelled(str(run.id))
    await _ensure_project_ai_idle(db, run.project_id, except_run_id=run.id)
    enqueue_pipeline(str(run.id), str(run.project_id))
    return {"status": "continued", "stage": restore_status}


@router.delete("/pipelines/{run_id}", status_code=204)
async def delete_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    await db.delete(run)
    await db.commit()


@router.post("/pipelines/{run_id}/archive")
async def archive_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    run.archived = True
    await db.commit()
    return {"status": "archived"}


@router.post("/pipelines/{run_id}/unarchive")
async def unarchive_pipeline(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    run.archived = False
    await db.commit()
    return {"status": "unarchived"}


@router.get("/pipelines/{run_id}/logs")
async def get_pipeline_logs(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(AgentRun)
        .join(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == current_user.id)
        .order_by(AgentRun.started_at)
    )
    agents = result.scalars().all()
    return [{"agent_type": a.agent_type, "output_log": a.output_log, "status": a.status} for a in agents]


# ── Manual test server start / stop ───────────────────────────────────────────

async def _get_run_and_project(run_id: UUID, user: User, db: AsyncSession):
    result = await db.execute(
        select(PipelineRun)
        .options(selectinload(PipelineRun.project))
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    return run


@router.get("/pipelines/{run_id}/test-server/status")
async def test_server_status(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run_and_project(run_id, current_user, db)
    project = run.project
    key = str(run_id)
    procs = _test_servers.get(key)

    running = False
    if procs:
        for proc in (procs if isinstance(procs, list) else [procs]):
            if proc.returncode is None:
                running = True
                break

    from app.agents.orchestrator import (
        _get_run_port, _uses_workspace_services, _primary_test_port,
    )
    if _uses_workspace_services(project):
        port = _primary_test_port(project)
        if not port:
            return {"running": running, "url": None, "configured": False}
        return {"running": running, "url": f"http://localhost:{port}", "configured": True}

    if project.server_port and not (project.server_start_command or "").strip():
        # User-run server: report whether something is listening on the configured port
        from app.agents.orchestrator import _wait_for_port
        port = int(project.server_port)
        up = await _wait_for_port(port, timeout=1)
        return {"running": up, "url": f"http://localhost:{port}", "configured": True, "external": True}

    if not project.server_port or not project.server_start_command:
        return {"running": running, "url": None, "configured": False}

    port = _get_run_port(str(run.id), project.server_port)
    return {"running": running, "url": f"http://localhost:{port}", "configured": True}


@router.post("/pipelines/{run_id}/test-server/start")
async def start_test_server(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run_and_project(run_id, current_user, db)
    project = run.project
    key = str(run_id)

    from app.agents.orchestrator import (
        _get_run_port, _kill_port, _server_cmd_with_port,
        _uses_workspace_services, _start_workspace_test_services, _primary_test_port,
        _stop_test_servers, resolve_test_cwd,
    )

    # Stop existing server(s) for this run if any
    existing = _test_servers.pop(key, None)
    if existing:
        for proc in (existing if isinstance(existing, list) else [existing]):
            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
    await _stop_test_servers(str(run.id), project)

    if _uses_workspace_services(project):
        primary, started = await _start_workspace_test_services(
            str(run.id), project, run, keep_alive=True,
        )
        if not primary:
            raise HTTPException(
                status_code=400,
                detail="Workspace services need a Server Port (or a service port) for Playwright/manual tests",
            )
        _test_servers[key] = [e["proc"] for e in started]
        return {"running": None, "url": f"http://localhost:{primary}", "starting": True}

    if not project.server_start_command or not project.server_port:
        raise HTTPException(status_code=400, detail="No server_start_command or server_port configured on project")

    port = _get_run_port(str(run.id), project.server_port)
    await _kill_port(port)

    cwd = resolve_test_cwd(run, project)
    if not cwd or cwd == "/tmp":
        raise HTTPException(status_code=400, detail="No project directory configured")

    srv_cmd = _server_cmd_with_port(project.server_start_command, port)
    if "manage.py runserver" in srv_cmd and "--noreload" not in srv_cmd:
        srv_cmd += " --noreload"

    log_path = f"/tmp/autodev-manual-{str(run_id)[:8]}.log"
    srv_log = open(log_path, "w")
    proc = await asyncio.create_subprocess_shell(
        srv_cmd, cwd=cwd,
        stdout=srv_log, stderr=srv_log,
    )
    _test_servers[key] = [proc]
    srv_log.close()

    url = f"http://localhost:{port}"
    return {"running": None, "url": url, "starting": True}


@router.post("/pipelines/{run_id}/test-server/stop")
async def stop_test_server(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run_and_project(run_id, current_user, db)
    project = run.project
    key = str(run_id)

    procs = _test_servers.pop(key, None)
    if procs:
        for proc in (procs if isinstance(procs, list) else [procs]):
            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

    from app.agents.orchestrator import _stop_test_servers
    await _stop_test_servers(str(run.id), project)

    return {"running": False}


# ─── Browser test options: visible/headless toggle + saved login session ─────

def _browser_test_url(run: PipelineRun, project: Project) -> Optional[str]:
    """URL the Playwright tests open for this run (same rules as the testing stage)."""
    from app.agents.orchestrator import (
        _get_run_port, _uses_workspace_services, _primary_test_port, _uses_external_server,
    )
    if _uses_workspace_services(project):
        port = _primary_test_port(project)
    elif _uses_external_server(project):
        port = project.server_port
    elif project.server_port:
        port = _get_run_port(str(run.id), project.server_port)
    else:
        port = None
    return f"http://localhost:{port}" if port else None


def _browser_settings(run: PipelineRun) -> dict:
    from app.services.browser_session import session_info
    return {
        "headless": bool(run.browser_headless),
        "login_url": _browser_test_url(run, run.project),
        "session": session_info(str(run.project_id)),
    }


@router.get("/pipelines/{run_id}/browser-settings")
async def get_browser_settings(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run_and_project(run_id, current_user, db)
    return _browser_settings(run)


class BrowserSettingsUpdate(BaseModel):
    headless: bool


@router.patch("/pipelines/{run_id}/browser-settings")
async def update_browser_settings(
    run_id: UUID,
    data: BrowserSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Per-run toggle; applies to the next Playwright session (testing stage or Retry)."""
    run = await _get_run_and_project(run_id, current_user, db)
    run.browser_headless = data.headless
    await db.commit()
    return _browser_settings(run)


@router.post("/pipelines/{run_id}/browser-session/capture")
async def capture_browser_session(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Open a visible Chrome at the app's URL. Log in, then close the window to save the session
    (stored per project, reused by every later browser test of that project)."""
    from app.services.browser_session import start_capture
    run = await _get_run_and_project(run_id, current_user, db)
    url = _browser_test_url(run, run.project)
    if not url:
        raise HTTPException(status_code=400, detail="Set the project's Server Port first — the login window opens your app there")
    try:
        await start_capture(str(run.project_id), url)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return _browser_settings(run)


@router.delete("/pipelines/{run_id}/browser-session")
async def clear_browser_session(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.browser_session import clear_session
    run = await _get_run_and_project(run_id, current_user, db)
    clear_session(str(run.project_id))
    return _browser_settings(run)



@router.post("/pipelines/{run_id}/zoho-sync")
async def sync_run_from_zoho(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Re-read this run's Zoho task (status + priority) now."""
    from app.services.zoho_sync import sync_runs_for_task, zoho_fields
    run = await _get_run_and_project(run_id, current_user, db)
    if not run.zoho_task_id:
        raise HTTPException(status_code=400, detail="This run is not linked to a Zoho task")
    updated, warnings = await sync_runs_for_task(db, run.zoho_task_id, only_run_id=run.id)
    if warnings and not any(r.zoho_status for r in updated):
        raise HTTPException(status_code=502, detail="; ".join(warnings))
    return {**zoho_fields(run), "warnings": warnings}
