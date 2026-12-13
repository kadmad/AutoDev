"""VS Code multi-root workspace support.

A project can point at a ``*.code-workspace`` file (or a plain directory that contains several
repositories) instead of a single directory. The workspace's folders are mapped to the git
repositories that contain them; a pipeline run then

1. plans with read access to every repository,
2. creates an isolated git worktree *per affected repository* under one staging directory
   (``<WORKSPACES_DIR>/<run>/<repo-name>/``), so one Claude session can change several services
   consistently,
3. creates one pull request per repository that actually changed.

Everything here is independent of the database so it can be unit-tested with temporary repos.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field, asdict
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse

from app.config import settings

GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


# ── data ─────────────────────────────────────────────────────────────────────

@dataclass
class WorkspaceRepo:
    name: str                       # unique, used as the directory name inside the staging dir
    path: str                       # absolute path of the repository root
    folders: list[str] = field(default_factory=list)   # workspace folders that live in this repo
    remote_url: Optional[str] = None
    https_url: Optional[str] = None
    provider: Optional[str] = None  # "github" | "gitlab" | None
    repo_full_name: Optional[str] = None   # owner/repo (GitHub) or group/sub/project (GitLab)
    default_branch: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class WorkspaceScan:
    repos: list[WorkspaceRepo]
    warnings: list[str]
    root: str  # directory Claude should use as its cwd while planning


# ── workspace file parsing ───────────────────────────────────────────────────

def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas (VS Code .code-workspace files are JSONC)."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(c)
            i += 1
    cleaned = "".join(out)
    # trailing commas before } or ]  (strings were preserved above, so this regex is safe enough:
    # a literal ",}" inside a string is vanishingly rare in a workspace file)
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def parse_workspace_folders(workspace_file: str) -> tuple[list[str], list[str]]:
    """Return (absolute folder paths, warnings) declared by a .code-workspace file."""
    warnings: list[str] = []
    base = os.path.dirname(os.path.abspath(workspace_file))
    try:
        with open(workspace_file, encoding="utf-8") as f:
            data = json.loads(strip_jsonc(f.read()))
    except FileNotFoundError:
        raise ValueError(f"Workspace file not found: {workspace_file}")
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read workspace file: {exc}")

    entries = data.get("folders") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError("The workspace file has no 'folders' entries")

    folders: list[str] = []
    for entry in entries:
        raw = None
        if isinstance(entry, dict):
            raw = entry.get("path")
            if raw is None and isinstance(entry.get("uri"), str):
                uri = urlparse(entry["uri"])
                if uri.scheme == "file":
                    raw = unquote(uri.path)
                else:
                    warnings.append(f"Skipped remote folder {entry['uri']} (only local folders are supported)")
                    continue
        elif isinstance(entry, str):
            raw = entry
        if not raw:
            continue
        path = os.path.expanduser(raw)
        if not os.path.isabs(path):
            path = os.path.join(base, path)
        path = os.path.realpath(path)
        if not os.path.isdir(path):
            warnings.append(f"Folder does not exist: {path}")
            continue
        if path not in folders:
            folders.append(path)
    return folders, warnings


# ── git helpers ──────────────────────────────────────────────────────────────

async def git(cwd: str, *args: str, timeout: float = 60) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", *args,
        cwd=cwd, env=GIT_ENV,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return 124, "", f"git {' '.join(args)} timed out"
    return proc.returncode or 0, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


_SCP_RE = re.compile(r"^(?:[\w.-]+@)?(?P<host>[\w.-]+):(?P<path>(?!//).+)$")


def parse_remote(url: str | None) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Return (provider, host, full_name, https_url) for a git remote URL, or Nones."""
    if not url:
        return None, None, None, None
    url = url.strip()
    host = path = None
    if "://" in url:
        p = urlparse(url)
        host, path = p.hostname, p.path
    else:
        m = _SCP_RE.match(url)  # git@github.com:owner/repo.git
        if m:
            host, path = m.group("host"), m.group("path")
    if not host or not path:
        return None, None, None, None
    full = path.strip("/")
    if full.endswith(".git"):
        full = full[:-4]
    if not full:
        return None, host, None, None
    h = host.lower()
    provider = "github" if h == "github.com" or h.startswith("github.") else ("gitlab" if "gitlab" in h else None)
    return provider, host, full, f"https://{host}/{full}"


async def _toplevel(folder: str) -> Optional[str]:
    rc, out, _ = await git(folder, "rev-parse", "--show-toplevel")
    return os.path.realpath(out) if rc == 0 and out else None


async def default_branch_of(repo: str) -> Optional[str]:
    rc, out, _ = await git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if rc == 0 and out.startswith("origin/"):
        return out[len("origin/"):]
    rc, out, _ = await git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return out if rc == 0 and out and out != "HEAD" else None


async def branch_exists(repo: str, name: str) -> Optional[str]:
    """Return the ref to start from (`name` or `origin/name`) if the branch exists, else None."""
    for cand in (name, f"origin/{name}"):
        rc, _, _ = await git(repo, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if rc == 0:
            return cand
    return None


async def resolve_start_point(repo: str, preferred: Optional[str], default_branch: Optional[str]) -> tuple[str, str]:
    """(start_ref, base_branch_name). Prefers the project's base branch, then the repo's default."""
    for name in (preferred, default_branch):
        if name:
            ref = await branch_exists(repo, name)
            if ref:
                return ref, name
    return "HEAD", default_branch or preferred or "main"


# ── discovery ────────────────────────────────────────────────────────────────

def _unique_name(base: str, taken: set[str]) -> str:
    name, i = base, 2
    while name in taken:
        name = f"{base}-{i}"
        i += 1
    taken.add(name)
    return name


async def scan_workspace(path: str) -> WorkspaceScan:
    """Resolve a .code-workspace file (or a directory of repositories) into git repositories."""
    path = os.path.realpath(os.path.expanduser(path.strip()))
    warnings: list[str] = []
    if os.path.isfile(path):
        folders, warnings = parse_workspace_folders(path)
        root = os.path.dirname(path)
    elif os.path.isdir(path):
        root = path
        if os.path.exists(os.path.join(path, ".git")):
            folders = [path]
        else:  # a parent directory that contains repositories
            folders = sorted(
                os.path.join(path, d) for d in os.listdir(path)
                if os.path.isdir(os.path.join(path, d)) and os.path.exists(os.path.join(path, d, ".git"))
            )
            if not folders:
                raise ValueError("No git repositories found directly inside this directory")
    else:
        raise ValueError(f"Path does not exist: {path}")

    by_root: dict[str, WorkspaceRepo] = {}
    taken: set[str] = set()
    for folder in folders:
        top = await _toplevel(folder)
        if not top:
            warnings.append(f"Not inside a git repository, ignored: {folder}")
            continue
        repo = by_root.get(top)
        if repo is None:
            rc, remote, _ = await git(top, "remote", "get-url", "origin")
            remote = remote if rc == 0 and remote else None
            provider, _host, full, https = parse_remote(remote)
            repo = WorkspaceRepo(
                name=_unique_name(os.path.basename(top) or "repo", taken),
                path=top,
                remote_url=remote,
                https_url=https,
                provider=provider,
                repo_full_name=full,
                default_branch=await default_branch_of(top),
            )
            if not remote:
                warnings.append(f"{repo.name}: no 'origin' remote — changes here cannot be pushed / get a PR")
            by_root[top] = repo
        if folder not in repo.folders:
            repo.folders.append(folder)
    repos = list(by_root.values())
    if not repos:
        raise ValueError("None of the workspace folders is inside a git repository")
    return WorkspaceScan(repos=repos, warnings=warnings, root=root)


# ── plan-driven repository selection ─────────────────────────────────────────

# Markdown '#' headings and "1. **Heading**" lines end a section; bullets / bold list items do not.
_HEADING_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s+|\d+[.)]\s+\*\*)", re.MULTILINE)


def _mentions(text: str, name: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_-])", text, re.IGNORECASE))


def affected_section(plan: str) -> str:
    """Text of the plan's 'Affected Repositories' section ('' when absent)."""
    m = re.search(r"^.*affected\s+repositor(?:y|ies).*$", plan, re.IGNORECASE | re.MULTILINE)
    if not m:
        return ""
    rest = plan[m.end():]
    nxt = None
    for h in _HEADING_RE.finditer(rest):
        # the first following heading that isn't a plain bullet ends the section
        nxt = h.start()
        break
    return rest[: nxt if nxt is not None else 8000][:8000]


def select_affected_repos(plan: str, repos: list[WorkspaceRepo]) -> tuple[list[WorkspaceRepo], str]:
    """Pick the repositories a plan touches. Returns (repos, how) where `how` explains the choice.

    1. names listed in the plan's 'Affected Repositories' section,
    2. else every repository whose name appears anywhere in the plan,
    3. else all repositories (the plan did not say — better to over-include than silently do nothing).
    """
    section = affected_section(plan or "")
    if section:
        picked = [r for r in repos if _mentions(section, r.name)]
        if picked:
            return picked, "listed in the plan's 'Affected Repositories' section"
    picked = [r for r in repos if _mentions(plan or "", r.name)]
    if picked:
        return picked, "repository names mentioned in the plan"
    return list(repos), "the plan did not name any repository — using all workspace repositories"


# ── worktrees ────────────────────────────────────────────────────────────────

def staging_dir_for(run_id: str) -> str:
    base = os.path.expanduser(settings.WORKSPACES_DIR)
    return os.path.join(base, run_id.replace("-", "")[:12])


def branch_for(run_id: str, task_number: str = "", task_title: str = "", task_id: str = "") -> str:
    """Feature branch name. Prefer Zoho task number — only one AI run per project at a time."""
    import re
    if task_number:
        safe_num = re.sub(r"[^a-zA-Z0-9\-_]", "-", task_number).strip("-")
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", (task_title or "").lower())[:40].strip("-")
        return f"autodev/{safe_num}-{slug}" if slug else f"autodev/{safe_num}"
    if task_id:
        safe_id = re.sub(r"[^a-zA-Z0-9\-_.]", "-", task_id)
        return f"autodev/{safe_id}"
    return f"autodev/{run_id.replace('-', '')[:12]}"


async def remove_worktree(repo_path: str, worktree_path: str, branch: Optional[str] = None):
    """Remove one worktree (and optionally its local branch). Never raises."""
    try:
        await git(repo_path, "worktree", "remove", "--force", worktree_path)
        shutil.rmtree(worktree_path, ignore_errors=True)
        await git(repo_path, "worktree", "prune")
        if branch:
            await git(repo_path, "branch", "-D", branch)
    except Exception:  # noqa: BLE001
        pass


async def create_workspace_worktrees(
    run_id: str,
    repos: Iterable[WorkspaceRepo],
    preferred_base: Optional[str],
    branch: Optional[str] = None,
) -> tuple[str, list[dict], list[str]]:
    """Create `<staging>/<repo-name>` worktrees on a fresh branch for each repo.

    Returns (staging_dir, entries, warnings). Each entry:
    {name, repo_path, worktree_path, branch, base_branch, provider, repo_full_name, https_url,
     remote_url, head_before}
    """
    staging = staging_dir_for(run_id)
    branch = branch or branch_for(run_id)
    os.makedirs(staging, exist_ok=True)
    entries: list[dict] = []
    warnings: list[str] = []
    for repo in repos:
        wt = os.path.join(staging, repo.name)
        # stale leftovers from an earlier attempt of this run
        if os.path.exists(wt):
            await remove_worktree(repo.path, wt)
        await git(repo.path, "worktree", "prune")
        rc, _, _ = await git(repo.path, "rev-parse", "--verify", "--quiet", branch)
        if rc == 0:
            await git(repo.path, "branch", "-D", branch)

        start, base_name = await resolve_start_point(repo.path, preferred_base, repo.default_branch)
        rc, _, err = await git(repo.path, "worktree", "add", "-b", branch, wt, start)
        if rc != 0:
            warnings.append(f"{repo.name}: could not create worktree ({err})")
            continue
        _, head, _ = await git(wt, "rev-parse", "HEAD")
        entries.append({
            "name": repo.name,
            "repo_path": repo.path,
            "worktree_path": wt,
            "branch": branch,
            "base_branch": base_name,
            "start_point": start,
            "provider": repo.provider,
            "repo_full_name": repo.repo_full_name,
            "https_url": repo.https_url,
            "remote_url": repo.remote_url,
            "head_before": head,
        })
    return staging, entries, warnings


async def workspace_inplace_entries(run_id: str, repos: list) -> tuple[str, list[dict], list[str]]:
    """Build workspace entries that point at the live checkout (current branch) — no worktree.

    Used when create_feature_branch is off. Never pass these to remove_worktree cleanup.
    Returns (staging_dir, entries, warnings). staging_dir is a neutral Claude cwd under
    WORKSPACES_DIR holding one symlink per repo (`<staging>/<repo-name>` -> live checkout), the same
    layout as worktree mode. Running Claude from inside a real repo would load that repo's
    `.claude/settings.json` hooks for the whole multi-repo session, and repo-relative hook paths
    break as soon as the agent works in another repo (every tool call then gets rejected).
    """
    entries: list[dict] = []
    warnings: list[str] = []
    for repo in repos:
        path = os.path.realpath(repo.path)
        if not os.path.isdir(path):
            warnings.append(f"{repo.name}: path missing ({path})")
            continue
        rc, branch, err = await git(path, "rev-parse", "--abbrev-ref", "HEAD")
        if rc != 0 or not branch or branch == "HEAD":
            warnings.append(f"{repo.name}: could not read current branch ({err or branch})")
            branch = branch if branch and branch != "HEAD" else "HEAD"
        _, head, _ = await git(path, "rev-parse", "HEAD")
        entries.append({
            "name": repo.name,
            "repo_path": path,
            "worktree_path": path,  # same as repo — agents write in place
            "branch": branch,
            "base_branch": branch,
            "start_point": branch,
            "provider": repo.provider,
            "repo_full_name": repo.repo_full_name,
            "https_url": repo.https_url,
            "remote_url": repo.remote_url,
            "head_before": head,
            "inplace": True,
        })
    if not entries:
        return "", entries, warnings
    staging = staging_dir_for(run_id)
    if os.path.isdir(staging):
        _remove_staging(staging)
    os.makedirs(staging, exist_ok=True)
    for e in entries:
        link = os.path.join(staging, e["name"])
        try:
            os.symlink(e["repo_path"], link, target_is_directory=True)
        except OSError as exc:
            warnings.append(f"{e['name']}: could not link into staging dir ({exc})")
    return staging, entries, warnings


def restore_inplace_staging(run_id: str, entries: list[dict] | None) -> Optional[str]:
    """Recreate the symlink staging dir of an in-place workspace run. None if not an in-place run
    or a live checkout is gone."""
    if not entries or not all(e.get("inplace") for e in entries):
        return None
    if not all(os.path.isdir(e["repo_path"]) for e in entries):
        return None
    staging = staging_dir_for(run_id)
    os.makedirs(staging, exist_ok=True)
    for e in entries:
        link = os.path.join(staging, e["name"])
        if not os.path.lexists(link):
            os.symlink(e["repo_path"], link, target_is_directory=True)
    return staging


def _remove_staging(staging: str):
    """Delete a staging dir without ever following its repo symlinks into a live checkout."""
    try:
        for name in os.listdir(staging):
            p = os.path.join(staging, name)
            if os.path.islink(p):
                os.unlink(p)
    except OSError:
        pass
    shutil.rmtree(staging, ignore_errors=True)


async def cleanup_workspace(entries: list[dict] | None, staging: Optional[str]):
    """Remove every worktree + branch of a workspace run and the staging directory.

    Skips inplace entries (create_feature_branch=off) so we never delete the real checkout.
    """
    for e in entries or []:
        if e.get("inplace") or e.get("worktree_path") == e.get("repo_path"):
            continue
        await remove_worktree(e["repo_path"], e["worktree_path"], e.get("branch"))
    # only ever delete inside the configured workspaces directory
    base = os.path.realpath(os.path.expanduser(settings.WORKSPACES_DIR))
    if staging and os.path.realpath(staging).startswith(base + os.sep):
        _remove_staging(staging)


async def has_changes(entry: dict) -> bool:
    """True if the repo's worktree has uncommitted changes or commits beyond its start point."""
    wt = entry["worktree_path"]
    if not os.path.isdir(wt):
        return False
    _, status, _ = await git(wt, "status", "--porcelain")
    if status.strip():
        return True
    base = entry.get("head_before")
    if base:
        _, count, _ = await git(wt, "rev-list", "--count", f"{base}..HEAD")
        return count.strip().isdigit() and int(count) > 0
    return False


async def reset_agent_commits(entry: dict) -> bool:
    """If an agent committed (HEAD moved) undo the commits but keep the changes. True if undone."""
    wt, base = entry["worktree_path"], entry.get("head_before")
    if not base or not os.path.isdir(wt):
        return False
    _, head, _ = await git(wt, "rev-parse", "HEAD")
    if head and head != base:
        rc, _, _ = await git(wt, "reset", "--mixed", base)
        return rc == 0
    return False


# ── VS Code tasks → multi-service test starts ────────────────────────────────

_FOLDER_VAR_RE = re.compile(r"\$\{workspaceFolder(?::([^}]+))?\}")


def _expand_workspace_vars(text: str, folders_by_name: dict[str, str], default_folder: str) -> str:
    def repl(m):
        name = m.group(1)
        if name:
            return folders_by_name.get(name, folders_by_name.get(name.lower(), m.group(0)))
        return default_folder
    return _FOLDER_VAR_RE.sub(repl, text)


def _workspace_folder_map(workspace_path: str) -> tuple[dict[str, str], str, list[str]]:
    """name → absolute path, default folder, warnings."""
    warnings: list[str] = []
    path = os.path.realpath(os.path.expanduser(workspace_path))
    folders_by_name: dict[str, str] = {}
    default = path if os.path.isdir(path) else os.path.dirname(path)
    try:
        if os.path.isfile(path) and path.endswith((".code-workspace", ".code-workspace.json")) or path.endswith(".code-workspace"):
            folders, w = parse_workspace_folders(path)
            warnings.extend(w)
            with open(path, encoding="utf-8") as f:
                data = json.loads(strip_jsonc(f.read()))
            entries = data.get("folders") or []
            for i, entry in enumerate(entries):
                if i >= len(folders):
                    break
                abs_p = folders[i]
                name = None
                if isinstance(entry, dict):
                    name = entry.get("name")
                if not name:
                    name = os.path.basename(abs_p.rstrip("/"))
                folders_by_name[name] = abs_p
                folders_by_name[name.lower()] = abs_p
            default = os.path.dirname(path)
        elif os.path.isdir(path):
            folders_by_name[os.path.basename(path)] = path
            default = path
    except ValueError as exc:
        warnings.append(str(exc))
    return folders_by_name, default, warnings


def _tasks_json_paths(workspace_path: str, folders_by_name: dict[str, str]) -> list[str]:
    path = os.path.realpath(os.path.expanduser(workspace_path))
    candidates: list[str] = []
    roots = set()
    if os.path.isfile(path):
        roots.add(os.path.dirname(path))
    else:
        roots.add(path)
    roots.update(folders_by_name.values())
    for root in roots:
        candidates.append(os.path.join(root, ".vscode", "tasks.json"))
    # unique preserve order
    seen = set()
    out = []
    for c in candidates:
        if c not in seen and os.path.isfile(c):
            seen.add(c)
            out.append(c)
    return out


def parse_vscode_tasks(workspace_path: str) -> tuple[list[dict], list[str]]:
    """Discover start-like shell tasks from VS Code tasks.json near a workspace.

    Returns (services, warnings) where each service is:
      {name, repo, command, port, cwd}
    `port` is None until the user fills it (tasks rarely declare ports).
    Compound tasks are expanded via dependsOn (parallel leaf shell tasks).
    """
    folders_by_name, default_folder, warnings = _workspace_folder_map(workspace_path)
    task_files = _tasks_json_paths(workspace_path, folders_by_name)
    if not task_files:
        warnings.append("No .vscode/tasks.json found next to the workspace or its folders")
        return [], warnings

    all_tasks: dict[str, dict] = {}  # label → task
    for tf in task_files:
        try:
            with open(tf, encoding="utf-8") as f:
                data = json.loads(strip_jsonc(f.read()))
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"Could not read {tf}: {exc}")
            continue
        for t in data.get("tasks") or []:
            if isinstance(t, dict) and t.get("label"):
                all_tasks[str(t["label"])] = {**t, "_file": tf}

    def leaf_shell_tasks(label: str, seen: set[str]) -> list[dict]:
        if label in seen:
            return []
        seen.add(label)
        t = all_tasks.get(label)
        if not t:
            return []
        deps = t.get("dependsOn")
        if deps:
            if isinstance(deps, str):
                deps = [deps]
            out = []
            for d in deps:
                out.extend(leaf_shell_tasks(str(d), seen))
            return out
        ttype = (t.get("type") or "shell").lower()
        if ttype not in ("shell", "process"):
            return []
        cmd = t.get("command")
        if not cmd:
            args = t.get("args") or []
            if ttype == "process" and args:
                cmd = " ".join(str(a) for a in ([t.get("command")] if t.get("command") else []) + list(args))
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        if not cmd or not str(cmd).strip():
            return []
        return [t]

    # Prefer compound / "start all" style labels; else every background/start-like shell task
    start_labels = []
    for label, t in all_tasks.items():
        low = label.lower()
        if t.get("dependsOn") and any(k in low for k in ("start", "dev", "serve", "up", "all", "run")):
            start_labels.append(label)
    if not start_labels:
        for label, t in all_tasks.items():
            low = label.lower()
            if t.get("dependsOn"):
                continue
            if t.get("isBackground") or any(k in low for k in ("start", "dev", "serve", "watch", "run")):
                start_labels.append(label)

    leaves: list[dict] = []
    seen_labels: set[str] = set()
    for label in start_labels:
        for t in leaf_shell_tasks(label, set()):
            if t["label"] in seen_labels:
                continue
            seen_labels.add(t["label"])
            leaves.append(t)

    services: list[dict] = []
    for t in leaves:
        options = t.get("options") or {}
        raw_cwd = options.get("cwd") or default_folder
        cwd = _expand_workspace_vars(str(raw_cwd), folders_by_name, default_folder)
        cwd = os.path.realpath(os.path.expanduser(cwd))
        cmd = t.get("command")
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        args = t.get("args") or []
        if args and t.get("type") == "process":
            cmd = " ".join([str(cmd or ""), *[str(a) for a in args]]).strip()
        elif args and isinstance(cmd, str) and t.get("type") in (None, "shell"):
            # some tasks put flags in args
            cmd = " ".join([cmd, *[str(a) for a in args]]).strip()
        cmd = _expand_workspace_vars(str(cmd), folders_by_name, default_folder)
        repo = os.path.basename(cwd.rstrip("/"))
        for name, path in folders_by_name.items():
            if os.path.realpath(path) == cwd:
                repo = name
                break
        services.append({
            "name": t["label"],
            "repo": repo,
            "command": cmd,
            "port": None,
            "cwd": cwd,
        })

    if not services:
        warnings.append("Found tasks.json but no start/dev/serve shell tasks to run")
    return services, warnings


def map_services_to_worktree(services: list[dict], workspace_repos: list[dict] | None, staging: str | None) -> list[dict]:
    """Rewrite service cwd into the run's worktree when that repo was checked out."""
    if not workspace_repos or not staging:
        return services
    by_name = {e["name"]: e for e in workspace_repos}
    by_path = {os.path.realpath(e["repo_path"]): e for e in workspace_repos}
    out = []
    for svc in services:
        cwd = os.path.realpath(svc.get("cwd") or "")
        entry = by_name.get(svc.get("repo")) or by_path.get(cwd)
        mapped = dict(svc)
        if entry:
            mapped["cwd"] = entry["worktree_path"]
            mapped["repo"] = entry["name"]
        out.append(mapped)
    return out
