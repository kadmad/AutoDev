"""
Symmetric encryption for secrets stored in the database (OAuth / API tokens).

The Fernet key is derived from settings.ENCRYPTION_KEY (any string works — it is hashed with
SHA-256 and base64-encoded), so rotating that value makes previously encrypted data unreadable.
Values are stored as  "enc:v1:<fernet token>".  Anything without that prefix is treated as legacy
plaintext and returned unchanged, so existing rows keep working and are re-encrypted on next write.
"""
import base64
import hashlib
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    digest = hashlib.sha256(settings.ENCRYPTION_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if value.startswith(_PREFIX):  # already encrypted — never double-encrypt
        return value
    return _PREFIX + _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str | None) -> str | None:
    if value is None or not value.startswith(_PREFIX):
        return value  # None / legacy plaintext
    try:
        return _fernet().decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken:
        logger.error("Could not decrypt a stored secret — was ENCRYPTION_KEY changed? Reconnect the integration.")
        return None
