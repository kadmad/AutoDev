from typing import Optional
from app.agents.base import BaseAgent, AgentResult
from app.services.claude_service import run_claude


class MonolithicDeveloperAgent(BaseAgent):
    agent_type = "monolithic_dev"

    async def run(
        self,
        project_dir: str,
        task_title: str,
        approved_plan: str,
        tech_stack: str = "",
        task_number: str = "",
        resume_session_id: Optional[str] = None,
        workspace_repos: Optional[list[dict]] = None,
        db=None,
    ) -> AgentResult:
        if db:
            await self._create_agent_run(db)

        if resume_session_id:
            self.publish_log(f"[MonolithicDev] Resuming session {resume_session_id} for: {task_title}")
        else:
            self.publish_log(f"[MonolithicDev] Starting implementation for: {task_title}")

        if workspace_repos:
            repo_lines = "\n".join(f"- `{r['name']}/` — {r['worktree_path']}" for r in workspace_repos)
            layout = f"""Implement the following plan across SEVERAL independent git repositories.
Each repository is checked out as its own directory (a git worktree already on its feature branch):
{repo_lines}

Plan file paths are written as `<repo-name>/<path inside repo>` — apply each change inside the matching
directory above. Only touch the repositories the plan lists; keep cross-repository contracts (API
shapes, shared package versions, event payloads) consistent. Each directory is a separate repo, so run
repo-specific commands (install, build, lint) from inside that repo's directory."""
            add_dirs = [r["worktree_path"] for r in workspace_repos]
        else:
            layout = """Implement the following plan in this codebase.
This is a monolithic project — backend and frontend live in the same directory."""
            add_dirs = None

        prompt = f"""{layout}

TASK: {task_title}
{f'TECH STACK: {tech_stack}' if tech_stack else ''}

APPROVED IMPLEMENTATION PLAN:
{approved_plan}

Instructions:
- Implement ALL changes described in the plan — backend, frontend, templates, static files,
  HTML files, CSS, JavaScript, config files, and anything else specified.
- Create every file mentioned in the plan at the exact path specified (inside the right repository).
- Follow existing code conventions and patterns in the codebase.
- Write clean, production-ready code.
- IMPORTANT: Do NOT run git commit, git add, or git push. Leave all changes as uncommitted
  working directory changes. Committing will be handled separately after test review.

Start implementing now."""

        output_lines = []

        async def on_line(line: str):
            self.publish_log(line)
            output_lines.append(line)

        full_output, exit_code, session_id = await run_claude(
            cwd=project_dir,
            prompt=prompt,
            stream_callback=on_line,
            resume_session_id=resume_session_id,
            run_id=self.run_id,
            add_dirs=add_dirs,
        )

        if exit_code != 0:
            error = f"MonolithicDev exited with code {exit_code}"
            self.publish_log(f"[MonolithicDev] ERROR: {error}")
            if db:
                await self._record_agent_run(db, "failed", full_output, error, exit_code, session_id=session_id)
            return AgentResult(success=False, output=full_output, error=error, exit_code=exit_code, session_id=session_id)

        self.publish_log("[MonolithicDev] Implementation complete")
        if db:
            await self._record_agent_run(db, "completed", full_output, exit_code=exit_code, session_id=session_id)

        return AgentResult(success=True, output=full_output, exit_code=exit_code, session_id=session_id)
