from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from uuid import UUID
from datetime import datetime

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.models.project import Project
from app.models.pipeline_run import PipelineRun
from app.models.plan import Plan
from app.schemas.pipeline import PlanResponse, PlanApproveRequest, PlanReplanRequest, PlanRefineRequest
from app.services.redis_service import publish_stage, enqueue_pipeline
from app.services.project_concurrency import find_project_ai_blocker, blocker_detail
from app.services.claude_service import run_claude

router = APIRouter()

async def _enqueue_if_project_idle(db, run):
    blocker = await find_project_ai_blocker(db, run.project_id, except_run_id=run.id)
    if blocker:
        raise HTTPException(status_code=409, detail=blocker_detail(blocker))
    enqueue_pipeline(str(run.id), str(run.project_id))


async def _get_run(run_id: UUID, user: User, db: AsyncSession) -> PipelineRun:
    result = await db.execute(
        select(PipelineRun)
        .join(Project)
        .where(PipelineRun.id == run_id, Project.user_id == user.id)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(status_code=404, detail="Pipeline run not found")
    return run


@router.get("/pipelines/{run_id}/plan", response_model=PlanResponse)
async def get_plan(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="No plan generated yet")
    return plan


@router.post("/pipelines/{run_id}/plan/approve", response_model=PlanResponse)
async def approve_plan(
    run_id: UUID,
    data: PlanApproveRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    if run.status != "plan_review":
        raise HTTPException(status_code=400, detail=f"Pipeline is in '{run.status}' stage, not 'plan_review'")

    result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="No plan to approve")

    plan.approved_by = current_user.id
    plan.approved_at = datetime.utcnow()
    if data.user_edits:
        plan.user_edits = data.user_edits
    if data.content and data.content.strip():
        plan.content = data.content.strip()  # Human-edited plan replaces Claude's output

    run.status = "developing"
    run.current_stage = "developing"
    await db.commit()
    await db.refresh(plan)

    # Post plan to Zoho only after human approval (not while waiting on plan_review)
    try:
        from app.agents.orchestrator import _update_zoho, _fmt_plan_comment
        project = (
            await db.execute(select(Project).where(Project.id == run.project_id))
        ).scalar_one_or_none()
        if project and run.zoho_task_id:
            await _update_zoho(
                db, run, project, "plan_review",
                comment=_fmt_plan_comment(plan.content or ""),
            )
    except Exception as exc:  # noqa: BLE001
        # Don't block the pipeline if Zoho is down
        print(f"[plans] Zoho plan comment after approve failed: {exc}", flush=True)

    publish_stage(str(run_id), "developing")
    await _enqueue_if_project_idle(db, run)  # re-enqueue rq job

    return plan


@router.post("/pipelines/{run_id}/plan/replan", response_model=PlanResponse)
async def replan(
    run_id: UUID,
    data: PlanReplanRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    if run.status != "plan_review":
        raise HTTPException(status_code=400, detail="Pipeline is not in plan_review stage")

    result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    old_plan = result.scalar_one_or_none()
    new_version = (old_plan.version + 1) if old_plan else 1

    # Store feedback and restart planning
    new_plan = Plan(
        pipeline_run_id=run.id,
        content="",  # Will be filled by planner agent
        version=new_version,
        user_edits=data.feedback,
    )
    db.add(new_plan)

    run.status = "planning"
    run.current_stage = "planning"
    await db.commit()
    await db.refresh(new_plan)

    publish_stage(str(run_id), "planning")
    await _enqueue_if_project_idle(db, run)  # re-enqueue rq job

    return new_plan


@router.post("/pipelines/{run_id}/plan/refine", response_model=PlanResponse)
async def refine_plan(
    run_id: UUID,
    data: PlanRefineRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    if run.status != "plan_review":
        raise HTTPException(status_code=400, detail="Pipeline is not in plan_review stage")

    result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="No plan to refine")

    prompt = f"""You are a software architect. A human reviewer has asked you to update the following implementation plan based on their instructions.

=== CURRENT PLAN ===
{plan.content}
=== END OF PLAN ===

=== HUMAN INSTRUCTIONS ===
{data.instructions}
=== END OF INSTRUCTIONS ===

Please rewrite the plan incorporating the human's instructions. Keep the same structure and level of detail. Output ONLY the updated plan content — no preamble, no explanation, no markdown fences around the entire output."""

    # Pure text refinement: run in an empty scratch dir with ALL tools disabled so the (user-supplied)
    # instructions can never make Claude touch the filesystem or run commands.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="autodev-refine-") as scratch:
        try:
            updated_content, exit_code, _sid = await run_claude(
                scratch, prompt, plan_mode=False, disable_tools=True, timeout=180,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Claude failed to refine the plan: {exc}")

    if exit_code == 124:
        raise HTTPException(status_code=504, detail="Plan refinement timed out — try shorter instructions")
    if exit_code != 0 or not updated_content.strip():
        raise HTTPException(status_code=500, detail="Claude failed to refine the plan")

    plan.content = updated_content.strip()
    plan.user_edits = data.instructions
    await db.commit()
    await db.refresh(plan)

    return plan
