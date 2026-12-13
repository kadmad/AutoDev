"""Saved browser login sessions for Playwright browser tests (one per project).

The user captures a session once: AutoDev opens a visible Chrome window at the app URL
(`playwright open --save-storage`), the user logs in (Google OAuth included) and closes the
window, and Playwright writes the cookies + localStorage to a storage-state file. Browser tests
then start Playwright MCP with `--isolated --storage-state <file>` so they begin already logged in.

Files live in ~/.autodev/browser-sessions/<project_id>.json with mode 0600 — they hold live
session cookies, so never log their contents or put them inside a project repository.
"""
import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Optional

from app.config import settings

SESSIONS_DIR = os.path.expanduser("~/.autodev/browser-sessions")

# project_id -> capture subprocess (in-memory; a capture outlives nothing but this API process)
_captures: dict[str, asyncio.subprocess.Process] = {}


def session_path(project_id: str) -> str:
    return os.path.join(SESSIONS_DIR, f"{project_id}.json")


def _pending_path(project_id: str) -> str:
    return os.path.join(SESSIONS_DIR, f"{project_id}.capturing.json")


def _is_valid_state(path: str) -> bool:
    try:
        with open(path) as f:
            data = json.load(f)
        return bool(data.get("cookies") or data.get("origins"))
    except (OSError, ValueError, AttributeError):
        return False


def _capture_running(project_id: str) -> bool:
    proc = _captures.get(project_id)
    return proc is not None and proc.returncode is None


def _promote_pending(project_id: str):
    """Move a finished capture into place. A cancelled/empty capture never replaces a good session."""
    pending = _pending_path(project_id)
    if not os.path.exists(pending) or _capture_running(project_id):
        return
    if _is_valid_state(pending):
        os.chmod(pending, 0o600)
        os.replace(pending, session_path(project_id))
    else:
        try:
            os.unlink(pending)
        except OSError:
            pass


def usable_session(project_id: str) -> Optional[str]:
    """Path of a valid saved session for the project, else None."""
    _promote_pending(project_id)
    path = session_path(project_id)
    return path if _is_valid_state(path) else None


def session_info(project_id: str) -> dict:
    _promote_pending(project_id)
    path = session_path(project_id)
    saved_at = None
    if _is_valid_state(path):
        saved_at = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc).isoformat()
    return {"saved": saved_at is not None, "saved_at": saved_at, "capturing": _capture_running(project_id)}


async def start_capture(project_id: str, url: str) -> None:
    """Open a visible Chrome at `url`; the session is saved when the user closes the window."""
    if _capture_running(project_id):
        raise RuntimeError("A login window is already open for this project — close it to save the session")
    os.makedirs(SESSIONS_DIR, mode=0o700, exist_ok=True)
    pending = _pending_path(project_id)
    # Pre-create with 0600: Playwright overwrites the existing file, keeping its permissions
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("{}")
    proc = await asyncio.create_subprocess_exec(
        "npx", "-y", "-p", f"@playwright/mcp@{settings.PLAYWRIGHT_MCP_VERSION}",
        "playwright", "open", "--channel", "chrome", f"--save-storage={pending}", url,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    _captures[project_id] = proc

    async def _finish():
        await proc.wait()
        _promote_pending(project_id)

    asyncio.create_task(_finish())


def clear_session(project_id: str) -> bool:
    removed = False
    for p in (session_path(project_id), _pending_path(project_id)):
        try:
            os.unlink(p)
            removed = True
        except FileNotFoundError:
            pass
    return removed
