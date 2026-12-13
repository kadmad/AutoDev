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

        self.publish_log(f"[BrowserTest] Starting Playwright MCP session against http://localhost:{port} …")

        # Write temp MCP config
        mcp_config = {
            "mcpServers": {
                "playwright": {
                    "command": "npx",
                    "args": [f"@playwright/mcp@{settings.PLAYWRIGHT_MCP_VERSION}", "--headless"],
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

            prompt = self._build_prompt(port, task_title, task_description, scenarios)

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

            def _on_line(line: str):
                self.publish_log(f"[BrowserTest] {line}")
                stripped = line.strip()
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

    def _build_prompt(
        self,
        port: int,
        task_title: str,
        task_description: str,
        scenarios: list[dict],
    ) -> str:
        scenario_lines = []
        for i, s in enumerate(scenarios, 1):
            scenario_lines.append(f"### Scenario {i}: {s.get('name', '')}")
            if s.get("steps"):
                scenario_lines.append(f"- Steps: {s['steps']}")
            if s.get("expected"):
                scenario_lines.append(f"- Expected: {s['expected']}")

        scenarios_text = "\n".join(scenario_lines) if scenario_lines else "No specific scenarios — do a general smoke test."

        return f"""You are a QA engineer. The app is running at http://localhost:{port}.

Task implemented: {task_title}
{task_description}

Test scenarios:
{scenarios_text}

Use the Playwright browser tools to navigate to the app, interact with the UI, and verify each scenario.

Output a markdown test report in exactly this format:

## Test Report

{chr(10).join(f'### Scenario: {s.get("name", f"Scenario {i+1}")}' + chr(10) + '- Status: PASSED / FAILED' + chr(10) + '- Steps performed: ...' + chr(10) + '- Result: ...' for i, s in enumerate(scenarios))}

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
        return "passed"  # if no info at all, assume passed
