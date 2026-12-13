"""Authentication for the unauthenticated-by-JWT inbound endpoints (/task-assign, webhooks).

Policy
------
* ``TASK_ASSIGN_SECRET`` set   -> caller must present it as header ``X-AutoDev-Token`` or ``?token=``.
* ``TASK_ASSIGN_SECRET`` unset -> *local-only mode*: only direct loopback callers are accepted;
  anything that arrived through a proxy/tunnel (forwarding headers) or from a remote address is
  rejected with a message explaining how to configure the secret.

This keeps the zero-config local development flow (curl from the same machine) working while making
it impossible to expose the API through ngrok/cloudflared and have strangers start pipelines
(which run Claude with ``--dangerously-skip-permissions``).
"""
import hmac
from fastapi import HTTPException, Request

from app.config import settings

FORWARDING_HEADERS = (
    "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded",
    "cf-connecting-ip", "true-client-ip", "x-original-forwarded-for",
)
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _presented_token(request: Request) -> str:
    return (
        request.headers.get("x-autodev-token")
        or request.query_params.get("token")
        or ""
    )


def is_local_request(request: Request) -> bool:
    if any(h in request.headers for h in FORWARDING_HEADERS):
        return False
    host = request.client.host if request.client else ""
    return host in LOOPBACK_HOSTS


def require_inbound_auth(request: Request) -> None:
    """Raise 401/403 unless the request is authorised under the policy above."""
    secret = settings.TASK_ASSIGN_SECRET
    if secret:
        if not hmac.compare_digest(_presented_token(request), secret):
            raise HTTPException(status_code=401, detail="Invalid or missing X-AutoDev-Token")
        return
    if not is_local_request(request):
        raise HTTPException(
            status_code=403,
            detail=(
                "This endpoint only accepts local requests until TASK_ASSIGN_SECRET is set in "
                "backend/.env. Set it and send it as the X-AutoDev-Token header (or ?token=)."
            ),
        )
