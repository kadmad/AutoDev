import asyncio
import json
import os
import signal
from asyncio.subprocess import PIPE
from typing import AsyncIterator, Callable, Optional


import re as _re

from app.services.redis_service import register_process, unregister_process

_TOKEN_EXHAUSTION_PATTERNS = [
    "context_length_exceeded",
    "context window is full",
    "exceeds the context window",
    "maximum context length",
    "too many tokens",
    "token limit",
    "overloaded_error",
    "rate_limit_exceeded",
    "context_window_exceeded",
    "input is too long",
    "usage_limit_reached",
    "daily token limit",
    "monthly token limit",
    "rate limit",
    "please try again later",
    "overloaded",
    "quota exceeded",
    "billing",
    "max_tokens",
    "prompt is too long",
    "output length",
    # Claude Code CLI specific messages
    "you've hit your limit",
    "you have hit your limit",
    "hit your usage limit",
    "usage limit reached",
    "resets ",          # "resets 3:30am (Asia/Calcutta)"
    "out of tokens",
    "token budget",
]


def is_token_exhausted(output: str) -> bool:
    """Return True if the output indicates Claude ran out of context / token budget."""
    lower = output.lower()
    return any(p.lower() in lower for p in _TOKEN_EXHAUSTION_PATTERNS)


def extract_retry_hint(output: str) -> Optional[str]:
    """
    Extract a human-readable retry hint from a rate-limit or usage-limit message.
    Handles both:
      - "please try again in 30 seconds / 2 minutes"
      - "resets 3:30am (Asia/Calcutta)"   (Claude Code CLI style)
    Returns a short string like "5 minutes", "3:30am (Asia/Calcutta)", or None.
    """
    lower = output.lower()

    # Claude Code CLI: "resets 3:30am (Asia/Calcutta)" or "resets at 3:30am"
    m = _re.search(r"resets\s+(?:at\s+)?(\d{1,2}:\d{2}(?:am|pm)?(?:\s*\([^)]+\))?)", lower)
    if m:
        # Return the original-case version
        start = m.start(1)
        return output[m.start(1):m.start(1) + len(m.group(1))].strip()

    # "please try again in 30 seconds" / "retry after 2 minutes"
    sec_patterns = [
        (r"try again in (\d+)\s*second", 1),
        (r"retry.{0,10}after (\d+)\s*second", 1),
        (r"(\d+)\s*second[s]? before retrying", 1),
        (r"try again in (\d+)\s*minute", 60),
        (r"retry.{0,10}after (\d+)\s*minute", 60),
        (r"(\d+)\s*minute[s]? before retrying", 60),
        (r"try again in (\d+)\s*hour", 3600),
    ]
    for pat, multiplier in sec_patterns:
        m2 = _re.search(pat, lower)
        if m2:
            val = int(m2.group(1)) * multiplier
            if val < 60:
                return f"{val} seconds"
            elif val < 3600:
                mins = val // 60
                return f"{mins} minute{'s' if mins != 1 else ''}"
            else:
                hrs = val // 3600
                return f"{hrs} hour{'s' if hrs != 1 else ''}"
    return None


def extract_retry_seconds(output: str) -> Optional[int]:
    """Legacy: return retry seconds. Use extract_retry_hint() for display."""
    hint = extract_retry_hint(output)
    if not hint:
        return None
    # Only return seconds if it's a duration (not a clock time like "3:30am")
    m = _re.match(r"(\d+)\s*(second|minute|hour)", hint)
    if not m:
        return None
    val, unit = int(m.group(1)), m.group(2)
    return val * {"second": 1, "minute": 60, "hour": 3600}[unit]


def _kill_group(pid: int):
    """SIGKILL the process group started with start_new_session=True (pgid == pid)."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _clean_env() -> dict:
    """Return env without CLAUDECODE so nested claude CLI calls are allowed."""
    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    return env


def _extract_assistant_text(event: dict) -> str:
    """Pull plain text from an assistant stream-json event."""
    if event.get("type") != "assistant":
        return ""
    content = event.get("message", {}).get("content", [])
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block["text"])
    return "".join(parts)


async def run_claude(
    cwd: str,
    prompt: str,
    plan_mode: bool = False,
    stream_callback: Optional[Callable[[str], None]] = None,
    mcp_config_path: Optional[str] = None,
    resume_session_id: Optional[str] = None,
    session_id: Optional[str] = None,
    pid_callback: Optional[Callable[[int], None]] = None,
    run_id: Optional[str] = None,
    timeout: Optional[float] = None,
    disable_tools: bool = False,
    add_dirs: Optional[list[str]] = None,
    tool_callback: Optional[Callable[[str, dict], None]] = None,
) -> tuple[str, int, Optional[str]]:
    """
    Run claude CLI as subprocess with stream-json output.
    Prompt is passed via stdin to avoid arg-parsing conflicts with --allowedTools.
    Returns (full_text_output, exit_code, session_id).

    run_id        — pipeline run this process belongs to. The process group is registered in Redis
                    so POST /pipelines/{id}/cancel can kill it.
    timeout       — wall-clock seconds; on expiry the process group is killed and exit code 124 returned.
    disable_tools — run with no tools at all (pure text in / text out).
    add_dirs      — extra directories Claude may read/edit besides `cwd` (multi-repo workspaces).
    """
    cmd = [
        "claude", "--print", "--dangerously-skip-permissions",
        "--output-format", "stream-json", "--verbose",
    ]
    if disable_tools:
        cmd += ["--tools", ""]
    elif plan_mode:
        cmd += ["--allowedTools", "Read,Glob,Grep,Write,Edit"]
    if mcp_config_path:
        cmd += ["--mcp-config", mcp_config_path]
    if resume_session_id:
        cmd += ["--resume", resume_session_id]
    if session_id and not resume_session_id:
        cmd += ["--session-id", session_id]
    if add_dirs:
        # variadic option — keep it last so it cannot swallow other arguments
        cmd += ["--add-dir", *add_dirs]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        env=_clean_env(),
        limit=20 * 1024 * 1024,  # 20 MB — Playwright MCP can return large base64 screenshots
        start_new_session=True,   # own process group so killpg() kills all descendants
    )

    if pid_callback:
        try:
            pid_callback(proc.pid)
        except Exception:
            pass
    if run_id:
        try:
            register_process(run_id, proc.pid)
        except Exception:
            pass

    try:
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        pass  # process died immediately (e.g. cancelled) — the reader loops below will finish

    output_lines: list[str] = []
    captured_session_id: Optional[str] = None
    result_text: Optional[str] = None

    async def _fire(text: str):
        if not stream_callback:
            return
        if asyncio.iscoroutinefunction(stream_callback):
            await stream_callback(text)
        else:
            stream_callback(text)

    async def read_stdout():
        nonlocal captured_session_id, result_text
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").rstrip("\n")
            try:
                event = json.loads(raw)
                etype = event.get("type", "")

                # Capture session_id from any event that carries it
                sid = event.get("session_id")
                if sid:
                    captured_session_id = sid

                if etype == "assistant":
                    if tool_callback:
                        # Tool calls (e.g. Playwright browser actions) — for live progress only, not output
                        for block in event.get("message", {}).get("content", []) or []:
                            if isinstance(block, dict) and block.get("type") == "tool_use":
                                try:
                                    tool_callback(block.get("name", ""), block.get("input") or {})
                                except Exception:  # noqa: BLE001 — progress must never break the run
                                    pass
                    text = _extract_assistant_text(event)
                    if text:
                        for tline in text.splitlines():
                            output_lines.append(tline)
                            await _fire(tline)
                elif etype == "result":
                    r = event.get("result", "")
                    if r:
                        result_text = r
                elif etype == "error":
                    # Capture error events so is_token_exhausted() can inspect them
                    err_obj = event.get("error", {})
                    err_msg = err_obj.get("message", "") if isinstance(err_obj, dict) else str(err_obj)
                    err_type = err_obj.get("type", "") if isinstance(err_obj, dict) else ""
                    combined = f"[ERROR:{err_type}] {err_msg}".strip()
                    if combined and combined != "[ERROR:] ":
                        output_lines.append(combined)
                        await _fire(combined)
                # system / user events — ignore for output purposes
            except json.JSONDecodeError:
                # Non-JSON line (e.g. plain error message before stream started)
                output_lines.append(raw)
                await _fire(raw)

    async def read_stderr():
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            decoded = line.decode("utf-8", errors="replace").rstrip("\n")
            output_lines.append(decoded)
            await _fire(decoded)

    timed_out = False
    try:
        await asyncio.wait_for(
            asyncio.gather(read_stdout(), read_stderr()), timeout=timeout
        )
    except asyncio.TimeoutError:
        timed_out = True
        output_lines.append(f"[ERROR:timeout] claude did not finish within {int(timeout or 0)}s and was killed")
        _kill_group(proc.pid)
    except asyncio.CancelledError:
        _kill_group(proc.pid)
        raise
    finally:
        if run_id:
            try:
                unregister_process(run_id, proc.pid)
            except Exception:
                pass
    await proc.wait()

    # result_text is the canonical full output; fall back to accumulated streamed lines
    final_output = result_text if result_text else "\n".join(output_lines)
    return final_output, (124 if timed_out else proc.returncode), captured_session_id


async def stream_claude(
    cwd: str,
    prompt: str,
    plan_mode: bool = False,
    mcp_config_path: Optional[str] = None,
    resume_session_id: Optional[str] = None,
) -> AsyncIterator[str]:
    """Async generator that yields text lines from claude CLI (stream-json parsed)."""
    cmd = [
        "claude", "--print", "--dangerously-skip-permissions",
        "--output-format", "stream-json", "--verbose",
    ]
    if plan_mode:
        cmd += ["--allowedTools", "Read,Glob,Grep,Write,Edit"]
    if mcp_config_path:
        cmd += ["--mcp-config", mcp_config_path]
    if resume_session_id:
        cmd += ["--resume", resume_session_id]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        env=_clean_env(),
        limit=20 * 1024 * 1024,  # 20 MB — Playwright MCP can return large base64 screenshots
        start_new_session=True,   # own process group so killpg() kills all descendants
    )

    proc.stdin.write(prompt.encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        raw = line.decode("utf-8", errors="replace").rstrip("\n")
        try:
            event = json.loads(raw)
            text = _extract_assistant_text(event)
            if text:
                for tline in text.splitlines():
                    yield tline
        except json.JSONDecodeError:
            yield raw

    await proc.wait()
