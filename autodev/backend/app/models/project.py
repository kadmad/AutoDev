import uuid
from datetime import datetime
from sqlalchemy import String, DateTime, Text, ForeignKey, JSON, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID

from app.database import Base
from app.models.types import EncryptedText


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    monolithic_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Path to a VS Code *.code-workspace file (or a directory of repos): multi-repo / microservice projects
    workspace_file: Mapped[str | None] = mapped_column(Text, nullable=True)
    frontend_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    backend_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    frontend_tech: Mapped[str | None] = mapped_column(String(50), nullable=True)
    backend_tech: Mapped[str | None] = mapped_column(String(50), nullable=True)
    test_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    gitlab_repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    gitlab_project_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gitlab_token: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)  # encrypted at rest
    base_branch: Mapped[str] = mapped_column(String(100), default="develop")
    pr_checklist: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Free-text context for test planning + Playwright runs (test accounts/shops, navigation, no-go areas).
    # Sent to Claude on every run — never put real passwords here (use the saved browser login).
    test_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    git_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)  # "github", "gitlab", or None
    repo_full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)  # "owner/repo" for monolithic/shared repo
    # Per-service git settings (split-repo projects where frontend + backend live in separate repos)
    frontend_repo_full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    backend_repo_full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    frontend_base_branch: Mapped[str | None] = mapped_column(String(100), nullable=True)
    backend_base_branch: Mapped[str | None] = mapped_column(String(100), nullable=True)
    zoho_portal_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    zoho_project_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    zoho_project_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    server_start_command: Mapped[str | None] = mapped_column(Text, nullable=True)  # e.g. "uvicorn main:app --port 8001"
    server_port: Mapped[int | None] = mapped_column(nullable=True)  # port the server listens on
    # Workspace-only: [{name, repo, command, port, cwd?}] — started together for Playwright/API tests
    workspace_services: Mapped[list | None] = mapped_column(JSON, nullable=True)
    human_intervention: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # True: right after the project is created, import the developer's open Zoho tasks (as 'imported',
    # never started automatically). False (manual): nothing is fetched; add tasks by URL or webhook.
    import_open_tasks: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Comma-separated Zoho status names to import (e.g. "Open, In Progress"). Empty = all non-closed.
    zoho_import_statuses: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When True (default): fork a feature branch from base_branch (worktree) for changes.
    # When False: write changes on the currently checked-out branch; auto_create_pr is forced off.
    create_feature_branch: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # When True, after tests AutoDev commits/pushes and opens PRs against base_branch (per repo for workspaces).
    # When False, changes stay in local worktrees/branches for you to review and raise PRs yourself.
    # Requires create_feature_branch=True.
    auto_create_pr: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = relationship("User", back_populates="projects")
    pipeline_runs = relationship("PipelineRun", back_populates="project", cascade="all, delete-orphan")
