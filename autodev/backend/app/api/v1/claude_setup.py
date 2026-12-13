"""
Claude Optimization Setup endpoints.

Allows scanning, generating, editing, and pushing CLAUDE.md + .claude/commands/*.md
files for a project's repo directories.
"""
import asyncio
import glob
import hashlib
import os
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from uuid import UUID

from app.database import get_db
from app.dependencies import get_current_user
from app.models.git_config import GitConfig
from app.models.project import Project
from app.models.user import User
from app.services.claude_service import run_claude
from app.services.redaction import redact

router = APIRouter()

# In-memory generation status — survives page refresh, lost on server restart.
# key: _gen_key(project_id, repo_dir)
# value: {"status": "idle"|"generating"|"done"|"error", "error": str|None}
_generation_status: dict[str, dict] = {}


def _gen_key(project_id: str, repo_dir: str) -> str:
    h = hashlib.md5(repo_dir.encode()).hexdigest()[:8]
    return f"{project_id}:{h}"


# ---------- Schemas ----------

class ClaudeFile(BaseModel):
    path: str          # relative to repo_dir
    content: str
    type: str          # "memory" | "command" | "settings"
    description: str


class GenerateRequest(BaseModel):
    repo_dir: str
    tech: str          # e.g. "fastapi" or "react + fastapi"


class UpdateFileRequest(BaseModel):
    repo_dir: str
    path: str          # relative to repo_dir
    content: str


class DeleteFileRequest(BaseModel):
    repo_dir: str
    path: str


class RefineRequest(BaseModel):
    repo_dir: str
    path: str
    current_content: str
    instructions: str
    tech: str


class PushRequest(BaseModel):
    repo_dir: str
    paths: list[str]   # relative paths to git-add


# ---------- Helpers ----------

def _safe_path(repo_dir: str, rel_path: str) -> str:
    """Resolve path and verify it stays inside repo_dir. Raises 400 on traversal."""
    real_base = os.path.realpath(repo_dir)
    joined = os.path.realpath(os.path.join(real_base, rel_path))
    if not joined.startswith(real_base + os.sep) and joined != real_base:
        raise HTTPException(status_code=400, detail="Path traversal detected")
    return joined


def _file_type(rel_path: str) -> str:
    if rel_path == "CLAUDE.md":
        return "memory"
    if rel_path.startswith(".claude/commands/"):
        return "command"
    if rel_path == ".claude/settings.json":
        return "settings"
    return "file"


def _file_description(rel_path: str) -> str:
    if rel_path == "CLAUDE.md":
        return "Project memory — Claude reads this on every task"
    if rel_path.startswith(".claude/commands/"):
        name = os.path.basename(rel_path).replace(".md", "")
        return f"/{name} slash command"
    if rel_path == ".claude/settings.json":
        return "Claude CLI settings for this project"
    return rel_path


def _scan_claude_files(repo_dir: str) -> list[ClaudeFile]:
    """Return all existing Claude config files in the repo dir."""
    results: list[ClaudeFile] = []
    candidates = ["CLAUDE.md", ".claude/settings.json"]

    # Scan .claude/commands/*.md
    commands_dir = os.path.join(repo_dir, ".claude", "commands")
    if os.path.isdir(commands_dir):
        for p in glob.glob(os.path.join(commands_dir, "*.md")):
            rel = os.path.relpath(p, repo_dir)
            candidates.append(rel)

    for rel in candidates:
        abs_path = os.path.join(repo_dir, rel)
        if os.path.isfile(abs_path):
            try:
                content = open(abs_path, encoding="utf-8").read()
            except Exception:
                content = ""
            results.append(ClaudeFile(
                path=rel,
                content=content,
                type=_file_type(rel),
                description=_file_description(rel),
            ))

    return results


def _project_dirs(project: Project) -> list[str]:
    dirs = [d for d in (project.monolithic_dir, project.backend_dir, project.frontend_dir) if d]
    if project.workspace_file:
        from app.services.workspace import parse_workspace_folders
        try:
            if os.path.isfile(project.workspace_file):
                dirs += parse_workspace_folders(project.workspace_file)[0]
            elif os.path.isdir(project.workspace_file):
                dirs.append(project.workspace_file)
        except ValueError:
            pass
    return dirs


def _validated_repo_dir(project: Project, repo_dir: str) -> str:
    """repo_dir comes from the client: only accept one of the project's own configured directories
    (compared by realpath), otherwise any authenticated user could point Claude/git at any path."""
    real = os.path.realpath(repo_dir)
    allowed = {os.path.realpath(d) for d in _project_dirs(project)}
    if real not in allowed:
        raise HTTPException(status_code=400, detail="repo_dir must be one of this project's configured directories")
    if not os.path.isdir(real):
        raise HTTPException(status_code=400, detail=f"Directory not found: {repo_dir}")
    return real


async def _get_project(project_id: UUID, user: User, db: AsyncSession) -> Project:
    result = await db.execute(
        select(Project).where(Project.id == project_id, Project.user_id == user.id)
    )
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


# ---------- Background generation ----------

_GENERATION_PROMPT = """\
You are an expert developer setting up Claude Code configuration for a {tech} project.

The project directory is: {repo_dir}

Your task:
1. Explore the repo: read README, package.json or requirements.txt (whichever exist), look at the top-level directory structure, and sample 2-3 key source files.
2. Write a comprehensive CLAUDE.md file to {repo_dir}/CLAUDE.md with these sections:
   - # Project Overview — 2-3 sentence description
   - ## Tech Stack — key libraries and versions
   - ## Project Structure — directory tree with comments
   - ## Dev Commands — how to install, run, test, build
   - ## Architecture Notes — key patterns, data flow, important decisions
   - ## Conventions — naming, file organisation, code style
   - ## Important Rules — things Claude MUST NOT do (e.g. never change DB schema without migration)
   - ## Key Files — 5-10 most important files with one-line descriptions
3. Create .claude/commands/ directory inside {repo_dir} and write 3-5 slash command files appropriate for {tech}:
   - test.md — runs the test suite
   - analyze.md — analyses a file or component for issues
   - Add 1-3 more commands relevant to the tech stack (e.g. add-endpoint.md for FastAPI, add-component.md for React)

Each command file format:
```
# Command Name
Brief description of what this command does.

$ARGUMENTS

## Instructions
Detailed steps Claude should follow when this command is invoked.
```

Write all files directly to disk. After writing, output a single line:
DONE: wrote CLAUDE.md and .claude/commands/
"""


async def _run_generation(key: str, repo_dir: str, tech: str) -> None:
    """Background coroutine: run Claude, update _generation_status on completion."""
    try:
        prompt = _GENERATION_PROMPT.format(tech=tech, repo_dir=repo_dir)
        output, exit_code, _sid = await run_claude(repo_dir, prompt, plan_mode=False, timeout=300)
        if exit_code == 124:
            _generation_status[key] = {"status": "error", "error": "Generation timed out after 5 minutes"}
        elif exit_code != 0:
            _generation_status[key] = {
                "status": "error",
                "error": f"Claude exited with code {exit_code}: {output[:300]}",
            }
        else:
            _generation_status[key] = {"status": "done", "error": None}
    except asyncio.TimeoutError:
        _generation_status[key] = {"status": "error", "error": "Generation timed out after 5 minutes"}
    except Exception as e:
        _generation_status[key] = {"status": "error", "error": str(e)}


# ---------- Endpoints ----------

@router.get("/projects/{project_id}/claude-setup/files")
async def list_files(
    project_id: UUID,
    repo_dir: str = Query(..., description="Absolute path to repo directory"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[ClaudeFile]:
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, repo_dir)

    return _scan_claude_files(repo_dir)


@router.get("/projects/{project_id}/claude-setup/status")
async def get_generation_status(
    project_id: UUID,
    repo_dir: str = Query(..., description="Absolute path to repo directory"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Poll for generation status and current files on disk."""
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, repo_dir)

    key = _gen_key(str(project_id), repo_dir)
    info = _generation_status.get(key, {"status": "idle", "error": None})

    files: list[dict] = []
    if os.path.isdir(repo_dir):
        files = [f.model_dump() for f in _scan_claude_files(repo_dir)]

    return {
        "status": info["status"],
        "error": info.get("error"),
        "files": files,
    }


@router.post("/projects/{project_id}/claude-setup/generate")
async def generate_files(
    project_id: UUID,
    body: GenerateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Start Claude generation as a background task. Returns immediately."""
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, body.repo_dir)

    key = _gen_key(str(project_id), repo_dir)

    # Don't restart if already generating
    if _generation_status.get(key, {}).get("status") == "generating":
        return {"status": "generating"}

    _generation_status[key] = {"status": "generating", "error": None}
    asyncio.create_task(_run_generation(key, repo_dir, body.tech))

    return {"status": "generating"}


@router.put("/projects/{project_id}/claude-setup/file")
async def update_file(
    project_id: UUID,
    body: UpdateFileRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ClaudeFile:
    """Write/overwrite a file on disk."""
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, body.repo_dir)

    abs_path = _safe_path(repo_dir, body.path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)

    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(body.content)

    return ClaudeFile(
        path=body.path,
        content=body.content,
        type=_file_type(body.path),
        description=_file_description(body.path),
    )


@router.delete("/projects/{project_id}/claude-setup/file")
async def delete_file(
    project_id: UUID,
    repo_dir: str = Query(...),
    path: str = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a file from disk."""
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, repo_dir)

    abs_path = _safe_path(repo_dir, path)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail="File not found")

    os.remove(abs_path)
    return {"deleted": path}


@router.post("/projects/{project_id}/claude-setup/refine")
async def refine_file(
    project_id: UUID,
    body: RefineRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ClaudeFile:
    """Ask Claude to rewrite a specific file based on user instructions."""
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, body.repo_dir)
    abs_path = _safe_path(repo_dir, body.path)  # validate before spending a Claude call

    prompt = f"""You are an expert developer. Rewrite the following Claude configuration file based on the user's instructions.

File: {body.path}
Tech stack: {body.tech}

=== CURRENT CONTENT ===
{body.current_content}
=== END ===

=== USER INSTRUCTIONS ===
{body.instructions}
=== END ===

Output ONLY the updated file content — no preamble, no explanation, no markdown fences wrapping the entire output.
The output should be the raw file content ready to write to disk."""

    # Pure text rewrite: empty scratch cwd and no tools at all (the instructions are user-supplied)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="autodev-refine-") as scratch:
        try:
            updated, exit_code, _sid = await run_claude(
                scratch, prompt, plan_mode=False, disable_tools=True, timeout=120,
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Claude failed to refine the file: {exc}")

    if exit_code == 124:
        raise HTTPException(status_code=504, detail="Refinement timed out — try shorter instructions")
    if exit_code != 0 or not updated.strip():
        raise HTTPException(status_code=500, detail="Claude failed to refine the file")

    # Write back to disk
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(updated.strip())

    return ClaudeFile(
        path=body.path,
        content=updated.strip(),
        type=_file_type(body.path),
        description=_file_description(body.path),
    )


@router.post("/projects/{project_id}/claude-setup/push")
async def push_files(
    project_id: UUID,
    body: PushRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """
    Create a feature branch with the selected files, push it, and open a PR.
    Falls back to a plain git push (no PR) when no git provider is configured.
    """
    project = await _get_project(project_id, current_user, db)
    repo_dir = _validated_repo_dir(project, body.repo_dir)

    if not body.paths:
        raise HTTPException(status_code=400, detail="No files selected")

    # Validate all paths are safe
    for p in body.paths:
        _safe_path(repo_dir, p)

    token: Optional[str] = None  # filled in below; _run() redacts it from any output

    async def _run(cmd: list[str]) -> tuple[int, str]:
        # Non-blocking (the event loop also serves the WebSockets); output is scrubbed of tokens
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=repo_dir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        return proc.returncode or 0, redact(out.decode(errors="replace"), token)

    # --- Git operations ---

    # Remember current branch so we can restore it afterwards
    code, orig_branch_out = await _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if code != 0:
        raise HTTPException(status_code=400, detail=f"Not a git repo: {orig_branch_out}")
    orig_branch = orig_branch_out.strip()

    # Choose base branch: project config → current branch
    base_branch = project.base_branch or orig_branch

    # New feature branch name
    timestamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    feature_branch = f"claude-setup/{timestamp}"

    # Create feature branch from base
    code, out = await _run(["git", "checkout", "-b", feature_branch, base_branch])
    if code != 0:
        # base_branch may not exist locally — fall back to current
        code, out = await _run(["git", "checkout", "-b", feature_branch])
        if code != 0:
            raise HTTPException(status_code=500, detail=f"git checkout failed: {out}")

    # git add selected files (untracked files survive branch switches)
    code, out = await _run(["git", "add", "--"] + list(body.paths))
    if code != 0:
        await _run(["git", "checkout", orig_branch])
        raise HTTPException(status_code=500, detail=f"git add failed: {out}")

    # git commit
    commit_msg = "chore: add Claude optimization files (CLAUDE.md + slash commands)"
    code, out = await _run(["git", "commit", "-m", commit_msg])
    if code != 0:
        await _run(["git", "checkout", orig_branch])
        if "nothing to commit" in out or "nothing added to commit" in out:
            return {"branch": feature_branch, "message": "Nothing new to commit — files already up to date", "pr_url": None}
        raise HTTPException(status_code=500, detail=f"git commit failed: {out}")

    # --- Resolve git token ---
    git_cfg: Optional[GitConfig] = None
    provider = project.git_provider or "github"
    result = await db.execute(
        select(GitConfig).where(
            GitConfig.user_id == current_user.id,
            GitConfig.provider == provider,
        )
    )
    git_cfg = result.scalar_one_or_none()

    token = git_cfg.access_token if git_cfg and not git_cfg.token_expired else None  # noqa: F811

    # Determine repo_full_name for this specific repo_dir
    # Match dir against project dirs to pick the right repo
    repo_full_name: Optional[str] = None
    if repo_dir == project.monolithic_dir:
        repo_full_name = project.repo_full_name
    elif repo_dir == project.backend_dir:
        repo_full_name = project.backend_repo_full_name or project.repo_full_name
    elif repo_dir == project.frontend_dir:
        repo_full_name = project.frontend_repo_full_name or project.repo_full_name
    else:
        repo_full_name = project.repo_full_name

    # --- Push ---
    if token and repo_full_name and provider == "github":
        remote_url = f"https://{token}@github.com/{repo_full_name}.git"
        code, out = await _run(["git", "push", remote_url, feature_branch])
    else:
        code, out = await _run(["git", "push", "origin", feature_branch])

    await _run(["git", "checkout", orig_branch])  # always restore branch

    if code != 0:
        raise HTTPException(status_code=500, detail=f"git push failed: {out}")

    # --- Create PR (GitHub only) ---
    pr_url: Optional[str] = None
    if token and repo_full_name and provider == "github":
        try:
            owner, repo_name = repo_full_name.split("/", 1)
            pr_body = (
                "## Claude Optimization Files\n\n"
                "This PR adds `CLAUDE.md` and `.claude/commands/` to help Claude Code work faster "
                "and more accurately in this project.\n\n"
                "### Files included\n"
                + "\n".join(f"- `{p}`" for p in body.paths)
                + "\n\n"
                "_Generated by AutoDev Claude Optimization Setup. Review and merge when ready._"
            )
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    f"https://api.github.com/repos/{owner}/{repo_name}/pulls",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json={
                        "title": "chore: add Claude optimization files (CLAUDE.md + slash commands)",
                        "body": pr_body,
                        "head": feature_branch,
                        "base": base_branch,
                    },
                )
            if resp.status_code < 300:
                pr_url = resp.json().get("html_url")
        except Exception:
            pass  # PR creation failure is non-fatal; files are pushed

    msg = f"Pushed {len(body.paths)} file(s) to {feature_branch}"
    if pr_url:
        msg += f" · PR created"

    return {"branch": feature_branch, "message": msg, "pr_url": pr_url}
