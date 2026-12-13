"""
Pipeline Orchestrator — state machine that drives pipeline runs.
Called by the rq worker for each pipeline run.
"""
import asyncio
import os
import traceback
from typing import Optional
from uuid import UUID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.pipeline_run import PipelineRun
from app.models.project import Project
from app.models.plan import Plan
from app.models.test_result import TestResult
from app.models.merge_request import MergeRequest
from app.models.user import ZohoConfig
from app.models.git_config import GitConfig
import re
import json
import uuid as _uuid
from app.agents.planner import PlannerAgent
from app.agents.backend_developer import BackendDeveloperAgent
from app.agents.frontend_developer import FrontendDeveloperAgent
from app.agents.monolithic_developer import MonolithicDeveloperAgent
from app.agents.pr_creator import PRCreatorAgent, PRCreatorAgent as PRC
from app.agents.zoho_updater import ZohoUpdaterAgent
from app.services.redis_service import (
    publish_stage, publish_log, publish_pipeline_event, is_cancelled,
)
from app.services.redaction import redact
from app.services import github_service
from app.services import workspace as wsvc
from app.services.claude_service import is_token_exhausted, extract_retry_hint


CANCELLED_MESSAGE = "Cancelled by user"


class PipelineCancelled(Exception):
    """Raised at orchestrator checkpoints once the user has cancelled the run."""


def _raise_if_cancelled(run_id) -> None:
    if is_cancelled(str(run_id)):
        raise PipelineCancelled()


async def cleanup_run_resources(run: PipelineRun, project: Project):
    """Stop the run's test server(s) and remove its git worktree (best effort, never raises)."""
    run_id = str(run.id)
    try:
        await _stop_test_servers(run_id, project)
        if run.workspace_repos and run.worktree_path:
            await wsvc.cleanup_workspace(run.workspace_repos, run.worktree_path)
        elif run.worktree_path:
            base_dir = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
            await _cleanup_worktree(base_dir, run.worktree_path, run_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[Orchestrator] cleanup for {run_id} failed: {exc}", flush=True)


async def _finish_cancelled(run_id: str, project_id: str):
    """Leave a cancelled run in a clean terminal state (failed / 'Cancelled by user')."""
    async with AsyncSessionLocal() as db:
        run = await _get_run(db, run_id)
        project = await _get_project(db, project_id)
        if not run:
            return
        run.status = "failed"
        run.error_message = CANCELLED_MESSAGE
        await db.commit()
        if project:
            await cleanup_run_resources(run, project)
            run.worktree_path = None
            await db.commit()
            publish_pipeline_event(str(project.user_id), run_id, "failed", "failed")
        publish_stage(run_id, "failed")
        publish_log(run_id, f"[Orchestrator] Pipeline {CANCELLED_MESSAGE.lower()}")


async def run_pipeline(run_id: str, project_id: str):
    """Main orchestrator entry point — called by rq worker."""
    async with AsyncSessionLocal() as db:
        try:
            run = await _get_run(db, run_id)
            if not run:
                return

            project = await _get_project(db, project_id)
            if not project:
                return

            await _orchestrate(db, run, project)
        except PipelineCancelled:
            try:
                await _finish_cancelled(run_id, project_id)
            except Exception as exc:  # noqa: BLE001
                print(f"[Orchestrator] could not finalise cancelled run {run_id}: {exc}", flush=True)
        except Exception as e:
            # Fetch run again in case the session is poisoned
            tb = traceback.format_exc()
            error_msg = repr(e) if not str(e) else str(e)
            print(f"[Orchestrator] UNCAUGHT EXCEPTION for run {run_id}:\n{tb}", flush=True)
            try:
                async with AsyncSessionLocal() as db2:
                    run2 = await _get_run(db2, run_id)
                    if run2:
                        await _fail(db2, run2, error_msg)
            except Exception:
                pass


async def _orchestrate(db: AsyncSession, run: PipelineRun, project: Project):
    run_id = str(run.id)

    # Always refresh from DB — user may have toggled human_intervention after the job was enqueued
    await db.refresh(run)
    _raise_if_cancelled(run_id)

    # Stage: task_received → planning
    if run.status == "task_received":
        # Immediately mark In Progress in Zoho before doing anything else
        await _update_zoho(db, run, project, "planning")
        await _transition(db, run, "planning")

    # Stage: planning → plan_review (human) OR developing (auto-mode)
    if run.status == "planning":
        _raise_if_cancelled(run_id)
        await _do_planning(db, run, project)
        if run.status == "plan_review":
            return  # Human gate — wait for user approval
        # human_intervention=False: plan was auto-approved, status is now "developing" — fall through

    # Stage: developing (triggered by /plan/approve OR auto-approved above)
    came_from_development = False
    if run.status == "developing":
        _raise_if_cancelled(run_id)
        await _do_development(db, run, project)
        came_from_development = True
        # Fall through: _do_development transitions to "testing"

    # Stage: testing — run playwright tests, then pause OR auto-advance
    if run.status == "testing":
        _raise_if_cancelled(run_id)
        if came_from_development:
            # Always re-run: fresh code was just written, playwright must re-test
            await _do_testing(db, run, project)
        else:
            # Re-enqueued while paused at testing (e.g. server restart) —
            # only run setup if no scenarios exist yet.
            existing = await db.execute(
                select(TestResult).where(TestResult.pipeline_run_id == run.id).limit(1)
            )
            tr = existing.scalar_one_or_none()
            has_scenarios = tr and tr.scenarios and tr.scenarios not in ('[]', '', 'null')
            if not has_scenarios:
                await _do_testing(db, run, project)
        # Re-fetch run: _do_testing uses fresh inner sessions that don't update
        # the outer `run` object — refresh ensures we see the committed status.
        await db.refresh(run)
        if run.status == "testing":
            return  # Still at human gate (human_intervention=True OR playwright tests failed)
        # human_intervention=False and all tests passed: status is "creating_mr" — fall through

    # Stage: creating_mr (triggered by /tests/approve OR auto-advanced above)
    if run.status == "creating_mr":
        _raise_if_cancelled(run_id)
        await db.refresh(run)  # Ensure run is fresh/persistent before _do_create_mr
        await _do_create_mr(db, run, project)
        return


async def _get_resume_session_id(db: AsyncSession, pipeline_run_id, agent_type: str) -> Optional[str]:
    """Return the most recent claude_session_id for the given agent type, if any."""
    from app.models.agent_run import AgentRun
    result = await db.execute(
        select(AgentRun)
        .where(
            AgentRun.pipeline_run_id == pipeline_run_id,
            AgentRun.agent_type == agent_type,
            AgentRun.claude_session_id.isnot(None),
        )
        .order_by(AgentRun.started_at.desc())
        .limit(1)
    )
    ar = result.scalar_one_or_none()
    return ar.claude_session_id if ar else None


async def _do_planning(db: AsyncSession, run: PipelineRun, project: Project):
    run_id = str(run.id)

    # Find previous feedback if replanning
    last_plan_result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    last_plan = last_plan_result.scalar_one_or_none()
    feedback = last_plan.user_edits if last_plan else ""

    agent = PlannerAgent(run_id)
    cwd = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
    workspace_repos = None
    if project.workspace_file:
        try:
            scan = await wsvc.scan_workspace(project.workspace_file)
        except ValueError as exc:
            await _fail(db, run, f"Workspace could not be read: {exc}")
            return
        cwd = scan.root
        workspace_repos = [r.to_dict() for r in scan.repos]
        publish_log(run_id, f"[Orchestrator] Workspace: {len(scan.repos)} repositories — "
                            + ", ".join(r.name for r in scan.repos))
        for w in scan.warnings:
            publish_log(run_id, f"[Orchestrator] Workspace warning: {w}")

    # Resume the previous claude session if one exists (token-exhausted resume)
    resume_sid = await _get_resume_session_id(db, run.id, "planner")
    if resume_sid:
        publish_log(run_id, f"[Orchestrator] Resuming planner session {resume_sid}")

    result = await agent.run(
        project_dir=cwd,
        frontend_tech=project.frontend_tech or "react",
        backend_tech=project.backend_tech or "fastapi",
        task_title=run.zoho_task_title or "Untitled Task",
        task_description=run.zoho_task_description or "",
        previous_feedback=feedback,
        resume_session_id=resume_sid,
        workspace_repos=workspace_repos,
        test_instructions=project.test_instructions or "",
        db=db,
    )

    if not result.success:
        combined = (result.output or "") + " " + (result.error or "")
        if is_token_exhausted(combined):
            publish_log(run_id, "[Orchestrator] Token exhaustion detected in planner — pausing pipeline")
            await _fail(db, run, _token_exhausted_msg("planning", combined))
        else:
            await _fail(db, run, result.error or "Planning failed")
        return

    # Upsert plan (update content if replanning, else create)
    from datetime import datetime
    version = (last_plan.version if last_plan else 0) + 1
    if last_plan and not last_plan.content:
        # Empty plan created by replan API — fill it
        last_plan.content = result.output
        last_plan.version = version
        saved_plan = last_plan
    else:
        saved_plan = Plan(
            pipeline_run_id=run.id,
            content=result.output,
            version=version,
        )
        db.add(saved_plan)

    if not run.human_intervention:
        # Auto-mode: stamp approved_at and go straight to developing
        publish_log(run_id, "[Orchestrator] Auto-mode: human_intervention=False — auto-approving plan")
        if not saved_plan.approved_at:
            saved_plan.approved_at = datetime.utcnow()
        await _transition(db, run, "developing")
        await db.commit()
        publish_stage(run_id, "developing")
        # Zoho plan comment only after approval (auto-approve counts)
        await _update_zoho(db, run, project, "plan_review", comment=_fmt_plan_comment(result.output))
    else:
        # Human gate: do NOT post the plan to Zoho yet — wait until Approve
        await _transition(db, run, "plan_review")
        await db.commit()
        publish_stage(run_id, "plan_review")


async def _setup_feature_branch(project_dir: str, base_branch: str, branch_name: str, run_id: str):
    """Checkout base branch, pull latest, then create a clean feature branch."""
    async def _git(*args):
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode, out.decode().strip(), err.decode().strip()

    # 1. Stash any uncommitted changes so checkout doesn't fail
    rc, out, err = await _git("stash")
    if out or err:
        publish_log(run_id, f"[git:{project_dir}] stash → {out or err}")

    # 2. Checkout base branch (e.g. develop / main)
    rc, out, err = await _git("checkout", base_branch)
    if rc == 0:
        publish_log(run_id, f"[git:{project_dir}] checkout {base_branch} ✓")
    else:
        publish_log(run_id, f"[git:{project_dir}] WARNING: checkout {base_branch} failed: {err}")
        return  # Can't continue safely

    # 3. Pull latest from remote
    rc, out, err = await _git("pull", "origin", base_branch)
    if rc == 0:
        publish_log(run_id, f"[git:{project_dir}] pull origin {base_branch} ✓")
    else:
        publish_log(run_id, f"[git:{project_dir}] WARNING: pull failed: {err}")

    # 4. Delete existing feature branch if present (clean slate for re-runs)
    rc, _, _ = await _git("rev-parse", "--verify", branch_name)
    if rc == 0:
        rc2, _, err2 = await _git("branch", "-D", branch_name)
        if rc2 == 0:
            publish_log(run_id, f"[git:{project_dir}] deleted existing branch {branch_name}")
        else:
            publish_log(run_id, f"[git:{project_dir}] WARNING: could not delete {branch_name}: {err2}")

    # 5. Create fresh feature branch from latest base branch
    rc, out, err = await _git("checkout", "-b", branch_name)
    if rc == 0:
        publish_log(run_id, f"[git:{project_dir}] created branch {branch_name} ✓")
    else:
        publish_log(run_id, f"[git:{project_dir}] WARNING: checkout -b {branch_name} failed: {err}")


def next_stage_after_tests(project: Project) -> str:
    """Where to go after testing: PRs only when feature-branch mode + auto_create_pr are on."""
    if not getattr(project, "create_feature_branch", True):
        return "local_ready"
    return "creating_mr" if getattr(project, "auto_create_pr", False) else "local_ready"


async def finish_without_pr(db: AsyncSession, run: PipelineRun, project: Project, reason: str = ""):
    """Stop after local changes — keep worktrees so the developer can inspect / raise PRs manually."""
    run_id = str(run.id)
    publish_log(run_id, "[Orchestrator] Auto-create PR is OFF — leaving changes local (no push / no PR).")
    if reason:
        publish_log(run_id, f"[Orchestrator] {reason}")
    branch = run.worktree_branch or run.feature_branch
    if run.workspace_repos:
        for e in run.workspace_repos:
            publish_log(
                run_id,
                f"[Orchestrator] Local: {e['name']} → {e.get('worktree_path')} "
                f"(branch {e.get('branch')} from {e.get('base_branch')})",
            )
    elif run.worktree_path:
        publish_log(run_id, f"[Orchestrator] Local worktree: {run.worktree_path} (branch {branch})")
    else:
        publish_log(run_id, f"[Orchestrator] Changes are on local branch {branch!r} in the project directories.")
    publish_log(
        run_id,
        "[Orchestrator] Review locally, then open PRs yourself against the project's base branch. "
        "Or use Create PRs on this run if you change your mind.",
    )
    await _transition(db, run, "local_ready")
    await db.commit()
    publish_stage(run_id, "local_ready")
    await _update_zoho(
        db, run, project, "creating_mr",  # ~90% — work done, waiting on human for merge/PR
        comment=(
            "✅ AutoDev finished the implementation locally. "
            "Auto-create PR is off — please review the changes and open the PR yourself.\n"
            + (f"Branch: `{branch}`" if branch else "")
        ),
    )


def _is_dual_repo(project: Project) -> bool:
    """True when frontend and backend live in separate git repositories."""
    if project.monolithic_dir:
        return False
    if not (project.frontend_dir and project.backend_dir):
        return False
    fe_repo = (project.frontend_repo_full_name or project.repo_full_name or "").strip()
    be_repo = (project.backend_repo_full_name or project.repo_full_name or "").strip()
    # Dual-repo only when BOTH repos are configured and they differ
    return bool(fe_repo and be_repo and fe_repo != be_repo)


def _dir_base_branch(project: Project, d: str) -> str:
    """Return the appropriate base branch for a given project directory."""
    if d == project.backend_dir:
        return project.backend_base_branch or project.base_branch or "develop"
    if d == project.frontend_dir:
        return project.frontend_base_branch or project.base_branch or "develop"
    return project.base_branch or "develop"


def resolve_test_cwd(run: PipelineRun, project: Project) -> str:
    """Directory the project's test server must be started from for this run.

    Uses the run's isolated worktree when there is one (so tests exercise THIS run's code), mapped
    to the backend/frontend sub-directory for split projects; otherwise the project directories.
    """
    base = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
    if run.workspace_repos and run.worktree_path:
        # staging dir holding one sub-directory per repository — the server command can `cd <repo> && …`
        return run.worktree_path
    if run.worktree_path:
        for sub in (project.backend_dir, project.frontend_dir):
            if sub and not project.monolithic_dir:
                return _worktree_subdir(base, sub, run.worktree_path)
        return run.worktree_path
    return base


def _worktree_subdir(project_dir: str, sub_dir: str, worktree_path: str) -> str:
    """
    Map an original project sub-directory into the equivalent path inside a worktree.

    Example:
        project_dir  = /projects/myapp
        sub_dir      = /projects/myapp/backend
        worktree_path = /projects/myapp/.autodev_worktrees/pipeline-abc/
        → /projects/myapp/.autodev_worktrees/pipeline-abc/backend
    """
    try:
        rel = os.path.relpath(sub_dir, project_dir)
        if rel == ".":
            return worktree_path
        return os.path.join(worktree_path, rel)
    except ValueError:
        # relpath fails across drives on Windows — fall back to original
        return sub_dir


async def _do_development(db: AsyncSession, run: PipelineRun, project: Project):
    run_id = str(run.id)

    # Get approved plan
    plan_result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id, Plan.approved_at.isnot(None))
        .order_by(Plan.version.desc())
        .limit(1)
    )
    plan = plan_result.scalar_one_or_none()
    plan_content = plan.content if plan else ""

    await _update_zoho(db, run, project, "developing", comment=_fmt_dev_start_comment(run, project))

    use_feature_branch = getattr(project, "create_feature_branch", True)
    # Pre-compute branch name so we can set up git before running agents
    branch_name = PRC.make_branch_name(
        run.zoho_task_id or str(run.id),
        run.zoho_task_title or "autodev-task",
        task_number=run.zoho_task_number or "",
    )
    run.feature_branch = branch_name
    await db.commit()

    if project.workspace_file:
        await _do_workspace_development(db, run, project, plan_content)
        return

    project_dir = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
    dual_repo = _is_dual_repo(project)

    if not use_feature_branch:
        # In-place: commit on whatever branch is currently checked out — no new branch / worktree
        current = await _git_current_branch(project_dir)
        run.feature_branch = current or "HEAD"
        run.worktree_branch = run.feature_branch
        run.worktree_path = None
        await db.commit()
        publish_log(
            run_id,
            f"[Orchestrator] create_feature_branch=OFF — writing on current branch "
            f"'{run.feature_branch}' in project dir(s) (no PR path)",
        )
        wt_monolithic = project.monolithic_dir
        wt_backend = project.backend_dir
        wt_frontend = project.frontend_dir
        effective_project_dir = project_dir
        worktree_branch_name = run.feature_branch
    else:
        # --- Worktree isolation ---
        # Skip worktrees for dual-repo projects: worktrees are scoped to one git repo
        # and can't span separate frontend/backend repositories.
        if dual_repo:
            worktree_path = None
            publish_log(run_id, "[Orchestrator] Dual-repo project — skipping worktree isolation")
        else:
            worktree_path = await _create_worktree(
                project_dir, run_id, _dir_base_branch(project, project_dir), branch_name=branch_name,
            )

        if worktree_path:
            publish_log(run_id, f"[Orchestrator] Worktree created at {worktree_path} on {branch_name}")
            run.worktree_path = worktree_path
            run.worktree_branch = branch_name
            await db.commit()
            # Use worktree paths for all agents
            wt_monolithic = _worktree_subdir(project_dir, project.monolithic_dir, worktree_path) if project.monolithic_dir else None
            wt_backend = _worktree_subdir(project_dir, project.backend_dir, worktree_path) if project.backend_dir else None
            wt_frontend = _worktree_subdir(project_dir, project.frontend_dir, worktree_path) if project.frontend_dir else None
            effective_project_dir = worktree_path
            # The worktree is already on its own branch (created by `git worktree add -b`).
            # No need to run _setup_feature_branch — the branch is already isolated.
            worktree_branch_name = run.worktree_branch
        else:
            publish_log(run_id, "[Orchestrator] Worktree creation skipped — using project dir(s) directly")
            wt_monolithic = project.monolithic_dir
            wt_backend = project.backend_dir
            wt_frontend = project.frontend_dir
            effective_project_dir = project_dir
            worktree_branch_name = branch_name
            # Classic path: set up feature branch in each project dir using its own base branch
            dirs_seen_classic: set[str] = set()
            for d in [project.monolithic_dir, project.backend_dir, project.frontend_dir]:
                if d and d not in dirs_seen_classic:
                    dirs_seen_classic.add(d)
                    dir_base = _dir_base_branch(project, d)
                    await _setup_feature_branch(d, dir_base, branch_name, run_id)

    # Capture HEAD SHA before agents run so we can undo any commits they make
    head_before = await _git_head_sha(effective_project_dir)

    tasks = []
    task_number = run.zoho_task_number or ""

    if project.monolithic_dir and wt_monolithic:
        # Single agent handles everything in one directory (Django, Rails, etc.)
        publish_log(run_id, f"[Orchestrator] Monolithic project — running single agent in {wt_monolithic}")
        mono_agent = MonolithicDeveloperAgent(run_id)
        tech_stack = " + ".join(filter(None, [project.backend_tech, project.frontend_tech]))
        mono_resume_sid = await _get_resume_session_id(db, run.id, "monolithic_dev")
        if mono_resume_sid:
            publish_log(run_id, f"[Orchestrator] Resuming monolithic_dev session {mono_resume_sid}")
        tasks.append(mono_agent.run(
            project_dir=wt_monolithic,
            task_title=run.zoho_task_title or "",
            approved_plan=plan_content,
            tech_stack=tech_stack,
            task_number=task_number,
            resume_session_id=mono_resume_sid,
            db=db,
        ))
    else:
        # Separate backend / frontend agents run in parallel
        if project.backend_dir and wt_backend:
            backend_agent = BackendDeveloperAgent(run_id)
            be_resume_sid = await _get_resume_session_id(db, run.id, "backend_dev")
            if be_resume_sid:
                publish_log(run_id, f"[Orchestrator] Resuming backend_dev session {be_resume_sid}")
            tasks.append(backend_agent.run(
                backend_dir=wt_backend,
                backend_tech=project.backend_tech or "fastapi",
                task_title=run.zoho_task_title or "",
                approved_plan=plan_content,
                task_number=task_number,
                resume_session_id=be_resume_sid,
                db=db,
            ))

        if project.frontend_dir and wt_frontend:
            frontend_agent = FrontendDeveloperAgent(run_id)
            fe_resume_sid = await _get_resume_session_id(db, run.id, "frontend_dev")
            if fe_resume_sid:
                publish_log(run_id, f"[Orchestrator] Resuming frontend_dev session {fe_resume_sid}")
            tasks.append(frontend_agent.run(
                frontend_dir=wt_frontend,
                frontend_tech=project.frontend_tech or "react",
                task_title=run.zoho_task_title or "",
                approved_plan=plan_content,
                task_number=task_number,
                resume_session_id=fe_resume_sid,
                db=db,
            ))

    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception) or (hasattr(r, "success") and not r.success):
                error = str(r) if isinstance(r, Exception) else r.error
                output = "" if isinstance(r, Exception) else (r.output or "")
                combined = output + " " + (error or "")
                if is_token_exhausted(combined):
                    publish_log(run_id, "[Orchestrator] Token exhaustion detected in developer agent — pausing pipeline")
                    await _fail(db, run, _token_exhausted_msg("developing", combined))
                else:
                    await _fail(db, run, f"Development failed: {error}")
                return

    # Safety net: if the agents committed despite being told not to, undo those
    # commits while keeping all file changes in the working directory.
    if head_before:
        await _undo_agent_commits(effective_project_dir, head_before, run_id)

    await _transition(db, run, "testing")
    await db.commit()
    publish_stage(run_id, "testing")


async def _do_workspace_development(db: AsyncSession, run: PipelineRun, project: Project, plan_content: str):
    """Multi-repo development: one git worktree per affected repository, one Claude session across all."""
    run_id = str(run.id)
    try:
        scan = await wsvc.scan_workspace(project.workspace_file)
    except ValueError as exc:
        await _fail(db, run, f"Workspace could not be read: {exc}")
        return

    # Drop leftovers of an earlier attempt (e.g. resume from developing) before choosing again
    if run.workspace_repos:
        await wsvc.cleanup_workspace(run.workspace_repos, run.worktree_path)
        run.workspace_repos = None
        run.worktree_path = None
        await db.commit()

    chosen, how = wsvc.select_affected_repos(plan_content, scan.repos)
    publish_log(run_id, f"[Orchestrator] Affected repositories ({how}): " + ", ".join(r.name for r in chosen))

    use_feature_branch = getattr(project, "create_feature_branch", True)
    branch_name = PRC.make_branch_name(
        run.zoho_task_id or run_id,
        run.zoho_task_title or "autodev-task",
        task_number=run.zoho_task_number or "",
    )

    if use_feature_branch:
        staging, entries, warnings = await wsvc.create_workspace_worktrees(
            run_id, chosen, project.base_branch, branch=branch_name,
        )
        for w in warnings:
            publish_log(run_id, f"[Orchestrator] Workspace warning: {w}")
        if not entries:
            await _fail(db, run, "Could not create a worktree in any affected repository: " + "; ".join(warnings))
            return
        run.worktree_branch = branch_name
        run.feature_branch = branch_name
    else:
        # In-place on each repo's current branch (no worktree / no new branch / no PR)
        staging, entries, warnings = await wsvc.workspace_inplace_entries(run_id, chosen)
        for w in warnings:
            publish_log(run_id, f"[Orchestrator] Workspace warning: {w}")
        if not entries:
            await _fail(db, run, "No usable repositories for in-place development: " + "; ".join(warnings))
            return
        # Prefer a shared branch name if all repos share one; else first
        branches = {e["branch"] for e in entries if e.get("branch")}
        run.feature_branch = next(iter(branches)) if len(branches) == 1 else (entries[0].get("branch") or "HEAD")
        run.worktree_branch = run.feature_branch
        publish_log(
            run_id,
            f"[Orchestrator] create_feature_branch=OFF — writing in-place on current branch(es) "
            f"(no PR path): " + ", ".join(f"{e['name']}@{e['branch']}" for e in entries),
        )

    run.workspace_repos = entries
    run.worktree_path = staging
    await db.commit()
    for e in entries:
        publish_log(
            run_id,
            f"[Orchestrator] {e['name']}: {e['worktree_path']} "
            f"({e['branch']}" + (f" from {e['base_branch']}" if e.get("base_branch") and not e.get("inplace") else " inplace") + ")",
        )

    agent = MonolithicDeveloperAgent(run_id)
    resume_sid = await _get_resume_session_id(db, run.id, "monolithic_dev")
    result = await agent.run(
        project_dir=staging,
        task_title=run.zoho_task_title or "",
        approved_plan=plan_content,
        tech_stack=" + ".join(filter(None, [project.backend_tech, project.frontend_tech])),
        task_number=run.zoho_task_number or "",
        resume_session_id=resume_sid,
        workspace_repos=entries,
        db=db,
    )
    if not result.success:
        combined = (result.output or "") + " " + (result.error or "")
        if is_token_exhausted(combined):
            publish_log(run_id, "[Orchestrator] Token exhaustion detected in developer agent — pausing pipeline")
            await _fail(db, run, _token_exhausted_msg("developing", combined))
        else:
            await _fail(db, run, f"Development failed: {result.error}")
        return

    # Safety net: undo commits the agent made despite instructions (changes stay in the working tree)
    for e in entries:
        if await wsvc.reset_agent_commits(e):
            publish_log(run_id, f"[Orchestrator] {e['name']}: undid commits made by the agent (changes kept)")

    changed = [e["name"] for e in entries if await wsvc.has_changes(e)]
    publish_log(run_id, "[Orchestrator] Repositories with changes: " + (", ".join(changed) or "none"))
    if not changed:
        # The agent exited 0 without editing anything (e.g. every tool call was blocked by a hook).
        # Don't advance to testing with nothing to test — surface what the agent said instead.
        tail = (result.output or "").strip()[-600:]
        await _fail(
            db, run,
            "Development produced no changes in any repository."
            + (f" Agent's last output: {tail}" if tail else ""),
        )
        return

    await _transition(db, run, "testing")
    await db.commit()
    publish_stage(run_id, "testing")


async def _create_workspace_mrs(
    db: AsyncSession, run: PipelineRun, project: Project, common_kwargs: dict,
    default_provider: Optional[str], default_token: str, parse_mr_output,
) -> Optional[list]:
    """One PR/MR per changed repository. Returns the MergeRequests, or None after failing the run.

    Idempotent: repositories that already have a MergeRequest row for this run are skipped, so a
    retry after a partial failure only creates what is missing.
    """
    run_id = str(run.id)
    entries = run.workspace_repos or []
    existing = (await db.execute(
        select(MergeRequest).where(MergeRequest.pipeline_run_id == run.id)
    )).scalars().all()
    done = {m.repo_name for m in existing if m.repo_name}
    created: list[MergeRequest] = list(existing)

    changed = [e for e in entries if await wsvc.has_changes(e)]
    if not changed and not done:
        await _fail(db, run, "The agent made no changes in any workspace repository — nothing to open a PR for.")
        return None

    names = ", ".join(e["name"] for e in changed)

    async def token_for(provider: Optional[str]) -> str:
        if provider == default_provider and default_token:
            return default_token
        if provider:
            gc = (await db.execute(
                select(GitConfig).where(GitConfig.user_id == project.user_id, GitConfig.provider == provider)
            )).scalar_one_or_none()
            if gc and gc.access_token:
                return gc.access_token
        return (project.gitlab_token or "") if provider == "gitlab" else default_token

    for e in changed:
        if e["name"] in done:
            continue
        provider = e.get("provider") or default_provider
        if not provider or not e.get("repo_full_name"):
            await _fail(
                db, run,
                f"{e['name']}: cannot create a PR — its 'origin' remote ({e.get('remote_url') or 'none'}) "
                "is not a recognised GitHub/GitLab repository.",
                cleanup=False,
            )
            return None
        kwargs = dict(common_kwargs)
        kwargs.update(
            git_provider=provider,
            git_token=await token_for(provider),
            gitlab_repo_url=e.get("https_url") or "" if provider == "gitlab" else "",
            gitlab_project_id="",
            gitlab_token=await token_for("gitlab") if provider == "gitlab" else "",
            feature_branch=e["branch"],
            extra_description=(
                f"\n## Multi-repository change\nThis PR is one part of a change spanning: {names}.\n"
                f"This PR covers: **{e['name']}**.\n"
            ),
        )
        # Prefer the project's configured base branch for every workspace repo (they share that branch name).
        target_base = (project.base_branch or e.get("base_branch") or "main").strip()
        publish_log(run_id, f"[Orchestrator] PR for {e['name']}: {e['repo_full_name']} ({target_base}) via {provider}")
        res = await PRCreatorAgent(run_id).run(
            base_branch=target_base, repo_full_name=e["repo_full_name"],
            project_dir=e["worktree_path"], **kwargs,
        )
        if not res.success:
            await _fail(db, run, f"{e['name']}: {res.error or 'PR creation failed'}", cleanup=False)
            return None
        url, mid, actual_base = parse_mr_output(res.output, target_base)
        mr = MergeRequest(
            pipeline_run_id=run.id, gitlab_mr_id=mid, mr_url=url,
            title=f"[AutoDev][{e['name']}] {run.zoho_task_title}",
            source_branch=e["branch"], target_branch=actual_base,
            status="open", repo_type="workspace", repo_name=e["name"],
        )
        db.add(mr)
        await db.commit()  # persist per repo so a later failure keeps the PRs already opened
        created.append(mr)
    return created


async def _do_testing(db: AsyncSession, run: PipelineRun, project: Project):
    run_id = str(run.id)

    await _update_zoho(db, run, project, "testing", comment=_fmt_testing_comment())

    # Get the latest plan (prefer approved, fall back to any)
    plan_result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.approved_at.desc().nullslast(), Plan.version.desc())
        .limit(1)
    )
    plan = plan_result.scalar_one_or_none()
    plan_content = plan.content if plan else ""

    publish_log(run_id, f"[Orchestrator] Plan content length: {len(plan_content)} chars")
    if plan_content:
        # Log the test scenarios section of the plan for debugging
        snippet_start = plan_content.lower().find("manual test")
        if snippet_start == -1:
            snippet_start = plan_content.lower().find("scenario")
        if snippet_start >= 0:
            publish_log(run_id, f"[Orchestrator] Plan snippet: {plan_content[snippet_start:snippet_start+400]}")
    all_scenarios = _extract_scenarios_from_plan(plan_content)
    playwright_scenarios = [s for s in all_scenarios if s.get('type') == 'playwright']
    api_scenarios = _parse_api_scenarios_from_plan(plan_content)
    manual_scenarios = [] if not run.human_intervention else [s for s in all_scenarios if s.get('type') not in ('playwright', 'api')]
    if not run.human_intervention:
        publish_log(run_id, "[Orchestrator] Auto-mode: skipping manual test scenarios")
    publish_log(run_id, f"[Orchestrator] Extracted {len(playwright_scenarios)} playwright + {len(manual_scenarios)} manual scenario(s)")
    for i, s in enumerate(all_scenarios):
        publish_log(run_id, f"[Orchestrator]   [{i+1}] [{s.get('type','manual')}] {s['name']}")

    browser_output = None
    browser_status = "skipped"

    # Determine the working directory for the test server.
    # If a worktree was created during _do_development, use it so tests run
    # against THIS pipeline's isolated code — not the shared project directory.
    test_cwd_base = resolve_test_cwd(run, project)
    ws_mode = _uses_workspace_services(project)
    needs_server = bool(playwright_scenarios or api_scenarios or manual_scenarios)
    servers_kept_alive = False
    run_port: int | None = None

    # ── Workspace multi-service path (VS Code tasks / workspace_services only) ─
    if ws_mode and needs_server:
        keep_alive = bool(manual_scenarios)
        run_port, started = await _start_workspace_test_services(
            run_id, project, run, keep_alive=keep_alive,
        )
        if not run_port:
            publish_log(run_id, "[Orchestrator] Workspace services have no primary port — set Server Port or a service port")
        if playwright_scenarios and run_port:
            try:
                from app.agents.browser_test_agent import BrowserTestAgent
                b_agent = BrowserTestAgent(run_id=run_id)
                b_result = await b_agent.run(
                    project_dir=test_cwd_base,
                    port=run_port,
                    task_title=run.zoho_task_title or "",
                    task_description=run.zoho_task_description or "",
                    scenarios=playwright_scenarios,
                    db=None,
                )
                browser_output = b_result.output
                per_scenario = _parse_per_scenario_results(browser_output or "", playwright_scenarios)
                for s in playwright_scenarios:
                    s['status'] = per_scenario.get(s['id'], 'failed')  # not in the report = not verified
                _attach_scenario_reasons(browser_output or "", playwright_scenarios)
                browser_status = "passed" if all(s['status'] == 'passed' for s in playwright_scenarios) else "failed"
            except Exception as e:
                publish_log(run_id, f"[Orchestrator] Browser tests error: {e}\n{traceback.format_exc()}")
                browser_status = "error"
                for s in playwright_scenarios:
                    s['status'] = 'pending'
        elif playwright_scenarios:
            publish_log(run_id, "[Orchestrator] No primary port — playwright scenarios skipped")
            browser_status = "skipped"
        else:
            publish_log(run_id, "[Orchestrator] No playwright scenarios — skipping browser tests")

        if api_scenarios and run_port:
            publish_log(run_id, f"[Orchestrator] Running {len(api_scenarios)} API test scenario(s) against workspace services…")
            api_scenarios = await _run_api_tests(
                run_id, project, api_scenarios,
                run_port=run_port,
                worktree_cwd=test_cwd_base if run.worktree_path else None,
                skip_server_start=True,
            )
        elif api_scenarios:
            publish_log(run_id, "[Orchestrator] API scenarios found but no primary port — marking skipped")
            for s in api_scenarios:
                s['status'] = 'skipped'

        if keep_alive and started:
            servers_kept_alive = True
            publish_log(run_id, f"[Orchestrator] Workspace services kept alive for manual testing → http://localhost:{run_port}")
        elif started and not keep_alive:
            await _terminate_started_services(started, run_id)

    # ── Standard single-server path (non-workspace projects) ──────────────────
    elif playwright_scenarios and project.server_start_command and project.server_port:
        run_port = _get_run_port(run_id, project.server_port)
        await _kill_port(run_port)
        srv_cmd = _server_cmd_with_port(project.server_start_command, run_port)
        # --noreload prevents Django from spawning a child watcher that survives terminate()
        if "manage.py runserver" in srv_cmd and "--noreload" not in srv_cmd:
            srv_cmd += " --noreload"
        publish_log(run_id, f"[Orchestrator] Starting project server on port {run_port} (cwd={test_cwd_base}): {srv_cmd}")
        srv_log = open(f"/tmp/autodev-srv-{run_id[:8]}.log", "w")
        server_proc = await asyncio.create_subprocess_shell(
            srv_cmd,
            cwd=test_cwd_base,
            stdout=srv_log,
            stderr=srv_log,
        )
        ready = await _wait_for_port(run_port, timeout=40)
        if not ready:
            srv_log.flush()
            try:
                last_lines = open(srv_log.name).read()[-800:]
            except Exception:
                last_lines = ""
            publish_log(run_id, f"[Orchestrator] Server did not come up on port {run_port} after 40s. Log tail:\n{last_lines}")
        else:
            publish_log(run_id, f"[Orchestrator] Server ready on port {run_port}")
            await asyncio.sleep(3)  # extra wait for app to fully initialize
        try:
            from app.agents.browser_test_agent import BrowserTestAgent
            b_agent = BrowserTestAgent(run_id=run_id)
            b_result = await b_agent.run(
                project_dir=test_cwd_base,
                port=run_port,
                task_title=run.zoho_task_title or "",
                task_description=run.zoho_task_description or "",
                scenarios=playwright_scenarios,
                db=None,
            )
            browser_output = b_result.output
            per_scenario = _parse_per_scenario_results(browser_output or "", playwright_scenarios)
            for s in playwright_scenarios:
                s['status'] = per_scenario.get(s['id'], 'failed')  # not in the report = not verified
            _attach_scenario_reasons(browser_output or "", playwright_scenarios)
            browser_status = "passed" if all(s['status'] == 'passed' for s in playwright_scenarios) else "failed"
        except Exception as e:
            publish_log(run_id, f"[Orchestrator] Browser tests error: {e}\n{traceback.format_exc()}")
            browser_status = "error"
            for s in playwright_scenarios:
                s['status'] = 'pending'
        finally:
            try:
                srv_log.close()
            except Exception:
                pass
            if manual_scenarios:
                try:
                    with open(_legacy_pid_file(run_id), "w") as pf:
                        pf.write(str(server_proc.pid))
                except Exception:
                    pass
                servers_kept_alive = True
                publish_log(run_id, f"[Orchestrator] Server kept alive on port {run_port} for manual testing → http://localhost:{run_port}")
            else:
                try:
                    server_proc.terminate()
                except ProcessLookupError:
                    pass
                publish_log(run_id, "[Orchestrator] Project server stopped")
    # ── External server path: user's own server already running on server_port ──
    elif playwright_scenarios and _uses_external_server(project):
        run_port = int(project.server_port)
        if not await _wait_for_port(run_port, timeout=5):
            publish_log(
                run_id,
                f"[Orchestrator] No server listening on port {run_port} — start your app there, then "
                "use Retry on the Playwright scenarios (AutoDev does not start or stop it)",
            )
            browser_status = "skipped"
        else:
            publish_log(run_id, f"[Orchestrator] Using your running server on port {run_port} (not started/stopped by AutoDev)")
            try:
                from app.agents.browser_test_agent import BrowserTestAgent
                b_result = await BrowserTestAgent(run_id=run_id).run(
                    project_dir=test_cwd_base,
                    port=run_port,
                    task_title=run.zoho_task_title or "",
                    task_description=run.zoho_task_description or "",
                    scenarios=playwright_scenarios,
                    db=None,
                )
                browser_output = b_result.output
                per_scenario = _parse_per_scenario_results(browser_output or "", playwright_scenarios)
                for s in playwright_scenarios:
                    s['status'] = per_scenario.get(s['id'], 'failed')  # not in the report = not verified
                _attach_scenario_reasons(browser_output or "", playwright_scenarios)
                browser_status = "passed" if all(s['status'] == 'passed' for s in playwright_scenarios) else "failed"
            except Exception as e:
                publish_log(run_id, f"[Orchestrator] Browser tests error: {e}\n{traceback.format_exc()}")
                browser_status = "error"
                for s in playwright_scenarios:
                    s['status'] = 'pending'
    elif playwright_scenarios:
        publish_log(run_id, "[Orchestrator] No server configured — playwright scenarios skipped")
        browser_status = "skipped"
    else:
        publish_log(run_id, "[Orchestrator] No playwright scenarios — skipping browser tests")

    # Run API tests (standard single-server only — workspace handled above)
    if not ws_mode and api_scenarios and project.server_start_command and project.server_port:
        publish_log(run_id, f"[Orchestrator] Running {len(api_scenarios)} API test scenario(s) with curl + MongoDB…")
        api_scenarios = await _run_api_tests(
            run_id, project, api_scenarios,
            run_port=_get_run_port(run_id, project.server_port),
            worktree_cwd=test_cwd_base if run.worktree_path else None,
        )
    elif not ws_mode and api_scenarios and _uses_external_server(project) and await _wait_for_port(int(project.server_port), timeout=5):
        publish_log(run_id, f"[Orchestrator] Running {len(api_scenarios)} API test scenario(s) against your server on port {project.server_port}…")
        api_scenarios = await _run_api_tests(
            run_id, project, api_scenarios,
            run_port=int(project.server_port),
            worktree_cwd=test_cwd_base if run.worktree_path else None,
            skip_server_start=True,
        )
    elif not ws_mode and api_scenarios:
        publish_log(run_id, "[Orchestrator] API test scenarios found but no server configured — marking as skipped")
        for s in api_scenarios:
            s['status'] = 'skipped'

    # Manual-only: start standard single server if Playwright did not
    if (
        not ws_mode
        and manual_scenarios
        and project.server_start_command
        and project.server_port
        and not playwright_scenarios
        and not servers_kept_alive
    ):
        run_port = _get_run_port(run_id, project.server_port)
        await _kill_port(run_port)
        srv_cmd = _server_cmd_with_port(project.server_start_command, run_port)
        if "manage.py runserver" in srv_cmd and "--noreload" not in srv_cmd:
            srv_cmd += " --noreload"
        publish_log(run_id, f"[Orchestrator] Starting server for manual testing on port {run_port}: {srv_cmd}")
        manual_srv_log = open(f"/tmp/autodev-manualsrv-{run_id[:8]}.log", "w")
        manual_proc = await asyncio.create_subprocess_shell(
            srv_cmd, cwd=test_cwd_base,
            stdout=manual_srv_log, stderr=manual_srv_log,
        )
        ready = await _wait_for_port(run_port, timeout=40)
        if ready:
            publish_log(run_id, f"[Orchestrator] Manual test server ready → http://localhost:{run_port}")
        else:
            publish_log(run_id, f"[Orchestrator] Server may not be ready on port {run_port} — check logs")
        try:
            with open(_legacy_pid_file(run_id), "w") as pf:
                pf.write(str(manual_proc.pid))
        except Exception:
            pass
        manual_srv_log.close()

    # Manual-only workspace: services already started above when needs_server

    # Combine: playwright first, then api, then manual
    scenarios = playwright_scenarios + api_scenarios + manual_scenarios

    publish_log(run_id, "[Orchestrator] Waiting for user to complete manual testing…")

    # Use a fresh DB session after potentially long browser test gap
    from app.models.test_result import TestResult
    async with AsyncSessionLocal() as fresh_db:
        test = TestResult(
            pipeline_run_id=run.id,
            total=len(scenarios),
            passed=0,
            failed=0,
            skipped=0,
            scenarios=json.dumps(scenarios),
            raw_output=f"{len(playwright_scenarios)} playwright + {len(manual_scenarios)} manual scenario(s)",
            browser_test_output=browser_output,
            browser_test_status=browser_status,
        )
        fresh_db.add(test)
        await fresh_db.commit()

    if not run.human_intervention:
        # Auto-mode: skip human gate if all playwright tests passed (or there were none)
        playwright_all_passed = (
            not playwright_scenarios or
            browser_status in ("passed", "skipped")
        )
        if playwright_all_passed:
            nxt = next_stage_after_tests(project)
            if nxt == "local_ready":
                publish_log(run_id, "[Orchestrator] Auto-mode: tests passed — stopping locally (auto-create PR off)")
                async with AsyncSessionLocal() as mr_db:
                    mr_run = await _get_run(mr_db, run_id)
                    proj = await _get_project(mr_db, str(project.id))
                    if mr_run and proj:
                        await finish_without_pr(mr_db, mr_run, proj)
                run.status = "local_ready"
                run.current_stage = "local_ready"
            else:
                publish_log(run_id, "[Orchestrator] Auto-mode: all tests passed — auto-approving, proceeding to create MR")
                async with AsyncSessionLocal() as mr_db:
                    mr_run = await _get_run(mr_db, run_id)
                    if mr_run:
                        await _transition(mr_db, mr_run, "creating_mr")
                        await mr_db.commit()
                publish_stage(run_id, "creating_mr")
                run.status = "creating_mr"
                run.current_stage = "creating_mr"
        else:
            publish_log(run_id, "[Orchestrator] Auto-mode: playwright tests FAILED — pausing for human review")
            publish_stage(run_id, "testing")
    else:
        # Standard mode: always pause for human review
        publish_log(run_id, "[Orchestrator] Waiting for user to complete manual testing…")
        publish_stage(run_id, "testing")


async def _do_create_mr(db: AsyncSession, run: PipelineRun, project: Project):
    run_id = str(run.id)

    if not getattr(project, "create_feature_branch", True):
        await finish_without_pr(db, run, project, "create_feature_branch is off — staying on current branch (no PR)")
        return
    if not getattr(project, "auto_create_pr", False):
        await finish_without_pr(db, run, project, "auto_create_pr is off on this project")
        return

    # Kill any test server(s) that were kept alive during manual testing
    await _stop_test_servers(run_id, project)

    # Fetch the user's git config, preferring the provider set on the project
    preferred_provider = project.git_provider  # "github", "gitlab", or None
    git_config = None

    if preferred_provider:
        gc_result = await db.execute(
            select(GitConfig).where(
                GitConfig.user_id == project.user_id,
                GitConfig.provider == preferred_provider,
            )
        )
        git_config = gc_result.scalar_one_or_none()

    # Fall back: pick any connected provider if project has no explicit provider set
    if git_config is None and not preferred_provider:
        gc_result = await db.execute(
            select(GitConfig)
            .where(GitConfig.user_id == project.user_id, GitConfig.access_token.isnot(None))
            .limit(1)
        )
        git_config = gc_result.scalar_one_or_none()

    # Determine whether any git provider is configured
    has_github = project.git_provider == "github" or (
        git_config and git_config.provider == "github" and git_config.access_token
    )
    has_gitlab = project.git_provider == "gitlab" or project.gitlab_repo_url or project.gitlab_project_id

    if not has_github and not has_gitlab and not run.workspace_repos:
        publish_log(run_id, "[Orchestrator] No git provider configured — skipping PR creation")
        await _transition(db, run, "completed")
        await db.commit()
        publish_stage(run_id, "completed")
        await _update_zoho(
            db, run, project, "completed",
            comment="✅ AutoDev implementation complete. No git provider is configured, so no PR was created.",
        )
        return

    await _update_zoho(db, run, project, "creating_mr")

    # Get plan content
    plan_result = await db.execute(
        select(Plan)
        .where(Plan.pipeline_run_id == run.id)
        .order_by(Plan.version.desc())
        .limit(1)
    )
    plan = plan_result.scalar_one_or_none()

    # Use the worktree branch if this run has an isolated worktree; otherwise fall
    # back to the classic per-task feature branch.
    if run.worktree_branch:
        branch_name = run.worktree_branch
        publish_log(run_id, f"[Orchestrator] Using worktree branch for PR: {branch_name}")
    else:
        branch_name = PRC.make_branch_name(
            run.zoho_task_id or str(run.id),
            run.zoho_task_title or "autodev-task",
            task_number=run.zoho_task_number or "",
        )
    run.feature_branch = branch_name
    await db.commit()

    # Resolve provider and token
    effective_provider = project.git_provider or (git_config.provider if git_config else None)
    effective_token = (
        git_config.access_token
        if git_config and git_config.access_token
        else (project.gitlab_token or "")
    )
    # Use worktree as project_dir for git push so we push only this pipeline's branch
    project_dir = run.worktree_path or project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"

    # Fetch final test scenarios (if user ran manual testing)
    test_scenarios = None
    _tr_result = await db.execute(
        select(TestResult)
        .where(TestResult.pipeline_run_id == run.id)
        .order_by(TestResult.created_at.desc())
        .limit(1)
    )
    _tr = _tr_result.scalar_one_or_none()
    if _tr and _tr.scenarios:
        try:
            test_scenarios = json.loads(_tr.scenarios)
        except Exception:
            pass

    plan_content = plan.content if plan else ""
    common_kwargs = dict(
        feature_branch=branch_name,
        task_title=run.zoho_task_title or "",
        task_description=run.zoho_task_description or "",
        plan_content=plan_content,
        pr_checklist=project.pr_checklist or [],
        gitlab_repo_url=project.gitlab_repo_url or "",
        gitlab_project_id=project.gitlab_project_id or "",
        gitlab_token=project.gitlab_token or "",
        git_provider=effective_provider,
        git_token=effective_token,
        task_number=run.zoho_task_number or "",
        test_scenarios=test_scenarios,
        db=db,
    )

    def _parse_mr_output(output: str, default_base: str):
        url, mid, actual_base = "", "", default_base
        for line in output.splitlines():
            if "MR created:" in line:
                url = line.split("MR created:")[-1].strip()
            if "MR ID:" in line:
                mid = line.split("MR ID:")[-1].strip()
            if "Base branch:" in line:
                actual_base = line.split("Base branch:")[-1].strip()
        return url, mid, actual_base

    created_mrs: list[MergeRequest] = []

    if run.workspace_repos:
        publish_log(run_id, "[Orchestrator] Workspace project — creating one PR per changed repository")
        created_mrs = await _create_workspace_mrs(
            db, run, project, common_kwargs, effective_provider, effective_token, _parse_mr_output
        )
        if created_mrs is None:
            return

    elif _is_dual_repo(project):
        publish_log(run_id, "[Orchestrator] Dual-repo project — creating separate PRs for backend and frontend")

        # ── Backend PR ──
        be_repo = project.backend_repo_full_name or project.repo_full_name or ""
        be_base = project.backend_base_branch or project.base_branch or "develop"
        be_dir  = project.backend_dir or "/tmp"
        publish_log(run_id, f"[Orchestrator] Backend PR: {be_repo} ({be_base}) from {be_dir}")
        be_agent = PRCreatorAgent(run_id)
        be_result = await be_agent.run(
            base_branch=be_base, repo_full_name=be_repo, project_dir=be_dir, **common_kwargs
        )
        if not be_result.success:
            await _fail(db, run, be_result.error or "Backend MR creation failed")
            return
        be_url, be_id, be_actual_base = _parse_mr_output(be_result.output, be_base)
        created_mrs.append(MergeRequest(
            pipeline_run_id=run.id, gitlab_mr_id=be_id, mr_url=be_url,
            title=f"[AutoDev][Backend] {run.zoho_task_title}",
            source_branch=branch_name, target_branch=be_actual_base,
            status="open", repo_type="backend",
        ))

        # ── Frontend PR ──
        fe_repo = project.frontend_repo_full_name or project.repo_full_name or ""
        fe_base = project.frontend_base_branch or project.base_branch or "develop"
        fe_dir  = project.frontend_dir or "/tmp"
        publish_log(run_id, f"[Orchestrator] Frontend PR: {fe_repo} ({fe_base}) from {fe_dir}")
        fe_agent = PRCreatorAgent(run_id)
        fe_result = await fe_agent.run(
            base_branch=fe_base, repo_full_name=fe_repo, project_dir=fe_dir, **common_kwargs
        )
        if not fe_result.success:
            await _fail(db, run, fe_result.error or "Frontend MR creation failed")
            return
        fe_url, fe_id, fe_actual_base = _parse_mr_output(fe_result.output, fe_base)
        created_mrs.append(MergeRequest(
            pipeline_run_id=run.id, gitlab_mr_id=fe_id, mr_url=fe_url,
            title=f"[AutoDev][Frontend] {run.zoho_task_title}",
            source_branch=branch_name, target_branch=fe_actual_base,
            status="open", repo_type="frontend",
        ))

    else:
        # ── Single-repo / monolithic PR (existing behaviour) ──
        effective_repo = project.repo_full_name or ""
        agent = PRCreatorAgent(run_id)
        result = await agent.run(
            base_branch=project.base_branch,
            repo_full_name=effective_repo,
            project_dir=project_dir,
            **common_kwargs,
        )
        if not result.success:
            await _fail(db, run, result.error or "MR creation failed")
            return
        mr_url, mr_id, actual_base_branch = _parse_mr_output(result.output, project.base_branch)
        created_mrs.append(MergeRequest(
            pipeline_run_id=run.id, gitlab_mr_id=mr_id, mr_url=mr_url,
            title=f"[AutoDev] {run.zoho_task_title}",
            source_branch=branch_name, target_branch=actual_base_branch,
            status="open", repo_type="monolithic",
        ))

    for mr_obj in created_mrs:
        db.add(mr_obj)

    # Transition to pr_open — stays here until all PRs are confirmed merged.
    await db.refresh(run)
    await _transition(db, run, "pr_open")
    await db.commit()
    publish_stage(run_id, "pr_open")

    # Variables for Zoho comment (use first MR for backward compat)
    first_mr = created_mrs[0] if created_mrs else None
    mr_url_for_zoho = first_mr.mr_url if first_mr else ""
    if run.workspace_repos:
        mr_url_for_zoho = "\n  ".join(f"{m.repo_name}: {m.mr_url}" for m in created_mrs)
    actual_base_branch = first_mr.target_branch if first_mr else (project.base_branch or "")

    # Clean up worktree — branch has been pushed, local copy no longer needed.
    if run.worktree_path:
        publish_log(run_id, f"[Orchestrator] Cleaning up worktree at {run.worktree_path}")
        if run.workspace_repos:
            await wsvc.cleanup_workspace(run.workspace_repos, run.worktree_path)
        else:
            wt_project_dir = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
            await _cleanup_worktree(wt_project_dir, run.worktree_path, run_id)
        run.worktree_path = None
        await db.commit()

    # Post PR link(s) to Zoho as a comment
    if run.zoho_task_id:
        config_result = await db.execute(
            select(ZohoConfig).where(ZohoConfig.user_id == project.user_id)
        )
        config = config_result.scalar_one_or_none()
        if config:
            from app.services.zoho_service import post_zoho_comment
            _pr_portal = project.zoho_portal_name if (project.zoho_portal_name and project.zoho_project_id) else None
            _pr_project = project.zoho_project_id if (project.zoho_portal_name and project.zoho_project_id) else None
            await post_zoho_comment(
                config=config,
                task_id=run.zoho_task_id,
                comment=_fmt_pr_comment(
                    branch_name=branch_name,
                    base_branch=actual_base_branch,
                    mr_url=mr_url_for_zoho,
                    task_title=run.zoho_task_title or "",
                ),
                db=db,
                portal_name=_pr_portal,
                project_id=_pr_project,
            )


def _token_exhausted_msg(stage: str, combined_output: str) -> str:
    """Build a TOKEN_EXHAUSTED error message, optionally embedding retry hint."""
    hint = extract_retry_hint(combined_output)
    retry_hint = f" Try again in {hint}." if hint else ""
    return f"[TOKEN_EXHAUSTED:{stage}] Claude hit the token/rate limit during {stage}.{retry_hint} Resume this pipeline when tokens are available."


async def _fail(db: AsyncSession, run: PipelineRun, error: str, cleanup: bool = True):
    # Rollback any failed transaction before writing — prevents "session in error state" bug
    try:
        await db.rollback()
    except Exception:
        pass
    run.status = "failed"
    if is_cancelled(str(run.id)):
        error = CANCELLED_MESSAGE  # agents were killed by a cancel — don't report that as a crash
    error = redact(error)
    # Keep current_stage as the actual last stage so UI can highlight where it failed
    run.error_message = error
    await db.commit()
    publish_stage(str(run.id), "failed")
    publish_log(str(run.id), f"[Orchestrator] Pipeline FAILED: {error}")
    try:
        project = await _get_project(db, str(run.project_id))
        if project:
            publish_pipeline_event(str(project.user_id), str(run.id), "failed", "failed")
        # Clean up worktree on failure so we don't leave orphaned directories
        # (workspace PR failures keep their worktrees so a retry can open the missing PRs)
        if run.worktree_path and project and cleanup:
            base_dir = project.monolithic_dir or project.backend_dir or project.frontend_dir or "/tmp"
            try:
                if run.workspace_repos:
                    await wsvc.cleanup_workspace(run.workspace_repos, run.worktree_path)
                else:
                    await _cleanup_worktree(base_dir, run.worktree_path, str(run.id))
            except Exception:
                pass
            run.worktree_path = None
            await db.commit()
    except Exception:
        pass


async def _transition(db: AsyncSession, run: PipelineRun, new_status: str):
    _raise_if_cancelled(run.id)  # a cancel must never be overwritten by a late stage transition
    run.status = new_status
    run.current_stage = new_status
    await db.commit()
    publish_log(str(run.id), f"[Orchestrator] → {new_status}")
    project = await _get_project(db, str(run.project_id))
    if project:
        publish_pipeline_event(str(project.user_id), str(run.id), new_status, new_status)


async def _update_zoho(db: AsyncSession, run: PipelineRun, project: Project, stage: str, comment: str = None):
    if not run.zoho_task_id:
        return
    config_result = await db.execute(
        select(ZohoConfig).where(ZohoConfig.user_id == project.user_id)
    )
    config = config_result.scalar_one_or_none()
    if not config:
        return

    # Only use per-project portal/project overrides when BOTH are explicitly set.
    # If only one is set the pair is incomplete and the URL would be wrong — fall
    # back to the account-level zoho_config values instead.
    if project.zoho_portal_name and project.zoho_project_id:
        portal_override = project.zoho_portal_name
        project_override = project.zoho_project_id
    else:
        portal_override = None
        project_override = None

    updater = ZohoUpdaterAgent(str(run.id))
    res = await updater.run(
        pipeline_stage=stage,
        zoho_task_id=run.zoho_task_id,
        zoho_config=config,
        db=db,
        comment=comment,
        portal_name=portal_override,
        project_id=project_override,
    )
    if res.success and (res.output or "").startswith("Updated to "):
        from app.services.zoho_sync import record_zoho_status
        try:
            await record_zoho_status(str(run.id), res.output[len("Updated to "):].strip())
        except Exception as exc:  # noqa: BLE001 — mirroring must never break the pipeline
            publish_log(str(run.id), f"[Orchestrator] Could not record Zoho status locally: {exc}")


def _fmt_plan_comment(plan_content: str) -> str:
    body = plan_content[:3000] + ("…\n[truncated]" if len(plan_content) > 3000 else "")
    return (
        "📋 AutoDev plan approved — implementation will follow this plan.\n\n"
        + body
    )


def _fmt_dev_start_comment(run: PipelineRun, project: Project) -> str:
    lines = ["🚀 AutoDev has started implementation based on the approved plan.\n"]
    if project.backend_dir and project.backend_tech:
        lines.append(f"• Backend ({project.backend_tech}): {project.backend_dir}")
    if project.frontend_dir and project.frontend_tech:
        lines.append(f"• Frontend ({project.frontend_tech}): {project.frontend_dir}")
    lines.append("\nCode changes are being written now.")
    return "\n".join(lines)


def _fmt_testing_comment() -> str:
    return (
        "✅ Implementation complete. Manual test scenarios have been prepared.\n\n"
        "Please review the test scenarios in the AutoDev dashboard and verify each one manually."
    )


# A scenario marker such as "**Playwright Scenario: x**", "Scenario: x" or "**API Scenario: x**".
# These lines live INSIDE a section and must never be treated as a section heading.
_SCENARIO_MARKER_RE = re.compile(r'^\W*(?:(?:Playwright|API|Manual)\s+)?Scenario\s*:', re.IGNORECASE)

# Words that identify a real top-level plan section heading.
_SECTION_KEYWORDS_RE = re.compile(
    r'\b(Backend|Frontend|Playwright\s+Test|Manual\s+Test|API\s+Test|Test\s+Scenarios?|'
    r'Implementation|Database|Summary|Risks?|Notes?|Dependencies|Overview|Rollout|Migration)\b',
    re.IGNORECASE,
)


def _is_section_heading(line: str) -> bool:
    """
    True if `line` starts a new top-level plan section.

    Counts: any markdown '#' heading; a numbered / bold heading ('3. Foo', '**3. Foo**',
    '3. **Foo**', '**Foo**') that names a known section. Scenario markers, 'Steps:' /
    'Expected:' lines and ordinary numbered list items are NOT headings.
    """
    stripped = line.strip()
    if not stripped or _SCENARIO_MARKER_RE.match(stripped):
        return False
    if re.match(r'^#{1,6}\s+\S', stripped):
        return True
    # numbered or bold-only heading lines must be short and mention a known section word
    core = re.sub(r'^(?:[-*]\s*)?(?:\*\*)?\s*(?:\d+[.)]\s*)?(?:\*\*)?\s*', '', stripped)
    is_numbered = bool(re.match(r'^(?:\*\*)?\s*\d+[.)]\s', stripped))
    is_bold_only = bool(re.match(r'^\*\*[^*]+\*\*:?$', stripped))
    # Section titles are short ("Implementation Order", "Backend Changes (FastAPI)"); a long
    # numbered line is a step/sentence that merely mentions a keyword.
    if (is_numbered or is_bold_only) and len(core.split()) <= 8 and _SECTION_KEYWORDS_RE.search(core):
        return True
    return False


def _find_plan_section(plan_content: str, header_pattern: str) -> str:
    """
    Line-by-line section extractor.

    Finds the first heading-like line matching header_pattern (case-insensitive) and returns the
    body up to the next real section heading (see `_is_section_heading`). Scenario markers
    inside the section ("**Playwright Scenario: ...**") never terminate it, whether or not a
    blank line follows the section header.
    Handles any prefix: '3. **Playwright...', '## Playwright...', '**Playwright...', etc.
    """
    header_re = re.compile(header_pattern, re.IGNORECASE)

    lines = plan_content.splitlines()
    start = None
    for i, line in enumerate(lines):
        # Only consider short, heading-like lines — not sentences that merely mention the name.
        if len(line) <= 160 and header_re.search(line) and not _SCENARIO_MARKER_RE.match(line.strip()):
            start = i + 1
            break
    if start is None:
        return ""

    body_lines = []
    for line in lines[start:]:
        if _is_section_heading(line):
            break
        body_lines.append(line)

    return "\n".join(body_lines).strip()


def _parse_scenario_chunks(section: str, prefix_pattern: str, type_tag: str) -> list[dict]:
    """Split a plan section on scenario headings and return structured dicts."""
    results = []
    chunks = re.split(r'(?i)(?:\*\*\s*)?' + prefix_pattern + r'\s*', section)
    for chunk in chunks[1:]:
        chunk = chunk.strip()
        if not chunk:
            continue
        name_m = re.match(r'(.+?)(?=\*\*|\s+Steps?:|\s+Expected|\n|$)', chunk)
        name = name_m.group(1).strip() if name_m else chunk.split('\n')[0].strip()
        if not name:
            continue
        steps_m = re.search(r'\*{0,2}[Ss]teps?\*{0,2}:?\s*(.+?)(?=\s*\*{0,2}[Ee]xpected[^:]*:|\Z)', chunk, re.DOTALL)
        expected_m = re.search(r'\*{0,2}[Ee]xpected[^:\n]*:\*{0,2}\s*(.+)', chunk, re.DOTALL)
        results.append({
            'id': str(_uuid.uuid4())[:8],
            'name': name,
            'steps': steps_m.group(1).strip() if steps_m else '',
            'expected': expected_m.group(1).strip() if expected_m else '',
            'status': 'pending',
            'type': type_tag,
        })
    return results


def _parse_api_scenarios_from_plan(plan_content: str) -> list[dict]:
    """
    Parse API Test Scenarios from the plan.
    Looks for the '**API Scenario: ...**' heading blocks and extracts
    Method, Path, Body, Expected Status, DB Database, DB Collection, DB Query, DB Expected Fields.
    """
    if not plan_content:
        return []

    section = _find_plan_section(plan_content, r'API\s+Test\s+Scenarios?')
    if not section:
        return []

    scenarios = []
    # Split on each "**API Scenario:" heading
    chunks = re.split(r'(?:\*\*\s*)?\bAPI\s+Scenario:\s*', section)
    for chunk in chunks[1:]:
        chunk = chunk.strip()
        if not chunk:
            continue
        # First line up to ** or newline is the name
        name_m = re.match(r'^(.+?)(?:\*\*|\n|$)', chunk)
        name = name_m.group(1).strip() if name_m else chunk.split('\n')[0].strip()
        if not name:
            continue

        def _field(label: str) -> str:
            # tolerate bullets and bold labels: "- Method: POST", "**Method:** POST"
            m = re.search(rf'^\s*[-*]*\s*\**{label}\**\s*:\**\s*(.+)$', chunk, re.IGNORECASE | re.MULTILINE)
            return m.group(1).strip().strip('`') if m else ''

        method = _field('Method').upper() or 'GET'
        path = _field('Path') or '/'
        body = _field('Body')
        expected_status_raw = _field('Expected Status')
        db_database = _field('DB Database')
        db_collection = _field('DB Collection')
        db_query = _field('DB Query')
        db_expected_fields = _field('DB Expected Fields')

        try:
            expected_status = int(expected_status_raw)
        except ValueError:
            expected_status = 200

        scenarios.append({
            'id': str(_uuid.uuid4())[:8],
            'type': 'api',
            'name': name,
            'method': method,
            'url': path,
            'body': body if body.lower() not in ('none', '') else '',
            'expected_status': expected_status,
            'db_database': db_database,
            'db_collection': db_collection,
            'db_query': db_query,
            'db_expected_fields': db_expected_fields,
            'status': 'pending',
            'steps': f'{method} {path}',
            'expected': f'HTTP {expected_status}' + (f', document in {db_collection}' if db_collection else ''),
        })

    return scenarios


async def _create_worktree(
    project_dir: str,
    run_id: str,
    base_branch: str | None = None,
    branch_name: str | None = None,
) -> str | None:
    """
    Create an isolated git worktree for this pipeline run.

    Layout:  <project_dir>/.autodev_worktrees/pipeline-<run_id>/
    Branch:  task-number based when provided (e.g. autodev/TA1-T24-slug), else autodev/<run_id_short>
    Start point: the project's base branch (local branch, else origin/<base>), falling back to
    HEAD only if neither exists — so the resulting PR contains just this run's changes rather than
    whatever feature branch happens to be checked out in the main working copy.

    Returns the worktree path on success, or None if the project is not a
    git repo or worktree creation fails (caller falls back to project_dir).
    """
    short_id = run_id.replace("-", "")[:12]
    branch = branch_name or f"autodev/{short_id}"
    worktree_path = os.path.join(project_dir, ".autodev_worktrees", f"pipeline-{short_id}")

    async def _git(*args):
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode, out.decode().strip(), err.decode().strip()

    # Verify this is a git repo
    rc, _, _ = await _git("rev-parse", "--git-dir")
    if rc != 0:
        return None

    # Remove stale worktree directory if it exists (re-run of same pipeline)
    if os.path.exists(worktree_path):
        await _git("worktree", "remove", "--force", worktree_path)
        import shutil
        try:
            shutil.rmtree(worktree_path, ignore_errors=True)
        except Exception:
            pass

    # Prune stale worktree refs
    await _git("worktree", "prune")

    # Delete existing branch of same name
    rc, _, _ = await _git("rev-parse", "--verify", branch)
    if rc == 0:
        await _git("branch", "-D", branch)

    # Keep the main repo's `git status` clean: ignore the worktrees directory locally
    # (info/exclude is per-clone and is never committed).
    rc, common_dir, _ = await _git("rev-parse", "--git-common-dir")
    if rc == 0 and common_dir:
        try:
            exclude_path = os.path.join(
                common_dir if os.path.isabs(common_dir) else os.path.join(project_dir, common_dir),
                "info", "exclude",
            )
            os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
            existing = open(exclude_path).read() if os.path.exists(exclude_path) else ""
            if ".autodev_worktrees/" not in existing:
                with open(exclude_path, "a") as ef:
                    ef.write(("" if existing.endswith("\n") or not existing else "\n") + ".autodev_worktrees/\n")
        except Exception:
            pass

    # Choose the start point
    start_point = "HEAD"
    if base_branch:
        for candidate in (base_branch, f"origin/{base_branch}"):
            rc, _, _ = await _git("rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}")
            if rc == 0:
                start_point = candidate
                break
        publish_log(run_id, f"[Orchestrator] Worktree start point: {start_point}"
                            + ("" if start_point != "HEAD" else f" (base branch '{base_branch}' not found locally)"))

    rc, out, err = await _git("worktree", "add", "-b", branch, worktree_path, start_point)
    if rc != 0:
        publish_log(run_id, f"[Orchestrator] git worktree add failed: {err}")
        return None

    return worktree_path


async def _cleanup_worktree(project_dir: str, worktree_path: str, run_id: str):
    """Remove the git worktree and its branch after the pipeline finishes."""
    if not worktree_path or not os.path.isabs(worktree_path):
        return
    short_id = run_id.replace("-", "")[:12]
    branch = f"autodev/{short_id}"

    async def _git(*args):
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode, out.decode().strip(), err.decode().strip()

    try:
        await _git("worktree", "remove", "--force", worktree_path)
    except Exception:
        pass

    import shutil
    try:
        shutil.rmtree(worktree_path, ignore_errors=True)
    except Exception:
        pass

    await _git("worktree", "prune")
    # Delete the branch (it's already been pushed / PR created — safe to remove locally)
    await _git("branch", "-D", branch)


_MONGO_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$")
_MONGO_FORBIDDEN_OPERATORS = ("$where", "$function", "$accumulator", "$expr")
_ALLOWED_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _normalise_mongo_filter(raw: str) -> str | None:
    """Turn the planner's `DB Query` (JSON or mongo-shell style `{ email: 'x' }`) into a strict JSON
    object string, or None if it isn't a plain filter document. The result is embedded in the
    mongosh script via JSON.parse(<string literal>) so it can never contain executable JavaScript."""
    text = (raw or "").strip().strip("`")
    if not text.startswith("{") or not text.endswith("}"):
        return None
    candidates = [text]
    # mongo-shell style: unquoted keys and single-quoted strings
    lenient = re.sub(r"([{,]\s*)([A-Za-z_$][\w$]*)\s*:", r'\1"\2":', text)
    lenient = re.sub(r"'([^'\\]*)'", r'"\1"', lenient)
    candidates.append(lenient)
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except Exception:
            continue
        if not isinstance(parsed, dict):
            continue
        dumped = json.dumps(parsed)
        if any(op in dumped for op in _MONGO_FORBIDDEN_OPERATORS):
            return None
        return dumped
    return None



def _uses_workspace_services(project: Project) -> bool:
    """Multi-service test starts are workspace-only (VS Code tasks / workspace_services)."""
    return bool(getattr(project, "workspace_file", None) and getattr(project, "workspace_services", None))


def _uses_external_server(project: Project) -> bool:
    """Server Port set but no Server Start Command (and no workspace services): the user runs the
    app themselves on exactly that port. AutoDev only connects to it — never starts, remaps or
    kills it."""
    return bool(
        project.server_port
        and not (project.server_start_command or "").strip()
        and not _uses_workspace_services(project)
    )


def _workspace_service_list(project: Project) -> list[dict]:
    raw = getattr(project, "workspace_services", None) or []
    return [s for s in raw if isinstance(s, dict) and (s.get("command") or "").strip()]


def _primary_test_port(project: Project) -> int | None:
    """Port Playwright/manual UI hit. Prefer project.server_port, else first service port."""
    if project.server_port:
        return int(project.server_port)
    for s in _workspace_service_list(project):
        if s.get("port"):
            try:
                return int(s["port"])
            except (TypeError, ValueError):
                continue
    return None


def _pids_file(run_id: str) -> str:
    return f"/tmp/autodev-testpids-{run_id[:8]}.json"


def _legacy_pid_file(run_id: str) -> str:
    return f"/tmp/autodev-testpid-{run_id[:8]}"


async def _stop_test_servers(run_id: str, project: Project):
    """Kill test server process(es) for a run — workspace multi-service or single server."""
    # Prefer recorded pids + ports
    pids_path = _pids_file(run_id)
    try:
        data = json.loads(open(pids_path).read())
        for entry in data if isinstance(data, list) else []:
            port = entry.get("port")
            if port:
                await _kill_port(int(port))
            pid = entry.get("pid")
            if pid:
                try:
                    os.kill(int(pid), 9)
                except Exception:
                    pass
        os.remove(pids_path)
    except Exception:
        pass

    legacy = _legacy_pid_file(run_id)
    try:
        os.kill(int(open(legacy).read().strip()), 9)
    except Exception:
        pass
    try:
        os.remove(legacy)
    except Exception:
        pass

    if _uses_workspace_services(project):
        for s in _workspace_service_list(project):
            if s.get("port"):
                try:
                    await _kill_port(int(s["port"]))
                except (TypeError, ValueError):
                    pass
    elif project.server_port and project.server_start_command:
        await _kill_port(_get_run_port(run_id, project.server_port))


async def _start_workspace_test_services(
    run_id: str,
    project: Project,
    run: PipelineRun,
    *,
    keep_alive: bool = False,
) -> tuple[int | None, list]:
    """Start every configured workspace service. Ports are used as configured (no remap)
    so microservices can still talk to each other on localhost.

    Returns (primary_port, list of {proc, port, name, log}).
    """
    services = wsvc.map_services_to_worktree(
        _workspace_service_list(project),
        run.workspace_repos,
        run.worktree_path,
    )
    if not services:
        publish_log(run_id, "[Orchestrator] workspace_services empty — nothing to start")
        return None, []

    await _stop_test_servers(run_id, project)

    started = []
    records = []
    for svc in services:
        cmd = (svc.get("command") or "").strip()
        cwd = svc.get("cwd") or resolve_test_cwd(run, project)
        name = svc.get("name") or svc.get("repo") or "service"
        port = None
        if svc.get("port") not in (None, "", 0, "0"):
            try:
                port = int(svc["port"])
            except (TypeError, ValueError):
                port = None
        srv_cmd = _server_cmd_with_port(cmd, port) if port else cmd
        if "manage.py runserver" in srv_cmd and "--noreload" not in srv_cmd:
            srv_cmd += " --noreload"
        if port:
            await _kill_port(port)
        publish_log(run_id, f"[Orchestrator] Starting service '{name}' port={port} cwd={cwd}: {srv_cmd}")
        log_path = f"/tmp/autodev-srv-{run_id[:8]}-{len(started)}.log"
        srv_log = open(log_path, "w")
        proc = await asyncio.create_subprocess_shell(
            srv_cmd, cwd=cwd, stdout=srv_log, stderr=srv_log,
        )
        started.append({"proc": proc, "port": port, "name": name, "log": srv_log, "log_path": log_path})
        records.append({"pid": proc.pid, "port": port, "name": name})

    # Wait for all ports that were declared
    primary = _primary_test_port(project)
    for entry in started:
        port = entry["port"]
        if not port:
            continue
        ready = await _wait_for_port(port, timeout=40)
        if ready:
            publish_log(run_id, f"[Orchestrator] Service '{entry['name']}' ready on port {port}")
        else:
            try:
                entry["log"].flush()
                tail = open(entry["log_path"]).read()[-600:]
            except Exception:
                tail = ""
            publish_log(run_id, f"[Orchestrator] Service '{entry['name']}' did not come up on {port}. Log:\n{tail}")

    if primary:
        await asyncio.sleep(2)

    if keep_alive:
        try:
            with open(_pids_file(run_id), "w") as f:
                json.dump(records, f)
            # legacy single-pid for older stop paths
            if records:
                with open(_legacy_pid_file(run_id), "w") as f:
                    f.write(str(records[0]["pid"]))
        except Exception:
            pass
        for entry in started:
            try:
                entry["log"].close()
            except Exception:
                pass
    return primary, started


async def _terminate_started_services(started: list, run_id: str):
    for entry in started:
        try:
            entry["log"].close()
        except Exception:
            pass
        try:
            entry["proc"].terminate()
        except ProcessLookupError:
            pass
        if entry.get("port"):
            await _kill_port(int(entry["port"]))
    publish_log(run_id, "[Orchestrator] Workspace test services stopped")


# Ports that belong to AutoDev itself or to common local infrastructure. A per-run test-server port
# is never allowed to land on one of these, and _kill_port() refuses to touch them.
PROTECTED_PORTS = frozenset({22, 80, 443, 3000, 3306, 5001, 5173, 5432, 6379, 8000, 8080, 27017})


def _get_run_port(run_id: str, base_port: int) -> int:
    """Returns a stable unique port for this run derived from its UUID.
    Two concurrent pipeline runs on the same project will get different ports
    (e.g. base=8001 → run A gets 8001+247, run B gets 8001+519).
    Range: base_port to base_port+899 (900 slots). Protected ports are skipped.
    """
    offset = int(run_id.replace('-', ''), 16) % 900
    port = base_port + offset
    while port in PROTECTED_PORTS and port < 65535:
        port += 1
    return port


async def _wait_for_port(port: int, timeout: int = 40) -> bool:
    """Poll until port accepts TCP connections or timeout. Returns True if ready."""
    import socket
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=1
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except Exception:
            await asyncio.sleep(1)
    return False


async def _kill_port(port: int):
    """Kill any process already listening on the given port (avoids EADDRINUSE).

    Never touches PROTECTED_PORTS (AutoDev's own API/UI, databases, ...) nor this process.
    """
    if port in PROTECTED_PORTS:
        print(f"[Orchestrator] refusing to kill processes on protected port {port}", flush=True)
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            "lsof", "-ti", f":{port}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        pids = [p for p in out.decode().split() if p.isdigit() and int(p) not in (os.getpid(), os.getppid())]
        for pid in pids:
            try:
                import signal
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass
        if pids:
            await asyncio.sleep(0.5)
    except Exception:
        pass


def _server_cmd_with_port(cmd: str, port: int) -> str:
    """
    Ensure the server start command uses the configured port.
    If the port number already appears in the command, return as-is.

      'python manage.py runserver'  →  'python manage.py runserver 8001'
      'uvicorn app.main:app'        →  'uvicorn app.main:app --port 8001'
      'flask run'                   →  'flask run --port 8001'
      'next dev'                    →  'next dev --port 8001'
      'vite'                        →  'vite --port 8001'
      'npm run dev'                 →  'PORT=8001 npm run dev'
      'yarn dev'                    →  'PORT=8001 yarn dev'
      'node server.js'              →  'node server.js 8001'  (positional fallback)
    """
    port_str = str(port)
    if port_str in cmd:
        return cmd  # port already specified

    lower = cmd.lower()
    if "manage.py runserver" in lower:
        return f"{cmd} {port_str}"
    if "uvicorn" in lower or "gunicorn" in lower:
        return f"{cmd} --port {port_str}"
    if "flask run" in lower:
        return f"{cmd} --port {port_str}"
    if "next dev" in lower or "next start" in lower:
        return f"{cmd} --port {port_str}"
    # Raw vite CLI (not through npm/yarn/pnpm)
    tokens = lower.split()
    if tokens and tokens[0] in ("vite",):
        return f"{cmd} --port {port_str}"
    # npm / yarn / pnpm / bun — PORT env var is respected by Vite, CRA, and most Node servers
    if tokens and tokens[0] in ("npm", "yarn", "pnpm", "bun"):
        return f"PORT={port_str} {cmd}"
    # Unknown server — positional port as fallback
    return f"{cmd} {port_str}"


async def _run_api_tests(run_id: str, project, api_scenarios: list[dict], run_port: int | None = None, worktree_cwd: str | None = None, skip_server_start: bool = False) -> list[dict]:
    """
    For each API scenario: run curl against the running server, then verify
    the expected document exists in MongoDB using mongosh.
    run_port: dynamic port for this pipeline run (isolates concurrent pipelines).
              Falls back to project.server_port if not provided.
    worktree_cwd: if set, start the server from the worktree directory instead of
                  project.backend_dir so tests run against isolated code.
    skip_server_start: when True (workspace multi-service already up), only hit the port.
    """
    port = run_port if run_port is not None else project.server_port
    cwd = worktree_cwd or project.backend_dir or project.frontend_dir or project.monolithic_dir or '/tmp'
    server_proc = None
    api_srv_log = None

    if not skip_server_start:
        # Kill any stale process on the port, then start fresh
        await _kill_port(port)
        srv_cmd = _server_cmd_with_port(project.server_start_command, port)
        if "manage.py runserver" in srv_cmd and "--noreload" not in srv_cmd:
            srv_cmd += " --noreload"
        publish_log(run_id, f"[APITest] Starting project server on port {port}: {srv_cmd}")
        api_srv_log = open(f"/tmp/autodev-apisrv-{run_id[:8]}.log", "w")
        server_proc = await asyncio.create_subprocess_shell(
            srv_cmd,
            cwd=cwd,
            stdout=api_srv_log,
            stderr=api_srv_log,
        )
        ready = await _wait_for_port(port, timeout=40)
        if not ready:
            api_srv_log.flush()
            try:
                last_lines = open(api_srv_log.name).read()[-800:]
            except Exception:
                last_lines = ""
            publish_log(run_id, f"[APITest] Server did not come up on port {port} after 40s. Log tail:\n{last_lines}")
    else:
        publish_log(run_id, f"[APITest] Using already-running workspace services on port {port}")

    try:
        for scenario in api_scenarios:
            method = str(scenario.get('method', 'GET')).strip().upper()
            path = str(scenario.get('url', '/')).strip()
            if method not in _ALLOWED_HTTP_METHODS or not path.startswith('/') or any(c.isspace() or c in '@\\' for c in path):
                publish_log(run_id, f'[APITest] Skipping scenario with invalid method/url: {method} {path!r}')
                scenario['status'] = 'failed'
                scenario['actual_status'] = 0
                scenario['actual_response'] = 'Invalid method or URL in scenario'
                continue
            body = scenario.get('body', '')
            expected_status = scenario.get('expected_status', 200)
            db_database = scenario.get('db_database', '')
            db_collection = scenario.get('db_collection', '')
            db_query = scenario.get('db_query', '')
            db_expected_fields = scenario.get('db_expected_fields', '')

            full_url = f'http://localhost:{port}{path}'
            publish_log(run_id, f'[APITest] {method} {full_url}')

            # Build curl command
            response_file = f'/tmp/api_test_{run_id[:8]}_{re.sub(r"[^A-Za-z0-9_-]", "_", str(scenario["id"]))}.json'
            curl_cmd = [
                'curl', '-s', '-o', response_file, '-w', '%{http_code}',
                '-X', method,
                '-H', 'Content-Type: application/json',
            ]
            if body and body.strip():
                curl_cmd += ['--data-raw', body]  # --data-raw: a body starting with '@' must not read a local file
            curl_cmd.append(full_url)

            proc = await asyncio.create_subprocess_exec(
                *curl_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            actual_status_str = stdout.decode().strip()
            try:
                actual_status = int(actual_status_str)
            except ValueError:
                actual_status = 0

            try:
                with open(response_file) as f:
                    actual_response = f.read(2000)
            except Exception:
                actual_response = ''

            scenario['actual_status'] = actual_status
            scenario['actual_response'] = actual_response

            status_ok = actual_status == expected_status
            db_ok = True
            db_actual = ''

            # MongoDB verification
            skip_db = not db_collection or not db_query or db_query.strip().lower() == 'skip'
            if not skip_db:
                mongo_uri = 'mongodb://localhost:27017'
                filter_json = _normalise_mongo_filter(db_query)
                if (
                    filter_json is None
                    or not _MONGO_NAME_RE.match(db_collection)
                    or (db_database and not _MONGO_NAME_RE.match(db_database))
                ):
                    # LLM-written values are never interpolated into JavaScript unless they are
                    # a plain filter document + simple identifiers.
                    publish_log(run_id, '[APITest] DB check skipped: db_database/db_collection/db_query failed validation')
                    skip_db = True
            if not skip_db:
                db_part = f"db.getSiblingDB({json.dumps(db_database)})" if db_database else "db"
                mongo_script = (
                    f"var doc = {db_part}.getCollection({json.dumps(db_collection)})"
                    f".findOne(JSON.parse({json.dumps(filter_json)})); "
                    f"print(JSON.stringify(doc));"
                )
                try:
                    mproc = await asyncio.create_subprocess_exec(
                        'mongosh', mongo_uri, '--quiet', '--eval', mongo_script,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    mout, _ = await asyncio.wait_for(mproc.communicate(), timeout=10)
                    db_actual = mout.decode().strip()
                    scenario['db_actual'] = db_actual

                    if db_expected_fields and db_expected_fields.strip().lower() not in ('skip', 'none', ''):
                        try:
                            expected_fields = json.loads(db_expected_fields)
                            # Strip ANSI escape codes mongosh sometimes emits
                            clean = re.sub(r'\x1b\[[0-9;]*m', '', db_actual)
                            actual_doc = json.loads(clean) if clean and clean not in ('null', 'undefined') else {}
                            db_ok = all(
                                str(actual_doc.get(k)) == str(v) for k, v in expected_fields.items()
                            )
                        except Exception as e:
                            publish_log(run_id, f'[APITest] DB field check error: {e}')
                            # Document exists check: pass if doc is not null
                            clean = re.sub(r'\x1b\[[0-9;]*m', '', db_actual)
                            db_ok = bool(clean and clean not in ('null', 'undefined', ''))
                    else:
                        clean = re.sub(r'\x1b\[[0-9;]*m', '', db_actual)
                        db_ok = bool(clean and clean not in ('null', 'undefined', ''))
                except asyncio.TimeoutError:
                    publish_log(run_id, '[APITest] MongoDB query timed out')
                    db_ok = False
                    scenario['db_actual'] = 'timeout'

            scenario['status'] = 'passed' if (status_ok and db_ok) else 'failed'
            icon = '✓' if scenario['status'] == 'passed' else '✗'
            publish_log(
                run_id,
                f'[APITest] {icon} {method} {path} → HTTP {actual_status} '
                f'(expected {expected_status})'
                + (f', DB: {"✓" if db_ok else "✗"}' if not skip_db else ', DB: skipped')
            )
    except Exception as e:
        publish_log(run_id, f'[APITest] Error running API tests: {e}\n{traceback.format_exc()}')
        for s in api_scenarios:
            if s.get('status') == 'pending':
                s['status'] = 'failed'
    finally:
        if not skip_server_start:
            try:
                if server_proc is not None:
                    server_proc.terminate()
            except ProcessLookupError:
                pass
            try:
                if api_srv_log is not None:
                    api_srv_log.close()
            except Exception:
                pass
            publish_log(run_id, '[APITest] Server stopped')

    return api_scenarios


def _extract_scenarios_from_plan(plan_content: str) -> list[dict]:
    """
    Parse test scenarios from the plan, splitting into 'playwright' and 'manual' types.
    New planner format produces two sections:
      - "Playwright Test Scenarios" → type: "playwright"
      - "Manual Test Scenarios"    → type: "manual"
    Fallback for old plans: all scenarios tagged as "manual".
    """
    if not plan_content:
        return []

    playwright_section = _find_plan_section(plan_content, r'Playwright\s+Test\s+Scenarios?')
    manual_section = _find_plan_section(plan_content, r'Manual\s+Test\s+Scenarios?')

    scenarios: list[dict] = []

    if playwright_section:
        scenarios.extend(_parse_scenario_chunks(playwright_section, r'Playwright\s+Scenario:', 'playwright'))

    if manual_section:
        # Use strict prefix so "Playwright Scenario:" is NOT matched here
        scenarios.extend(_parse_scenario_chunks(manual_section, r'(?<!Playwright\s)(?<!API\s)Scenario:', 'manual'))

    if scenarios:
        return scenarios

    # ── Fallback: old plan format — parse ALL scenario types from whole doc ──
    # Tag "Playwright Scenario:" items as playwright, plain "Scenario:" as manual.
    all_scenarios = _parse_scenario_chunks(plan_content, r'Playwright\s+Scenario:', 'playwright')
    all_scenarios += [
        s for s in _parse_scenario_chunks(plan_content, r'(?<![Pp]laywright\s)(?<![Aa][Pp][Ii]\s)Scenario:', 'manual')
        # deduplicate by name against already-found playwright ones
        if not any(p['name'] == s['name'] for p in all_scenarios)
    ]
    if all_scenarios:
        return all_scenarios

    # ── Last resort: numbered / bullet list items ──
    fallback_section = _find_plan_section(
        plan_content, r'(?:Manual\s+)?Test\s+(?:Scenarios?|Cases?|Steps?)'
    ) or plan_content
    for m in re.finditer(
        r'(?:^|\n)[ \t]*(?:\d+[\.\)]\s+|\-\s+|\*\s+)([^\n]{8,})',
        fallback_section,
    ):
        name = m.group(1).strip()
        if name.startswith('→') or len(name) < 8:
            continue
        scenarios.append({
            'id': str(_uuid.uuid4())[:8],
            'name': name,
            'steps': '',
            'expected': '',
            'status': 'pending',
            'type': 'manual',
        })

    return scenarios


def _attach_scenario_reasons(output: str, scenarios: list[dict]) -> None:
    """Store each scenario's "Result: ..." line from the browser report on scenario['result'] (the failure
    reason for failed ones), so the UI can show why without opening the full report."""
    for s in scenarios:
        m = re.search(
            r'###\s*Scenario:\s*' + re.escape(s['name']) + r'.*?[-*]\s*Result:\s*(.+?)(?=\n\s*(?:###|##|[-*]\s*Status:)|\Z)',
            output or "", re.IGNORECASE | re.DOTALL,
        )
        if m:
            s['result'] = m.group(1).strip()[:1500]
        elif s.get('status') == 'failed' and not s.get('result'):
            s['result'] = "Not reported by the browser test (no result for this scenario in its report)."


def _parse_per_scenario_results(output: str, scenarios: list[dict]) -> dict[str, str]:
    """
    Match per-scenario pass/fail from Claude's markdown report.
    Returns {scenario_id: "passed" | "failed"}.
    Looks for the scenario name followed by a "Status: PASSED/FAILED" line.
    """
    results = {}
    for s in scenarios:
        pattern = re.compile(
            re.escape(s['name']) + r'.*?[-*]\s*Status:\s*(PASSED|FAILED)',
            re.IGNORECASE | re.DOTALL,
        )
        m = pattern.search(output)
        if m:
            results[s['id']] = m.group(1).lower()
    return results


def _fmt_pr_comment(branch_name: str, base_branch: str, mr_url: str, task_title: str) -> str:
    lines = [
        "🎉 AutoDev has created a Pull Request and is ready for review.\n",
        f"• Title: {task_title}",
        f"• Branch: {branch_name} → {base_branch}",
    ]
    if mr_url:
        lines.append(f"• PR URL: {mr_url}")
    lines.append("\nPlease review, merge the PR, then confirm completion in AutoDev.")
    return "\n".join(lines)


async def _git_current_branch(project_dir: str) -> str:
    """Return current branch name, or empty string if detached / not a git repo."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "rev-parse", "--abbrev-ref", "HEAD",
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        name = stdout.decode().strip() if proc.returncode == 0 else ""
        return "" if not name or name == "HEAD" else name
    except Exception:
        return ""


async def _git_head_sha(project_dir: str) -> str:
    """Return current HEAD commit SHA, or empty string if not a git repo."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "rev-parse", "HEAD",
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        return stdout.decode().strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


async def _undo_agent_commits(project_dir: str, original_sha: str, run_id: str):
    """
    If the agents committed anything (HEAD changed), reset back to original_sha
    using --mixed so all changes remain as unstaged working-directory files.
    """
    current_sha = await _git_head_sha(project_dir)
    if not current_sha or current_sha == original_sha:
        return  # nothing to undo

    publish_log(run_id, f"[Orchestrator] Agent committed (HEAD moved {original_sha[:8]}→{current_sha[:8]}); resetting to keep changes unstaged …")
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "reset", "--mixed", original_sha,
            cwd=project_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode == 0:
            publish_log(run_id, "[Orchestrator] Agent commits undone — changes are now unstaged (will commit after test approval)")
        else:
            publish_log(run_id, f"[Orchestrator] WARNING: git reset failed: {stderr.decode().strip()}")
    except Exception as e:
        publish_log(run_id, f"[Orchestrator] WARNING: could not undo agent commits: {e}")


async def _get_run(db: AsyncSession, run_id: str) -> PipelineRun | None:
    result = await db.execute(
        select(PipelineRun).where(PipelineRun.id == UUID(run_id))
    )
    return result.scalar_one_or_none()


async def _get_project(db: AsyncSession, project_id: str) -> Project | None:
    result = await db.execute(
        select(Project).where(Project.id == UUID(project_id))
    )
    return result.scalar_one_or_none()
