"""Scrub credentials from text before it is logged, streamed to the UI or stored."""
import re

# https://<user>:<token>@host  /  https://<token>@host
_URL_CREDS = re.compile(r"(https?://)[^/\s@:]+(?::[^/\s@]*)?@", re.IGNORECASE)
# GitHub / GitLab token shapes
_TOKEN_PATTERNS = [
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{10,}\b"),
]
_BEARER = re.compile(r"(Authorization:\s*(?:Bearer|token|Zoho-oauthtoken)\s+)\S+", re.IGNORECASE)


def redact(text: str | None, *secrets: str | None) -> str:
    """Return `text` with URL credentials, well-known token formats and any `secrets` masked."""
    if not text:
        return text or ""
    out = text
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, "***")
    out = _URL_CREDS.sub(r"\1***@", out)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub("***", out)
    out = _BEARER.sub(r"\1***", out)
    return out
