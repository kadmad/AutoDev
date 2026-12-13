"""Signed, short-lived OAuth `state` values (CSRF protection for the GitHub/Zoho callbacks).

The state is a JWT signed with SECRET_KEY, bound to the user who started the flow and to the
provider, and valid for 10 minutes. The callback endpoint rejects a missing, expired, forged or
cross-user/cross-provider state, so an attacker cannot make a victim's account link the
attacker's GitHub/Zoho authorization (login-CSRF).
"""
from datetime import datetime, timedelta

from fastapi import HTTPException
from jose import JWTError, jwt

from app.config import settings

STATE_TTL_MINUTES = 10


def make_oauth_state(user_id, provider: str) -> str:
    payload = {
        "sub": str(user_id),
        "purpose": f"oauth:{provider}",
        "exp": datetime.utcnow() + timedelta(minutes=STATE_TTL_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def verify_oauth_state(state: str | None, user_id, provider: str) -> None:
    """Raise HTTP 400 unless `state` is a valid state issued to this user for this provider."""
    if not state:
        raise HTTPException(status_code=400, detail="Missing OAuth state — restart the connection flow")
    try:
        payload = jwt.decode(state, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state — restart the connection flow")
    if payload.get("purpose") != f"oauth:{provider}" or payload.get("sub") != str(user_id):
        raise HTTPException(status_code=400, detail="OAuth state does not match this session")
