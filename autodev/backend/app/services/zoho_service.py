import re
import httpx
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import ZohoConfig
from app.config import settings

ZOHO_API_BASE = "https://projectsapi.zoho.com/restapi"  # default (US/global)
# Zoho runs one accounts server per data centre. Only these hosts may ever receive the client secret.
_ACCOUNTS_HOST_RE = re.compile(r"^https://accounts\.zoho\.(com|eu|in|com\.au|jp|ca|sa|com\.cn)$")


def valid_accounts_server(url: Optional[str]) -> Optional[str]:
    """Return `url` (normalised) if it is a genuine Zoho accounts server, else None."""
    if not url:
        return None
    url = url.strip().rstrip("/")
    return url if _ACCOUNTS_HOST_RE.match(url) else None


def accounts_base(config=None, override: Optional[str] = None) -> str:
    """Accounts server to use: validated override -> derived from the config's api_domain -> settings."""
    ov = valid_accounts_server(override)
    if ov:
        return ov
    domain = getattr(config, "api_domain", None) if config is not None else None
    if domain:
        # api_domain looks like "https://www.zohoapis.in" -> https://accounts.zoho.in
        m = re.search(r"zohoapis\.([a-z.]+)$", domain.rstrip("/"))
        if m:
            derived = valid_accounts_server(f"https://accounts.zoho.{m.group(1)}")
            if derived:
                return derived
    return valid_accounts_server(settings.ZOHO_ACCOUNTS_URL) or "https://accounts.zoho.com"


def _projects_api_base(config) -> str:
    """Return the correct regional Zoho Projects API base for this config."""
    domain = getattr(config, "api_domain", None)
    if not domain:
        return ZOHO_API_BASE
    # api_domain looks like "https://www.zohoapis.in"
    # Projects API is  "https://projectsapi.zoho.in/restapi"
    try:
        tld = domain.rstrip("/").split("zohoapis.")[-1]  # "in", "eu", "com", etc.
        return f"https://projectsapi.zoho.{tld}/restapi"
    except Exception:
        return ZOHO_API_BASE


def get_zoho_auth_url(state: str = "") -> str:
    """Return the Zoho OAuth authorization URL (with the CSRF `state` when given)."""
    query = {
        "scope": "ZohoProjects.portals.READ,ZohoProjects.projects.READ,ZohoProjects.tasks.ALL,AaaServer.profile.READ",
        "client_id": settings.ZOHO_CLIENT_ID,
        "response_type": "code",
        "access_type": "offline",
        "redirect_uri": settings.ZOHO_REDIRECT_URI,
    }
    if state:
        query["state"] = state
    return f"{accounts_base()}/oauth/v2/auth?{urlencode(query)}"


async def exchange_code_for_tokens(code: str, accounts_server: Optional[str] = None) -> dict:
    """Exchange an authorization code for access + refresh tokens.

    `accounts_server` is the data-centre host Zoho reports on the redirect (`accounts-server`
    query param); it is only honoured if it is a genuine Zoho accounts host.
    """
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            f"{accounts_base(override=accounts_server)}/oauth/v2/token",
            data={
                "code": code,
                "client_id": settings.ZOHO_CLIENT_ID,
                "client_secret": settings.ZOHO_CLIENT_SECRET,
                "redirect_uri": settings.ZOHO_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        data = resp.json()

    if "error" in data:
        raise ValueError(f"Zoho token exchange error: {data['error']}")

    return data


async def refresh_zoho_token(config: ZohoConfig, db: AsyncSession) -> Optional[str]:
    """
    Refresh the access token if it's close to expiry.
    On failure, sets token_expired=True and returns None (caller must skip Zoho calls).
    """
    # Still valid (5-min buffer)
    if (
        config.access_token
        and config.token_expiry
        and config.token_expiry > datetime.utcnow() + timedelta(minutes=5)
        and not config.token_expired
    ):
        return config.access_token

    if not config.refresh_token:
        # No way to refresh — mark expired so the UI banner shows
        if db:
            await _mark_expired(config, db)
        return None

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"{accounts_base(config)}/oauth/v2/token",
                data={
                    "refresh_token": config.refresh_token,
                    "client_id": settings.ZOHO_CLIENT_ID,
                    "client_secret": settings.ZOHO_CLIENT_SECRET,
                    "grant_type": "refresh_token",
                },
            )
            data = resp.json()

        if "error" in data or "access_token" not in data:
            await _mark_expired(config, db)
            return None

        config.access_token = data["access_token"]
        config.token_expiry = datetime.utcnow() + timedelta(seconds=data.get("expires_in", 3600))
        config.token_expired = False
        await db.commit()
        return config.access_token

    except Exception:
        await _mark_expired(config, db)
        return None


async def _mark_expired(config: ZohoConfig, db: AsyncSession):
    config.token_expired = True
    config.access_token = None
    await db.commit()


async def fetch_zoho_userinfo(access_token: str, accounts_server: Optional[str] = None) -> dict:
    """
    Fetch the authenticated Zoho user's profile.
    Returns dict with at least 'Email' and 'ZUID' keys.
    """
    base = accounts_base(override=accounts_server)
    headers = {"Authorization": f"Zoho-oauthtoken {access_token}"}
    async with httpx.AsyncClient(timeout=10) as client:
        # /oauth/user/info needs the AaaServer.profile.READ scope; /oauth/v2/userinfo is the OIDC variant
        for path in ("/oauth/user/info", "/oauth/v2/userinfo"):
            try:
                resp = await client.get(f"{base}{path}", headers=headers)
            except httpx.HTTPError as exc:
                print(f"[Zoho] userinfo {path} request failed: {exc}", flush=True)
                continue
            if resp.is_success:
                data = resp.json()
                if data.get("Email") or data.get("email") or data.get("ZUID") or data.get("sub"):
                    return data
            print(f"[Zoho] userinfo {path} returned HTTP {resp.status_code} — no email/ZUID", flush=True)
    return {}


async def save_tokens(config: ZohoConfig, token_data: dict, db: AsyncSession):
    """Persist OAuth tokens returned from Zoho onto the ZohoConfig row."""
    config.access_token = token_data.get("access_token")
    config.refresh_token = token_data.get("refresh_token", config.refresh_token)
    config.token_expiry = datetime.utcnow() + timedelta(seconds=token_data.get("expires_in", 3600))
    config.token_expired = False
    if token_data.get("api_domain"):
        config.api_domain = token_data["api_domain"]
    await db.commit()


async def get_portals(token: str, api_domain: str = None) -> list[dict]:
    """Return list of portals the user has access to."""
    base = _projects_api_base(type("_", (), {"api_domain": api_domain})()) if api_domain else ZOHO_API_BASE
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{base}/portals/",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("portals", [])


async def get_projects_for_portal(token: str, portal_name: str, api_domain: str = None) -> list[dict]:
    """Return list of projects in the given portal."""
    base = _projects_api_base(type("_", (), {"api_domain": api_domain})()) if api_domain else ZOHO_API_BASE
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{base}/portal/{portal_name}/projects/",
            headers={"Authorization": f"Zoho-oauthtoken {token}"},
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("projects", [])


async def get_tasks(config: ZohoConfig, db: AsyncSession) -> list[dict]:
    """Get tasks assigned to user from Zoho Projects. Returns [] if token expired."""
    token = await refresh_zoho_token(config, db)
    if not token:
        return []

    url = f"{_projects_api_base(config)}/portal/{config.portal_name}/projects/{config.project_id}/tasks/"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                params={"owner": config.zoho_user_id} if config.zoho_user_id else {},
            )
            resp.raise_for_status()
            return resp.json().get("tasks", [])
    except Exception:
        return []


# percent_complete alone does NOT move a task from Open → In Progress in Zoho.
# Status changes require the custom_status id from the project's task layout.
PIPELINE_STAGE_TO_PERCENT = {
    "task_received": "10",
    "planning":      "10",
    "plan_review":   "20",
    "developing":    "70",
    "testing":       "80",
    "test_review":   "80",
    "creating_mr":   "90",
    "mr_open":       "90",
    "pr_open":       "90",
    "completed":     "100",
    "failed":        "10",
}
# Kept for older imports / callers
PIPELINE_STAGE_TO_ZOHO_STATUS = PIPELINE_STAGE_TO_PERCENT

# Preferred Zoho status *names* (case-insensitive) per pipeline stage.
# The first name that exists in the project's layout wins; then we fall back by type.
STAGE_STATUS_NAMES: dict[str, list[str]] = {
    "task_received": ["in progress", "in-progress", "wip", "working"],
    "planning":      ["in progress", "in-progress", "wip", "working"],
    "plan_review":   ["in progress", "in-progress", "under review", "review"],
    "developing":    ["in progress", "in-progress", "development", "coding", "wip"],
    "testing":       ["testing", "to be tested", "to-be-tested", "ready for test", "qa", "in test"],
    "test_review":   ["testing", "to be tested", "qa", "in test"],
    "creating_mr":   ["code review", "ready for review", "review", "in review", "peer review"],
    "mr_open":       ["code review", "ready for review", "review", "in review", "peer review"],
    "pr_open":       ["code review", "ready for review", "review", "in review", "peer review"],
    "completed":     ["closed", "completed", "done", "resolved"],
    "failed":        ["in progress", "in-progress", "open"],
}

# Short-lived cache: (portal, project_id) → list of status dicts
_STATUS_CACHE: dict[tuple[str, str], list[dict]] = {}


async def get_project_task_statuses(
    config: ZohoConfig,
    token: str,
    portal: str,
    project_id: str,
) -> list[dict]:
    """Statuses from GET …/tasklayouts — each: {id, name, type, is_start}."""
    key = (portal, project_id)
    if key in _STATUS_CACHE:
        return _STATUS_CACHE[key]

    url = f"{_projects_api_base(config)}/portal/{portal}/projects/{project_id}/tasklayouts"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, headers={"Authorization": f"Zoho-oauthtoken {token}"})
    if not resp.is_success:
        raise ValueError(f"Could not load Zoho task statuses ({resp.status_code}): {resp.text[:300]}")

    data = resp.json() if resp.content else {}
    raw = data.get("status_details") or data.get("statuses") or []
    # Some portals nest layouts: take the first layout's status_details
    if not raw and isinstance(data.get("layouts"), list) and data["layouts"]:
        raw = data["layouts"][0].get("status_details") or []
    statuses = []
    for s in raw:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        statuses.append({
            "id": str(s["id"]),
            "name": str(s.get("name") or ""),
            "type": str(s.get("type") or "").lower(),  # open | closed
            "is_start": bool(s.get("is_start")),
        })
    if not statuses:
        raise ValueError("Zoho returned no task statuses for this project")
    _STATUS_CACHE[key] = statuses
    return statuses


def pick_status_for_stage(statuses: list[dict], stage: str) -> dict:
    """Choose the best matching Zoho status for a pipeline stage."""
    wanted = STAGE_STATUS_NAMES.get(stage, ["in progress"])
    by_name = {s["name"].strip().lower(): s for s in statuses if s.get("name")}

    for name in wanted:
        if name in by_name:
            return by_name[name]

    # Fuzzy: preferred name is a substring of a layout status (or vice versa)
    for name in wanted:
        for s in statuses:
            n = s["name"].strip().lower()
            if name in n or n in name:
                return s

    if stage == "completed":
        closed = [s for s in statuses if s["type"] == "closed"]
        if closed:
            return next((s for s in closed if s["name"].lower() == "closed"), closed[0])

    # Active work: first open status that is not the start ("Open") status → typically "In Progress"
    open_statuses = [s for s in statuses if s["type"] == "open"]
    not_start = [s for s in open_statuses if not s["is_start"]]
    if not_start:
        return not_start[0]
    if open_statuses:
        return open_statuses[0]
    return statuses[0]


async def update_task_status(
    config: ZohoConfig,
    task_id: str,
    status_name: str,
    comment: Optional[str] = None,
    db: AsyncSession = None,
    portal_name: Optional[str] = None,
    project_id: Optional[str] = None,
    pipeline_stage: Optional[str] = None,
) -> str | bool:
    """
    Update a Zoho task's custom status (+ percent complete).

    `status_name` is treated as percent_complete for backward compatibility when
    `pipeline_stage` is omitted. Prefer passing `pipeline_stage` so we resolve the
    real "In Progress" / "Closed" etc. status id from the project's layout.

    Returns the confirmed status name string on success, or False if the token expired.
    """
    portal = portal_name or config.portal_name
    pid = project_id or config.project_id

    if portal in ("", "pending", None) or pid in ("", "pending", None):
        raise ValueError(
            f"Zoho not configured: portal_name={portal!r}, "
            f"project_id={pid!r}. "
            "Link a Zoho project on the AutoDev project (or set portal/project in Settings)."
        )

    if not task_id.isdigit():
        raise ValueError(
            f"task_id {task_id!r} is not a numeric ID. "
            "Zoho's REST API requires the numeric long ID (Task.ID_LONG). "
            "Check your webhook URL: use task_id=${Task.ID_LONG}, not Task.TASKID."
        )

    token = await refresh_zoho_token(config, db)
    if not token:
        return False  # Token expired — skip silently, pipeline continues

    percent = str(status_name)
    if pipeline_stage:
        percent = PIPELINE_STAGE_TO_PERCENT.get(pipeline_stage, percent)

    payload: dict = {"percent_complete": percent}

    resolved_name = None
    if pipeline_stage:
        statuses = await get_project_task_statuses(config, token, portal, pid)
        chosen = pick_status_for_stage(statuses, pipeline_stage)
        payload["custom_status"] = chosen["id"]
        resolved_name = chosen["name"]

    url = f"{_projects_api_base(config)}/portal/{portal}/projects/{pid}/tasks/{task_id}/"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                data=payload,
            )
            if not resp.is_success:
                raise ValueError(
                    f"Zoho API {resp.status_code} for task {task_id}: {resp.text[:500]}"
                )
            confirmed_status = resolved_name or percent
            try:
                body = resp.json()
                confirmed_status = (
                    body.get("tasks", [{}])[0].get("status", {}).get("name")
                    or body.get("task", {}).get("status", {}).get("name")
                    or confirmed_status
                )
            except Exception:
                pass
            if comment:
                await client.post(
                    f"{url}comments/",
                    headers={"Authorization": f"Zoho-oauthtoken {token}"},
                    data={"content": comment},
                )
        return confirmed_status
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Zoho request failed: {e}") from e


async def mark_task_in_progress(
    db: AsyncSession,
    *,
    user_id,
    zoho_task_id: str | None,
    portal_name: str | None = None,
    project_id: str | None = None,
    comment: str | None = None,
) -> str | None:
    """Set the Zoho task to In Progress as soon as AutoDev starts working on it.

    Returns the confirmed status name, or None when there is no task / Zoho / token.
    Raises ValueError when Zoho rejects the update.
    """
    if not zoho_task_id:
        return None
    from sqlalchemy import select
    from app.models.user import ZohoConfig

    config = (await db.execute(
        select(ZohoConfig).where(ZohoConfig.user_id == user_id)
    )).scalar_one_or_none()
    if not config:
        return None

    # Only use per-project overrides when BOTH are set (same rule as the orchestrator)
    portal = portal_name if (portal_name and project_id) else None
    pid = project_id if (portal_name and project_id) else None

    result = await update_task_status(
        config=config,
        task_id=str(zoho_task_id),
        status_name="10",
        comment=comment or "AutoDev started working on this task.",
        db=db,
        portal_name=portal,
        project_id=pid,
        pipeline_stage="task_received",  # resolves to In Progress via layout
    )
    return result if isinstance(result, str) else None


async def post_zoho_comment(
    config: ZohoConfig,
    task_id: str,
    comment: str,
    db: AsyncSession = None,
    portal_name: Optional[str] = None,
    project_id: Optional[str] = None,
) -> bool:
    """Post a comment on a Zoho task without changing its status."""
    portal = portal_name or config.portal_name
    pid = project_id or config.project_id
    if not portal or not pid or not task_id or not task_id.isdigit():
        return False

    token = await refresh_zoho_token(config, db)
    if not token:
        return False

    url = f"{_projects_api_base(config)}/portal/{portal}/projects/{pid}/tasks/{task_id}/comments/"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Zoho-oauthtoken {token}"},
                data={"content": comment},
            )
            return resp.is_success
    except Exception:
        return False


# ─── Importing existing tasks ────────────────────────────────────────────────

_CLOSED_WORDS = ("closed", "complete", "completed", "done", "resolved", "cancelled", "canceled")


class ZohoImportError(Exception):
    """Raised with a user-presentable message when tasks cannot be fetched."""


def parse_project_url(url: str) -> dict:
    """Extract {portal, project_id} from a Zoho Projects project (or task) URL.

    Understands:
      https://projects.zoho.in/portal/acme#zp/projects/1234567890
      https://projects.zoho.com/portal/acme#zp/projects/123/tasks/456
      https://projects.zoho.com/portal/acme#taskdetail/<portalid>/<projectid>/<taskid>
      https://projects.zoho.com/portal/acme#dashboard/1234567890
      https://projects.zoho.com/portal/acme/projects/1234567890
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Paste a Zoho project URL")
    portal = project_id = None
    m = re.search(r"/portal/([^/#?]+)", url)
    if m:
        portal = m.group(1)
    for pat in (
        r"taskdetail/\d+/(\d+)/\d+",
        r"#zp/projects/(\d+)",
        r"#dashboard/(\d+)",
        r"/projects/(\d+)",
        r"#projects/(\d+)",
    ):
        m = re.search(pat, url)
        if m:
            project_id = m.group(1)
            break
    if not portal or not project_id:
        raise ValueError(
            "Could not find a portal and project id in that URL. "
            "Open the project in Zoho Projects and copy the address bar URL "
            "(e.g. https://projects.zoho.com/portal/acme#zp/projects/1234567890)."
        )
    return {"portal": portal, "project_id": project_id}


async def verify_project_access(
    config: ZohoConfig,
    db: AsyncSession,
    portal: str,
    project_id: str,
) -> dict:
    """Confirm the connected Zoho user can access this portal/project.

    Returns {"portal", "project_id", "project_name"}.
    Raises ZohoImportError with a user-facing message when they cannot.
    """
    token = await refresh_zoho_token(config, db)
    if not token:
        raise ZohoImportError("Zoho connection expired — reconnect Zoho in Settings, then try again.")

    # 1. Portal must be one the user can see
    try:
        portals = await get_portals(token, api_domain=config.api_domain)
    except httpx.HTTPError as exc:
        raise ZohoImportError(f"Could not reach Zoho: {exc}")
    except Exception as exc:
        raise ZohoImportError(f"Could not list Zoho portals: {exc}")

    portal_names = {
        str(p.get("name") or "").lower()
        for p in portals
        if p.get("name")
    }
    portal_ids = {str(p.get("id") or "") for p in portals if p.get("id")}
    portal_ok = portal.lower() in portal_names or portal in portal_ids
    if not portal_ok:
        raise ZohoImportError(
            f"Portal '{portal}' is not in your Zoho account. "
            "Open the project while signed in as the same Zoho user connected in Settings."
        )

    # 2. Project must be readable with this token
    base = _projects_api_base(config)
    url = f"{base}/portal/{portal}/projects/{project_id}/"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, headers={"Authorization": f"Zoho-oauthtoken {token}"})
    except httpx.HTTPError as exc:
        raise ZohoImportError(f"Could not reach Zoho: {exc}")

    if resp.status_code in (401, 403):
        raise ZohoImportError(
            "You do not have access to that Zoho project with the connected account. "
            "Ask for access, or reconnect Zoho as a user who can open it."
        )
    if resp.status_code == 404:
        raise ZohoImportError(
            f"Zoho could not find project {project_id} in portal '{portal}'. "
            "Check the URL, or confirm the project still exists."
        )
    if not resp.is_success:
        raise ZohoImportError(f"Zoho returned {resp.status_code}: {resp.text[:200]}")

    data = resp.json() if resp.content else {}
    projects = data.get("projects") or []
    name = None
    if projects and isinstance(projects[0], dict):
        name = projects[0].get("name")
    elif isinstance(data.get("project"), dict):
        name = data["project"].get("name")

    # 3. Extra check: project must also appear in the portal's project list for this user
    # (guards against odd 200s / wrong portal aliases)
    try:
        listed = await get_projects_for_portal(token, portal, api_domain=config.api_domain)
        ids = {str(p.get("id_string") or p.get("id") or "") for p in listed}
        if ids and project_id not in ids:
            raise ZohoImportError(
                f"Project {project_id} is not among the projects you can open in portal '{portal}'."
            )
        if not name:
            for p in listed:
                if str(p.get("id_string") or p.get("id") or "") == project_id:
                    name = p.get("name")
                    break
    except ZohoImportError:
        raise
    except Exception:
        pass  # list endpoint failed — the direct GET already succeeded, so access is OK

    return {"portal": portal, "project_id": project_id, "project_name": name}

def parse_task_url(url: str) -> dict:
    """Extract {portal, project_id, task_id} from a Zoho Projects task URL.

    Understands the common shapes:
      https://projects.zoho.com/portal/acme#zp/task-detail/2649374000000092586
      https://projects.zoho.in/portal/acme#zp/projects/123/tasks/456
      https://projects.zoho.com/portal/acme#taskdetail/<portalid>/<projectid>/<taskid>
      https://projects.zoho.com/portal/acme#tasks/<taskid>
    A bare numeric id is accepted as the task id.
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Paste a Zoho task URL")
    if url.isdigit():
        return {"portal": None, "project_id": None, "task_id": url}
    out: dict = {"portal": None, "project_id": None, "task_id": None}
    m = re.search(r"/portal/([^/#?]+)", url)
    if m:
        out["portal"] = m.group(1)

    # Newer UI: #zp/task-detail/<taskId>  (hyphenated; task id only)
    m = re.search(r"#(?:zp/)?task-detail/(\d+)", url, re.IGNORECASE)
    if m:
        out["task_id"] = m.group(1)
        return out

    # Older: #taskdetail/<portalId>/<projectId>/<taskId>
    m = re.search(r"taskdetail/(\d+)/(\d+)/(\d+)", url, re.IGNORECASE)
    if m:
        out["project_id"], out["task_id"] = m.group(2), m.group(3)
        return out

    m = re.search(r"projects/(\d+)/tasks/(\d+)", url)
    if m:
        out["project_id"], out["task_id"] = m.group(1), m.group(2)
        return out

    # #zp/tasks/<id> or .../tasks/<id>
    m = re.search(r"(?:#zp/)?tasks?/(\d{6,})", url, re.IGNORECASE)
    if m:
        out["task_id"] = m.group(1)
        return out

    raise ValueError(
        "Could not find a task id in that URL. Open the task in Zoho Projects and copy the address bar URL."
    )


def _owner_entries(task: dict) -> list[dict]:
    owners = (task.get("details") or {}).get("owners") or task.get("owners") or []
    if isinstance(owners, dict):
        owners = owners.get("users") or []
    return [o for o in owners if isinstance(o, dict)]


def task_assigned_to(task: dict, zoho_user_id: Optional[str], zoho_email: Optional[str]) -> Optional[bool]:
    """True/False if the task is/isn't assigned to this user; None when it cannot be determined."""
    if not zoho_user_id and not zoho_email:
        return None
    owners = _owner_entries(task)
    if not owners:
        return None
    ids = {str(zoho_user_id)} if zoho_user_id else set()
    email = (zoho_email or "").lower()
    for o in owners:
        if ids & {str(o.get(k)) for k in ("id", "zpuid", "zuid", "id_string") if o.get(k)}:
            return True
        if email and str(o.get("email", "")).lower() == email:
            return True
    return False


def task_status_name(task: dict) -> str:
    status = task.get("status") or {}
    if isinstance(status, dict):
        return str(status.get("name") or status.get("type") or "").strip()
    return str(status).strip()


def parse_status_filter(raw: Optional[str]) -> list[str]:
    """Comma-separated status names → normalised list. Empty / blank → [] (no filter)."""
    if not raw or not str(raw).strip():
        return []
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def task_matches_statuses(task: dict, wanted: list[str]) -> bool:
    """Case-insensitive match on Zoho status name. Empty wanted = allow all."""
    if not wanted:
        return True
    name = task_status_name(task).lower()
    if not name:
        return False
    return any(name == w.lower() for w in wanted)


def task_is_open(task: dict) -> bool:
    status = task.get("status") or {}
    if isinstance(status, dict):
        label = f"{status.get('type', '')} {status.get('name', '')}".lower()
    else:
        label = str(status).lower()
    if any(w in label for w in _CLOSED_WORDS):
        return False
    if task.get("completed") in (True, "true"):
        return False
    try:
        if int(float(str(task.get("percent_complete", 0) or 0))) >= 100:
            return False
    except ValueError:
        pass
    return True


def normalize_task(task: dict) -> dict:
    """The fields AutoDev stores / shows for a Zoho task."""
    def _s(v):
        return "" if v is None else str(v)
    status = task.get("status") or {}
    return {
        "task_id": _s(task.get("id_string") or task.get("id")),
        "task_number": _s(task.get("key") or task.get("task_no")),
        "title": _s(task.get("name") or task.get("title")),
        "description": _s(task.get("description")),
        "status": _s(status.get("name") if isinstance(status, dict) else status),
        "priority": _s(task.get("priority")),
        "url": _s((task.get("link") or {}).get("self", {}).get("url") if isinstance(task.get("link"), dict) else ""),
    }


def _resolve_scope(config, portal: Optional[str], project_id: Optional[str]) -> tuple[str, str]:
    p = portal or getattr(config, "portal_name", None)
    pid = project_id or getattr(config, "project_id", None)
    if p in (None, "", "pending") or pid in (None, "", "pending"):
        raise ZohoImportError(
            "This project has no Zoho portal / project selected. Set them on the project, then try again."
        )
    return p, pid


async def fetch_open_tasks(
    config: ZohoConfig,
    db: AsyncSession,
    portal: Optional[str] = None,
    project_id: Optional[str] = None,
    max_pages: int = 5,
    status_filter: Optional[str] = None,
) -> tuple[list[dict], list[str]]:
    """Zoho tasks assigned to the connected user as owner.

    Same idea as the webhook's email ownership check: only *your* tasks.
    - status_filter empty → all non-closed (Open, In Progress, …)
    - status_filter set   → only those comma-separated status names (case-insensitive)
    Unassigned / other owners are skipped.

    Returns (normalised tasks, warnings). Raises ZohoImportError with a readable message on failure.
    """
    portal, project_id = _resolve_scope(config, portal, project_id)
    token = await refresh_zoho_token(config, db)
    if not token:
        raise ZohoImportError("Zoho connection expired — reconnect Zoho in Settings and try again.")

    zoho_uid = getattr(config, "zoho_user_id", None) or None
    zoho_email = getattr(config, "zoho_email", None) or None
    if not zoho_uid and not zoho_email:
        raise ZohoImportError(
            "Zoho account has no user id/email on file — reconnect Zoho in Settings so AutoDev "
            "can import only tasks assigned to you."
        )

    wanted = parse_status_filter(status_filter)
    base = f"{_projects_api_base(config)}/portal/{portal}/projects/{project_id}/tasks/"
    warnings: list[str] = []
    found: list[dict] = []
    skipped_other = 0
    skipped_unknown = 0
    skipped_status = 0
    range_ = 100
    # Prefer Zoho's owner filter (same as get_tasks / webhook intent); still verify client-side.
    list_params: dict = {"range": range_}
    if zoho_uid:
        list_params["owner"] = zoho_uid
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            for page in range(max_pages):
                params = {**list_params, "index": page * range_ + 1}
                resp = await client.get(
                    base,
                    headers={"Authorization": f"Zoho-oauthtoken {token}"},
                    params=params,
                )
                if resp.status_code == 204:  # no content
                    break
                if not resp.is_success:
                    raise ZohoImportError(f"Zoho returned {resp.status_code}: {resp.text[:200]}")
                tasks = resp.json().get("tasks", [])
                for t in tasks:
                    if wanted:
                        # Explicit status list: match names only (still skip completed/100%)
                        if t.get("completed") in (True, "true"):
                            continue
                        try:
                            if int(float(str(t.get("percent_complete", 0) or 0))) >= 100:
                                continue
                        except ValueError:
                            pass
                        if not task_matches_statuses(t, wanted):
                            skipped_status += 1
                            continue
                    elif not task_is_open(t):
                        continue
                    mine = task_assigned_to(t, zoho_uid, zoho_email)
                    if mine is True:
                        found.append(normalize_task(t))
                    elif mine is False:
                        skipped_other += 1
                    else:
                        # No owners on the payload — do not import (stricter than before)
                        skipped_unknown += 1
                if len(tasks) < range_:
                    break
    except httpx.HTTPError as exc:
        raise ZohoImportError(f"Could not reach Zoho: {exc}")
    if wanted:
        warnings.append(
            f"Status filter: {', '.join(wanted)} "
            f"({skipped_status} task(s) skipped for other statuses)."
        )
    if skipped_unknown:
        warnings.append(
            f"Skipped {skipped_unknown} open task(s) with no owner listed in Zoho "
            f"(only tasks assigned to you are imported)."
        )
    if skipped_other and not zoho_uid:
        warnings.append(
            f"Skipped {skipped_other} open task(s) assigned to someone else."
        )
    return [t for t in found if t["task_id"]], warnings


async def fetch_task(
    config: ZohoConfig,
    db: AsyncSession,
    task_id: str,
    portal: Optional[str] = None,
    project_id: Optional[str] = None,
) -> dict:
    """Fetch a single task by id (normalised). Raises ZohoImportError when not found/unreachable."""
    portal, project_id = _resolve_scope(config, portal, project_id)
    token = await refresh_zoho_token(config, db)
    if not token:
        raise ZohoImportError("Zoho connection expired — reconnect Zoho in Settings and try again.")
    url = f"{_projects_api_base(config)}/portal/{portal}/projects/{project_id}/tasks/{task_id}/"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url, headers={"Authorization": f"Zoho-oauthtoken {token}"})
    except httpx.HTTPError as exc:
        raise ZohoImportError(f"Could not reach Zoho: {exc}")
    if resp.status_code in (404, 400):
        raise ZohoImportError("Zoho could not find that task — check the URL and that it belongs to this project.")
    if not resp.is_success:
        raise ZohoImportError(f"Zoho returned {resp.status_code}: {resp.text[:200]}")
    tasks = resp.json().get("tasks", [])
    if not tasks:
        raise ZohoImportError("Zoho returned no task for that URL.")
    return normalize_task(tasks[0])
