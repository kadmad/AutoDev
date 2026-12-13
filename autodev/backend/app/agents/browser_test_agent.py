"""
BrowserTestAgent — runs Claude + Playwright MCP to auto-test the built app.
"""
import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
from typing import Optional

from app.agents.base import AgentResult, BaseAgent
from app.config import settings
from app.services.claude_service import run_claude


def _split_steps(steps: str) -> list[str]:
    """Planned steps of a scenario: "A → B → C" (or "->", or one per line) → ["A", "B", "C"]."""
    if not steps:
        return []
    parts = re.split(r"\s*(?:→|->|\n)\s*", steps.strip())
    return [re.sub(r"^\d+[.)]\s*", "", p).strip() for p in parts if p.strip()]


def _describe_action(name: str, tool_input: dict) -> str:
    """Short human label for a Playwright MCP tool call, e.g. 'click: Save button'."""
    short = name.split("__")[-1].removeprefix("browser_").replace("_", " ")
    for key in ("url", "element", "text", "key", "values"):
        val = tool_input.get(key)
        if val:
            return f"{short}: {val if isinstance(val, str) else json.dumps(val)}"[:120]
    return short


class BrowserTestAgent(BaseAgent):
    agent_type = "browser_test"

    async def run(
        self,
        project_dir: str,
        port: Optional[int],
        task_title: str,
        task_description: str,
        scenarios: list[dict],
        db=None,
    ) -> AgentResult:
        if not port:
            self.publish_log("[BrowserTest] No server port configured — skipping browser tests")
            return AgentResult(success=True, output="", exit_code=0)

        headless, storage_state, test_instructions = await self._browser_options()
        self.publish_log(
            f"[BrowserTest] Starting Playwright MCP session against http://localhost:{port} "
            f"({'headless' if headless else 'visible browser window'}"
            f"{', saved login session' if storage_state else ', no saved login'}) …"
        )

        # Write temp MCP config
        mcp_args = [f"@playwright/mcp@{settings.PLAYWRIGHT_MCP_VERSION}"]
        if headless:
            mcp_args.append("--headless")
        if storage_state:
            # Fresh in-memory profile seeded with the saved cookies/localStorage
            mcp_args += ["--isolated", "--storage-state", storage_state]
        mcp_config = {
            "mcpServers": {
                "playwright": {
                    "command": "npx",
                    "args": mcp_args,
                }
            }
        }
        config_fd, config_path = tempfile.mkstemp(
            prefix=f"autodev-playwright-{self.run_id}-", suffix=".json"
        )
        # Isolated work dir so Claude never writes screenshots/configs into the project
        test_work_dir = tempfile.mkdtemp(prefix=f"autodev-browser-{self.run_id}-")
        try:
            with os.fdopen(config_fd, "w") as f:
                json.dump(mcp_config, f)

            prompt = self._build_prompt(
                port, task_title, task_description, scenarios,
                test_instructions=test_instructions, logged_in=bool(storage_state),
            )

            short = self.run_id[:8]
            pid_file    = f"/tmp/autodev-playwright-pid-{short}"
            cancel_file = f"/tmp/autodev-playwright-cancel-{short}"

            # Remove any stale cancel flag from a previous run
            try:
                os.unlink(cancel_file)
            except FileNotFoundError:
                pass

            # Holds the subprocess PID so the stream callback can kill it directly
            _proc_pid: list[int | None] = [None]

            def _save_pid(pid: int):
                _proc_pid[0] = pid
                try:
                    with open(pid_file, "w") as f:
                        f.write(str(pid))
                except Exception:
                    pass

            def _kill_proc():
                """Kill claude subprocess + all its children from inside the worker."""
                pid = _proc_pid[0]
                if pid is None:
                    return
                try:
                    import subprocess as _sp
                    res = _sp.run(["pgrep", "-P", str(pid)], capture_output=True, text=True)
                    for c in res.stdout.strip().splitlines():
                        c = c.strip()
                        if c.isdigit():
                            try:
                                os.kill(int(c), signal.SIGKILL)
                            except Exception:
                                pass
                except Exception:
                    pass
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass

            # Real-time per-scenario streaming parser
            _current_name: list[str | None] = [None]
            _cancelled: list[bool] = [False]

            # Live progress: which scenario is running, its planned-step progress and browser actions
            _progress: dict = {"idx": None, "step": 0, "actions": 0}
            _totals = [len(_split_steps(s.get("steps", ""))) or 1 for s in scenarios]

            def _emit_progress(state: str, action: str = ""):
                i = _progress["idx"]
                if i is None or not (0 <= i < len(scenarios)):
                    return
                payload = {
                    "state": state,
                    "step": _progress["step"],
                    "total": _totals[i],
                    "actions": _progress["actions"],
                    "action": action[:300],
                }
                self.publish_log(f"__SCENARIO_PROGRESS__ {scenarios[i]['id']} {json.dumps(payload)}")

            def _on_tool(name: str, tool_input: dict):
                if _progress["idx"] is None:
                    return
                _progress["actions"] += 1
                _emit_progress("running", _describe_action(name, tool_input))

            def _on_progress_marker(stripped: str) -> bool:
                m = re.match(r'>>>\s*START SCENARIO\s+(\d+)', stripped, re.IGNORECASE)
                if m:
                    _progress.update(idx=int(m.group(1)) - 1, step=0, actions=0)
                    _emit_progress("running", "starting")
                    return True
                m = re.match(r'>>>\s*STEP\s+(\d+)\s*/\s*(\d+)', stripped, re.IGNORECASE)
                if m and _progress["idx"] is not None:
                    _progress["step"] = min(int(m.group(1)), _totals[_progress["idx"]])
                    _emit_progress("running")
                    return True
                m = re.match(r'>>>\s*END SCENARIO\s+(\d+)\s*:\s*(PASSED|FAILED)\s*(?:[-—:]+\s*(.+))?', stripped, re.IGNORECASE)
                if m:
                    _progress["idx"] = int(m.group(1)) - 1
                    if 0 <= _progress["idx"] < len(scenarios):
                        status_val = m.group(2).lower()
                        _progress["step"] = _totals[_progress["idx"]]
                        _emit_progress(status_val, (m.group(3) or "").strip())
                        self.publish_log(f"__SCENARIO_STATUS__ {scenarios[_progress['idx']]['id']} {status_val}")
                    _progress["idx"] = None
                    return True
                return False

            def _on_line(line: str):
                self.publish_log(f"[BrowserTest] {line}")
                stripped = line.strip()
                if _on_progress_marker(stripped):
                    return
                m = re.match(r'###\s+Scenario:\s+(.+)', stripped)
                if m:
                    _current_name[0] = m.group(1).strip()
                    return
                m2 = re.match(r'[-*]\s*Status:\s*(PASSED|FAILED)', stripped, re.IGNORECASE)
                if m2 and _current_name[0]:
                    status_val = m2.group(1).lower()
                    name = _current_name[0]
                    for s in scenarios:
                        if name.lower() == s['name'].lower() or \
                           name.lower() in s['name'].lower() or \
                           s['name'].lower() in name.lower():
                            self.publish_log(f"__SCENARIO_STATUS__ {s['id']} {status_val}")
                            _current_name[0] = None
                            break

            # ── Cancel watcher: checks cancel file every second regardless of output ──
            # This fixes the case where Claude is silent (waiting for Playwright browser
            # action) and _on_line is never called.
            async def _cancel_watcher():
                while True:
                    await asyncio.sleep(1)
                    if os.path.exists(cancel_file):
                        _cancelled[0] = True
                        self.publish_log("[BrowserTest] Cancellation requested — killing process…")
                        _kill_proc()
                        return

            # Run both concurrently — watcher fires within 1s of cancel file being created
            run_task = asyncio.create_task(
                run_claude(
                    cwd=test_work_dir,
                    prompt=prompt,
                    mcp_config_path=config_path,
                    stream_callback=_on_line,
                    tool_callback=_on_tool,
                    pid_callback=_save_pid,
                    run_id=self.run_id,
                )
            )
            watch_task = asyncio.create_task(_cancel_watcher())

            try:
                output, exit_code, _session_id = await asyncio.wait_for(run_task, timeout=900)
            except asyncio.CancelledError:
                output, exit_code, _session_id = "", -1, None
            finally:
                watch_task.cancel()
                try:
                    await watch_task
                except asyncio.CancelledError:
                    pass

            # Clean up temp files
            for _f in (pid_file, cancel_file):
                try:
                    os.unlink(_f)
                except Exception:
                    pass

            # Cancelled by user
            if _cancelled[0] or (exit_code is not None and exit_code < 0):
                self.publish_log("[BrowserTest] Tests cancelled by user")
                return AgentResult(success=False, output=(output or "") + "\n[Cancelled by user]", exit_code=-1)

            status = self._parse_status(output)
            self.publish_log(f"[BrowserTest] Overall result: {status.upper()}")

            return AgentResult(
                success=(status == "passed"),
                output=output,
                exit_code=exit_code,
            )

        except asyncio.TimeoutError:
            self.publish_log("[BrowserTest] Timed out after 15 minutes")
            return AgentResult(success=False, output="Browser tests timed out after 15 minutes", exit_code=1)
        except Exception as e:
            self.publish_log(f"[BrowserTest] Error: {e}")
            return AgentResult(success=False, output=str(e), exit_code=1)
        finally:
            try:
                os.unlink(config_path)
            except Exception:
                pass
            shutil.rmtree(test_work_dir, ignore_errors=True)

    async def _browser_options(self) -> tuple[bool, Optional[str], str]:
        """(headless, storage_state_path, test_instructions) for this run: the run's headless toggle,
        the project's saved login session and its test instructions.
        Defaults to (True, None, "") if the run can't be read."""
        try:
            import uuid
            from sqlalchemy import select
            from app.database import AsyncSessionLocal
            from app.models.pipeline_run import PipelineRun
            from app.models.project import Project
            from app.services.browser_session import usable_session

            async with AsyncSessionLocal() as db:
                row = (await db.execute(
                    select(PipelineRun.browser_headless, PipelineRun.project_id, Project.test_instructions)
                    .join(Project, Project.id == PipelineRun.project_id)
                    .where(PipelineRun.id == uuid.UUID(self.run_id))
                )).first()
            if not row:
                return True, None, ""
            return (
                bool(row.browser_headless),
                usable_session(str(row.project_id)),
                (row.test_instructions or "").strip(),
            )
        except Exception as exc:  # noqa: BLE001
            self.publish_log(f"[BrowserTest] Could not read browser settings ({exc}) — running headless")
            return True, None, ""

    @staticmethod
    def _context_block(test_instructions: str, logged_in: bool) -> str:
        parts = []
        if logged_in:
            parts.append(
                "Login: the browser starts with the project's saved login session, so you should already be "
                "signed in. Do not try to sign in with other accounts or guess credentials. If you still land on "
                "a login page, the saved session has expired: mark the affected scenarios FAILED with the result "
                "\"blocked — saved login expired, re-capture it in AutoDev\"."
            )
        else:
            parts.append(
                "Login: no saved login session is configured. Never guess or invent credentials. If a scenario "
                "needs a login you cannot complete from the test instructions below, mark it FAILED with the "
                "result \"blocked — needs a saved login in AutoDev\"."
            )
        if test_instructions:
            parts.append(
                "Project test instructions (written by the team — follow them; they override generic assumptions "
                "about accounts, test data and navigation):\n" + test_instructions
            )
        return "\n\n".join(parts) + "\n\n"

    def _build_prompt(
        self,
        port: int,
        task_title: str,
        task_description: str,
        scenarios: list[dict],
        test_instructions: str = "",
        logged_in: bool = False,
    ) -> str:
        scenario_lines = []
        for i, s in enumerate(scenarios, 1):
            scenario_lines.append(f"### Scenario {i}: {s.get('name', '')}")
            steps = _split_steps(s.get("steps", ""))
            if steps:
                scenario_lines.append(f"- Steps ({len(steps)}):")
                scenario_lines.extend(f"  {j}. {st}" for j, st in enumerate(steps, 1))
            if s.get("expected"):
                scenario_lines.append(f"- Expected: {s['expected']}")

        scenarios_text = "\n".join(scenario_lines) if scenario_lines else "No specific scenarios — do a general smoke test."

        return f"""You are a QA engineer. The app is running at http://localhost:{port}.

Task implemented: {task_title}
{task_description}

{self._context_block(test_instructions, logged_in)}Test scenarios:
{scenarios_text}

Use the Playwright browser tools to navigate to the app, interact with the UI, and verify each scenario.

Progress markers (REQUIRED — the team watches a live progress bar built from them). Each marker must be
on its own line, exactly as shown, written as you go (not at the end):
- `>>> START SCENARIO <n>` right before you begin scenario <n>
- `>>> STEP <i>/<total>` right after you finish step <i> of the current scenario (total = its step count)
- `>>> END SCENARIO <n>: PASSED` or `>>> END SCENARIO <n>: FAILED — <one-line reason>` as soon as that
  scenario is decided (for FAILED, say what went wrong: what you expected vs what you saw)
Run the scenarios in order, one at a time.

Output a markdown test report in exactly this format:

## Test Report

{chr(10).join(f'### Scenario: {s.get("name", f"Scenario {i+1}")}' + chr(10) + '- Status: PASSED / FAILED' + chr(10) + '- Steps performed: ...' + chr(10) + '- Result: ... (for FAILED: the exact reason — expected vs actual, error text, which step)' for i, s in enumerate(scenarios))}

## Summary
- Total: N  Passed: N  Failed: N
- Overall: PASSED / FAILED

Replace PASSED/FAILED with the actual results. Be thorough — test the real UI, not just that the page loads.
"""

    def _parse_status(self, output: str) -> str:
        """Extract 'passed' or 'failed' from the Overall line in the report."""
        # Primary: look for "Overall: PASSED/FAILED" line (may have markdown bold/italic)
        match = re.search(r"Overall[:\s*_]*\s*(PASSED|FAILED)", output, re.IGNORECASE)
        if match:
            return match.group(1).lower()
        # Secondary: look in a ## Summary section only
        summary_match = re.search(r"##\s*Summary.*", output, re.IGNORECASE | re.DOTALL)
        if summary_match:
            summary_text = summary_match.group(0)
            if re.search(r"\bFAILED\b", summary_text, re.IGNORECASE):
                return "failed"
            if re.search(r"\bPASSED\b", summary_text, re.IGNORECASE):
                return "passed"
        # Last resort: count scenario-level statuses
        passed = len(re.findall(r"[-*]\s*Status:\s*PASSED", output, re.IGNORECASE))
        failed = len(re.findall(r"[-*]\s*Status:\s*FAILED", output, re.IGNORECASE))
        if failed > 0:
            return "failed"
        if passed > 0:
            return "passed"
        return "failed"  # no result in the report (crash, empty output, cut off) — never report green
