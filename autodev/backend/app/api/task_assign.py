"""
/task-assign  — external webhook endpoint (no JWT required)

Called by Zoho when a task is assigned:
  POST http://localhost:5001/task-assign
       ?task_owner=user@email.com
       &description=<task description>
       &task_id=<numeric zoho task id>
       &platform=zoho
"""
import re
import html as html_lib
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.database import get_db
from app.models.user import User, ZohoConfig
from app.models.project import Project
from app.models.pipeline_run import PipelineRun
from app.services.redis_service import enqueue_pipeline, publish_pipeline_event, publish_log
from app.services.zoho_service import mark_task_in_progress
from app.services.project_concurrency import find_project_ai_blocker, blocker_detail
from app.services.webhook_auth import require_inbound_auth

router = APIRouter()


def _strip_html(text: str) -> str:
    """Remove HTML tags and decode entities, returning clean plain text."""
    # Decode HTML entities (&amp; → &, &lt; → <, etc.)
    text = html_lib.unescape(text)
    # Replace block-level tags with newlines so text from different divs doesn't run together
    text = re.sub(r'<(?:br|p|div|li|tr|h[1-6])[^>]*/?>', '\n', text, flags=re.IGNORECASE)
    # Strip all remaining tags
    text = re.sub(r'<[^>]+>', '', text)
    # Collapse multiple blank lines into one, strip each line
    lines = [line.strip() for line in text.splitlines()]
    lines = [l for l in lines if l]
    return '\n'.join(lines).strip()


def _extract_title(description: str) -> str:
    for line in description.splitlines():
        line = line.strip()
        if line:
            return line[:120]
    return description[:120] or "Untitled Task"


async def _find_user_and_project(
    task_owner_email: str,
    db: AsyncSession,
    zoho_project_id: str = "",
    zoho_project_name: str = "",
) -> tuple[User | None, Project | None]:
    # Resolve user by AutoDev email or linked Zoho email
    user_result = await db.execute(
        select(User).where(User.email == task_owner_email)
    )
    user = user_result.scalar_one_or_none()

    if not user:
        zoho_result = await db.execute(
            select(ZohoConfig).where(ZohoConfig.zoho_email == task_owner_email)
        )
        zoho_cfg = zoho_result.scalar_one_or_none()
        if zoho_cfg:
            user_result2 = await db.execute(
                select(User).where(User.id == zoho_cfg.user_id)
            )
            user = user_result2.scalar_one_or_none()

    if not user:
        return None, None

    # 1. Exact match on Zoho project ID (most reliable)
    if zoho_project_id:
        r = await db.execute(
            select(Project).where(
                Project.user_id == user.id,
                Project.zoho_project_id == zoho_project_id,
            )
        )
        project = r.scalar_one_or_none()
        if project:
            return user, project

    # 2. Case-insensitive match on stored zoho_project_name
    if zoho_project_name:
        r = await db.execute(
            select(Project).where(
                Project.user_id == user.id,
                Project.zoho_project_name.ilike(zoho_project_name),
            )
        )
        project = r.scalar_one_or_none()
        if project:
            return user, project

        # 3. Fall back: AutoDev project name matches the Zoho project name
        r = await db.execute(
            select(Project).where(
                Project.user_id == user.id,
                Project.name.ilike(zoho_project_name),
            )
        )
        project = r.scalar_one_or_none()
        if project:
            return user, project

    # 4. Last resort: first project (backwards compat for single-project setups)
    r = await db.execute(
        select(Project).where(Project.user_id == user.id).limit(1)
    )
    project = r.scalar_one_or_none()
    return user, project


async def _handle_task_assign(
    task_owner: str,
    description: str,
    platform: str,
    db: AsyncSession,
    task_id: str = "",
    task_number: str = "",
    task_title: str = "",
    zoho_project_id: str = "",
    zoho_project_name: str = "",
) -> dict:
    task_owner       = task_owner.strip()
    task_id          = task_id.strip()
    task_number      = task_number.strip()
    zoho_project_id  = zoho_project_id.strip()
    zoho_project_name = zoho_project_name.strip()

    # Strip HTML from both title and description before storing
    description = _strip_html(description).strip()
    task_title  = _strip_html(task_title).strip()

    print(
        f"[task-assign] task_owner={task_owner!r} task_id={task_id!r} "
        f"task_number={task_number!r} task_title={task_title!r} "
        f"zoho_project_id={zoho_project_id!r} zoho_project_name={zoho_project_name!r} "
        f"description={description[:80]!r}",
        flush=True,
    )

    if not task_owner or not description:
        raise HTTPException(status_code=400, detail="task_owner and description are required")

    user, project = await _find_user_and_project(
        task_owner, db,
        zoho_project_id=zoho_project_id,
        zoho_project_name=zoho_project_name,
    )

    if not user:
        raise HTTPException(
            status_code=404,
            detail=f"No AutoDev user found for email '{task_owner}'. "
                   "The email must match your AutoDev login email or your Zoho email in settings.",
        )

    if not project:
        hint = ""
        if zoho_project_name or zoho_project_id:
            hint = (
                f" No project matched Zoho project "
                f"{'ID=' + zoho_project_id if zoho_project_id else ''}"
                f"{'name=' + zoho_project_name if zoho_project_name else ''}."
                " Set the matching Zoho Project Name on your AutoDev project."
            )
        raise HTTPException(
            status_code=422,
            detail=f"User '{task_owner}' has no project configured.{hint} "
                   "Create one at http://localhost:3000/projects/new",
        )

    # Ignore re-deliveries: the same Zoho task already has an unfinished pipeline
    if task_id:
        dup = await db.execute(
            select(PipelineRun).where(
                PipelineRun.project_id == project.id,
                PipelineRun.zoho_task_id == task_id,
                PipelineRun.status.notin_(["completed", "failed", "closed"]),
            ).limit(1)
        )
        existing = dup.scalar_one_or_none()
        if existing:
            return {
                "status": "ignored",
                "run_id": str(existing.id),
                "message": (
                    "This task was imported and is waiting for you to start it in AutoDev."
                    if existing.status == "imported"
                    else "A pipeline for this task is already in progress."
                ),
            }

    # Use explicit task_title if provided, otherwise derive from description
    title = task_title or _extract_title(description)

    blocker = await find_project_ai_blocker(db, project.id)
    if blocker:
        return {
            "status": "ignored",
            "run_id": str(blocker.id),
            "message": blocker_detail(blocker),
        }

    run = PipelineRun(
        project_id=project.id,
        triggered_by_user_id=user.id,
        zoho_task_id=task_id or None,
        zoho_task_number=task_number or None,
        zoho_task_title=title,
        zoho_task_description=description,
        status="task_received",
        current_stage="task_received",
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)

    # Mark In Progress in Zoho right when AutoDev picks up the assignment
    try:
        confirmed = await mark_task_in_progress(
            db,
            user_id=user.id,
            zoho_task_id=run.zoho_task_id,
            portal_name=project.zoho_portal_name,
            project_id=project.zoho_project_id,
            comment="AutoDev picked up this task — status set to In Progress.",
        )
        if confirmed:
            publish_log(str(run.id), f"[task-assign] Zoho status → {confirmed!r}")
            if isinstance(confirmed, str):
                from app.services.zoho_sync import record_zoho_status
                await record_zoho_status(str(run.id), confirmed)
    except Exception as exc:  # noqa: BLE001
        publish_log(str(run.id), f"[task-assign] Could not set Zoho In Progress: {exc}")

    enqueue_pipeline(str(run.id), str(project.id))

    # Push a real-time event to the user's dashboard WebSocket so the new
    # pipeline appears instantly without waiting for a poll cycle.
    publish_pipeline_event(str(user.id), str(run.id), "task_received", "task_received")

    return {
        "status": "accepted",
        "run_id": str(run.id),
        "pipeline_url": f"http://localhost:3000/pipelines/{run.id}",
        "message": f"Pipeline started for '{title}'.",
    }


@router.post("/task-assign")
async def task_assign_post(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    require_inbound_auth(request)  # X-AutoDev-Token, or loopback-only when no secret is configured

    # Params can come as query string OR body (JSON / form-encoded)
    params = request.query_params
    body: dict = {}

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            body = {}
    else:
        try:
            form = await request.form()
            body = dict(form)
        except Exception:
            body = {}

    task_owner  = body.get("task_owner")   or params.get("task_owner",   "")
    description = body.get("description")  or params.get("description",  "")
    platform    = body.get("platform")     or params.get("platform",     "zoho")
    task_id     = body.get("task_id")      or params.get("task_id",      "")
    task_number = body.get("task_number")  or params.get("task_number",  "")
    # Accept task title under several common field names Zoho may use
    task_title  = (
        body.get("task_title")  or params.get("task_title",  "") or
        body.get("task_name")   or params.get("task_name",   "") or
        body.get("name")        or params.get("name",        "") or
        body.get("title")       or params.get("title",       "")
    )
    # Zoho project identification — used to route to the right AutoDev project
    zoho_project_id = (
        body.get("project_id")   or params.get("project_id",   "") or
        body.get("projectId")    or params.get("projectId",    "")
    )
    zoho_project_name = (
        body.get("project_name") or params.get("project_name", "") or
        body.get("projectName")  or params.get("projectName",  "")
    )

    return await _handle_task_assign(
        task_owner, description, platform, db,
        task_id, task_number, task_title,
        zoho_project_id, zoho_project_name,
    )



@router.post("/zoho-task-updated")
async def zoho_task_updated(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Zoho webhook for task changes (status, priority, …). Only `task_id` is required — AutoDev re-reads
    the task from the Zoho API; `status` / `priority` sent along are used only if Zoho can't be reached.
    Same auth as /task-assign: X-AutoDev-Token header or ?token= (or local-only when no secret is set)."""
    require_inbound_auth(request)
    params = request.query_params
    body: dict = {}
    content_type = request.headers.get("content-type", "")
    try:
        body = await request.json() if "application/json" in content_type else dict(await request.form())
    except Exception:
        body = {}

    def _get(*keys: str) -> str:
        for k in keys:
            v = body.get(k) or params.get(k)
            if v:
                return str(v).strip()
        return ""

    task_id = _get("task_id", "taskId", "id")
    if not task_id:
        raise HTTPException(status_code=400, detail="task_id is required")
    from app.services.zoho_sync import sync_runs_for_task
    updated, warnings = await sync_runs_for_task(
        db, task_id,
        hint_status=_get("status", "task_status", "status_name") or None,
        hint_priority=_get("priority", "task_priority") or None,
    )
    return {
        "updated": len(updated),
        "runs": [{"run_id": str(r.id), "zoho_status": r.zoho_status, "zoho_priority": r.zoho_priority} for r in updated],
        "warnings": warnings,
    }
