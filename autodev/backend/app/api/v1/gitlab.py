from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from uuid import UUID
from typing import Optional
from pydantic import BaseModel

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.models.project import Project
from app.models.pipeline_run import PipelineRun
from app.models.merge_request import MergeRequest
from app.schemas.pipeline import MergeRequestResponse
from app.services.redis_service import publish_stage

router = APIRouter()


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


@router.get("/pipelines/{run_id}/mr", response_model=MergeRequestResponse)
async def get_mr(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    result = await db.execute(
        select(MergeRequest)
        .where(MergeRequest.pipeline_run_id == run.id)
        .order_by(MergeRequest.created_at.desc())
        .limit(1)
    )
    mr = result.scalar_one_or_none()
    if not mr:
        raise HTTPException(status_code=404, detail="No merge request created yet")
    return mr


class ConfirmMergeRequest(BaseModel):
    mr_id: Optional[UUID] = None  # If set, mark only this MR; if None, mark all


@router.post("/pipelines/{run_id}/mr/confirm-merge")
async def confirm_merge(
    run_id: UUID,
    data: ConfirmMergeRequest = ConfirmMergeRequest(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    run = await _get_run(run_id, current_user, db)
    if run.status not in ("mr_open", "pr_open"):
        raise HTTPException(status_code=400, detail="Pipeline is not in pr_open stage")

    # Load all MRs for this pipeline run
    all_mrs_result = await db.execute(
        select(MergeRequest).where(MergeRequest.pipeline_run_id == run.id)
    )
    all_mrs = list(all_mrs_result.scalars().all())

    if data.mr_id:
        # Mark a specific MR as merged
        for mr in all_mrs:
            if mr.id == data.mr_id:
                mr.status = "merged"
                break
        else:
            raise HTTPException(status_code=404, detail="Merge request not found for this pipeline")
    else:
        # No specific MR — mark all as merged (backward compat / single-repo)
        for mr in all_mrs:
            mr.status = "merged"

    await db.commit()

    # Complete only when all open MRs are now merged
    open_mrs = [mr for mr in all_mrs if mr.status not in ("merged", "closed")]
    if not open_mrs:
        run.status = "completed"
        run.current_stage = "completed"
        await db.commit()
        publish_stage(str(run_id), "completed")
        return {"status": "completed", "all_merged": True}

    return {"status": "partial_merge", "remaining": len(open_mrs), "all_merged": False}
