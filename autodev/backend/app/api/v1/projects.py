import os
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from uuid import UUID

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.models.project import Project
from app.schemas.project import ProjectCreate, ProjectUpdate, ProjectResponse, TECH_STACKS
from app.services.workspace import scan_workspace, parse_vscode_tasks
from pydantic import BaseModel

router = APIRouter()


# Columns that cannot be NULL — a null in an update payload means "leave unchanged".
_NOT_NULL_FIELDS = {
    "name", "base_branch", "human_intervention", "import_open_tasks",
    "create_feature_branch", "auto_create_pr",
}


def _coerce_branch_pr_flags(data: dict) -> dict:
    """auto_create_pr requires create_feature_branch; force PR off when branching is off."""
    create_branch = data.get("create_feature_branch", True)
    if create_branch is False:
        data["auto_create_pr"] = False
    return data


# NOTE: static paths must be declared BEFORE "/projects/{project_id}", otherwise
# "tech-stacks" is parsed as a UUID and the request fails with 422.
@router.get("/projects/tech-stacks")
async def get_tech_stacks():
    return TECH_STACKS


class WorkspacePreviewRequest(BaseModel):
    path: str


def _scan_to_dict(scan) -> dict:
    return {
        "root": scan.root,
        "warnings": scan.warnings,
        "repos": [r.to_dict() for r in scan.repos],
    }


@router.post("/projects/workspace/preview")
async def preview_workspace(data: WorkspacePreviewRequest, current_user: User = Depends(get_current_user)):
    """Resolve a .code-workspace file (or a directory of repos) so the UI can show what will be used."""
    try:
        return _scan_to_dict(await scan_workspace(data.path))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/projects/workspace/detect-services")
async def detect_workspace_services(data: WorkspacePreviewRequest, current_user: User = Depends(get_current_user)):
    """Parse VS Code tasks.json near a workspace into multi-service start commands.

    Ports are left null — fill them in the UI. Only used for workspace-based projects.
    """
    if not data.path or not data.path.strip():
        raise HTTPException(status_code=400, detail="path is required")
    try:
        services, warnings = parse_vscode_tasks(data.path.strip())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))
    return {"services": services, "warnings": warnings}


async def _validate_workspace(path: str | None) -> str | None:
    """Normalise + validate a workspace path (None/empty clears it). Raises 400 when unusable."""
    if not path or not path.strip():
        return None
    try:
        scan = await scan_workspace(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Workspace: {exc}")
    return os.path.realpath(os.path.expanduser(path.strip())) if scan.repos else None


@router.get("/projects", response_model=list[ProjectResponse])
async def list_projects(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Project).where(Project.user_id == current_user.id))
    return result.scalars().all()


@router.post("/projects", response_model=ProjectResponse, status_code=201)
async def create_project(
    data: ProjectCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    project_data = data.model_dump()
    project_data["workspace_file"] = await _validate_workspace(project_data.get("workspace_file"))
    # Multi-service starts are workspace-only
    if not project_data.get("workspace_file"):
        project_data["workspace_services"] = None
    project_data = _coerce_branch_pr_flags(project_data)
    project = Project(user_id=current_user.id, **project_data)
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


@router.get("/projects/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.put("/projects/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: UUID,
    data: ProjectUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # exclude_unset (not exclude_none): fields the client explicitly sends as null are CLEARED
    # (e.g. removing server_port). Only NOT NULL columns ignore nulls.
    updates = data.model_dump(exclude_unset=True)
    for field in list(updates):
        if updates[field] is None and field in _NOT_NULL_FIELDS:
            del updates[field]
    # The edit form never receives the stored token, so an empty value means "unchanged".
    if not updates.get("gitlab_token"):
        updates.pop("gitlab_token", None)
    # Only re-validate the workspace when it is being changed (a moved file must not block other edits)
    if "workspace_file" in updates and updates["workspace_file"] != project.workspace_file:
        updates["workspace_file"] = await _validate_workspace(updates["workspace_file"])
    elif "workspace_file" in updates:
        del updates["workspace_file"]
    # Multi-service starts are workspace-only
    effective_ws = updates["workspace_file"] if "workspace_file" in updates else project.workspace_file
    if not effective_ws:
        updates["workspace_services"] = None
    # Merge with current flags so coerce sees the full picture
    merged = {
        "create_feature_branch": updates.get(
            "create_feature_branch", getattr(project, "create_feature_branch", True)
        ),
        "auto_create_pr": updates.get(
            "auto_create_pr", getattr(project, "auto_create_pr", False)
        ),
    }
    coerced = _coerce_branch_pr_flags(merged)
    if "create_feature_branch" in updates or coerced["auto_create_pr"] != getattr(project, "auto_create_pr", False):
        updates["auto_create_pr"] = coerced["auto_create_pr"]
    for field, value in updates.items():
        setattr(project, field, value)

    await db.commit()
    await db.refresh(project)
    return project


@router.get("/projects/{project_id}/workspace")
async def get_project_workspace(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Repositories currently resolved from the project's workspace file ({repos: []} if none)."""
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if not project.workspace_file:
        return {"root": None, "warnings": [], "repos": []}
    try:
        return _scan_to_dict(await scan_workspace(project.workspace_file))
    except ValueError as exc:
        return {"root": None, "warnings": [str(exc)], "repos": []}


@router.delete("/projects/{project_id}", status_code=204)
async def delete_project(
    project_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == current_user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    await db.delete(project)
    await db.commit()
