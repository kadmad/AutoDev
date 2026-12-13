import re
from typing import Optional
from app.agents.base import BaseAgent, AgentResult
from app.services.claude_service import run_claude


class PlannerAgent(BaseAgent):
    agent_type = "planner"

    async def run(
        self,
        project_dir: str,
        frontend_tech: str,
        backend_tech: str,
        task_title: str,
        task_description: str,
        previous_feedback: str = "",
        resume_session_id: Optional[str] = None,
        workspace_repos: Optional[list[dict]] = None,
        test_instructions: str = "",
        db=None,
    ) -> AgentResult:
        if db:
            await self._create_agent_run(db)

        if resume_session_id:
            self.publish_log(f"[Planner] Resuming session {resume_session_id} for: {task_title}")
        else:
            self.publish_log(f"[Planner] Starting planning for: {task_title}")

        feedback_section = ""
        if previous_feedback:
            feedback_section = f"\n\nPREVIOUS FEEDBACK TO INCORPORATE:\n{previous_feedback}"

        test_context_section = ""
        if (test_instructions or "").strip():
            test_context_section = (
                "\n\nPROJECT TEST INSTRUCTIONS (written by the team — use the accounts, test data and navigation "
                "described here when writing test scenarios; name concrete pages/records instead of generic ones, "
                "and put anything the instructions say a browser cannot verify under Manual Test Scenarios):\n"
                + test_instructions.strip()
            )

        workspace_section = ""
        add_dirs = None
        if workspace_repos:
            repo_lines = "\n".join(
                f"- **{r['name']}** — {r['path']}" + (f" (remote: {r['repo_full_name']})" if r.get("repo_full_name") else "")
                for r in workspace_repos
            )
            workspace_section = f"""

MULTI-REPOSITORY WORKSPACE:
This task lives in a workspace made of several independent git repositories (microservices / packages).
The repositories are:
{repo_lines}

Explore only the repositories that are relevant. In your plan, REFER TO EVERY FILE as `<repo-name>/<path inside repo>`.
Start the plan with a section titled exactly "## Affected Repositories" that lists, one per line as
`- <repo-name> — <why it changes>`, ONLY the repositories that must be modified (use the exact names above).
Do not list a repository that does not need changes. Where one repository calls another (APIs, shared
packages, events), state the contract and the order in which the repositories must be changed."""
            add_dirs = [r["path"] for r in workspace_repos]

        prompt = f"""You are planning implementation for a software task.

TASK TITLE: {task_title}
TASK DESCRIPTION: {task_description}

TECH STACK:
- Frontend: {frontend_tech}
- Backend: {backend_tech}
{workspace_section}{test_context_section}{feedback_section}

Analyze the codebase and generate a detailed implementation plan including:

1. **Backend Changes**
   - New/modified files
   - API endpoints to add/change
   - Database model changes
   - Business logic

2. **Frontend Changes**
   - New/modified components or pages
   - API integration points
   - State management changes

3. **Playwright Test Scenarios** (Automated via browser)
   For features that can be verified through browser automation: UI interactions, form submissions,
   navigation flows, visible API responses, CRUD operations in the UI, etc.
   List 3–5 scenarios. Use this EXACT format for EACH:

   **Playwright Scenario: [Short descriptive name]**
   Steps: [Step 1] → [Step 2] → [Step 3]
   Expected: [What should appear or happen in the browser]

4. **Manual Test Scenarios** (Human judgment required)
   ONLY for things that CANNOT be automated: visual/design review, external email/SMS verification,
   complex multi-system business rules, or environment-specific checks.
   List 1–3 scenarios (fewer is fine — only include what truly needs a human).
   Use this EXACT format for EACH:

   **Scenario: [Short descriptive name]**
   Steps: [Step 1] → [Step 2] → [Step 3]
   Expected: [What the tester should see or verify]

5. **API Test Scenarios** (Automated curl + MongoDB verification)
   Include this section ONLY if: (a) there are new or modified API endpoints AND (b) the project uses MongoDB.
   If the project does NOT use MongoDB, omit this section entirely.
   List one scenario per new/changed endpoint. The pipeline will run these automatically with curl
   then verify the result in MongoDB using mongosh.
   Use this EXACT format for EACH — all fields are required:

   **API Scenario: [METHOD] [path] — [Short name]**
   Method: [GET|POST|PUT|PATCH|DELETE]
   Path: [/api/path]
   Body: [JSON body string, or "none" for GET/DELETE with no body]
   Expected Status: [e.g. 201]
   DB Database: [mongodb database name from the project config]
   DB Collection: [collection name]
   DB Query: [JSON filter to find the affected document, e.g. {{"email":"test@example.com"}}, or "skip" to skip DB check]
   DB Expected Fields: [JSON key-value pairs that must be present in the document, e.g. {{"status":"active"}}, or "skip"]

6. **Implementation Order**
   - Step-by-step sequence

Output as structured markdown with clear headings. Be specific about file paths and function names."""

        output_lines = []

        async def on_line(line: str):
            self.publish_log(line)
            output_lines.append(line)

        full_output, exit_code, session_id = await run_claude(
            cwd=project_dir,
            prompt=prompt,
            plan_mode=True,
            stream_callback=on_line,
            resume_session_id=resume_session_id,
            run_id=self.run_id,
            add_dirs=add_dirs,
        )

        if exit_code != 0:
            error = f"Planner exited with code {exit_code}"
            self.publish_log(f"[Planner] ERROR: {error}")
            if db:
                await self._record_agent_run(db, "failed", full_output, error, exit_code, session_id=session_id)
            return AgentResult(success=False, output=full_output, error=error, exit_code=exit_code, session_id=session_id)

        self.publish_log(f"[Planner] Planning complete ({len(output_lines)} lines)")
        if db:
            await self._record_agent_run(db, "completed", full_output, exit_code=exit_code, session_id=session_id)

        return AgentResult(success=True, output=full_output, exit_code=exit_code, session_id=session_id)
