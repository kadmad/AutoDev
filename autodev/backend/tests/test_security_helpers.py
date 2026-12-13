"""Secrets handling: encryption at rest, log redaction, OAuth state, Zoho host allow-list."""
import pytest
from fastapi import HTTPException

from app.services.crypto import encrypt_secret, decrypt_secret
from app.services.redaction import redact
from app.services.oauth_state import make_oauth_state, verify_oauth_state
from app.services.zoho_service import valid_accounts_server, accounts_base


def test_encrypt_round_trip_and_prefix():
    enc = encrypt_secret("ghp_supersecrettoken1234567890")
    assert enc.startswith("enc:v1:") and "supersecret" not in enc
    assert decrypt_secret(enc) == "ghp_supersecrettoken1234567890"


def test_encrypt_is_idempotent_and_handles_empty():
    enc = encrypt_secret("abc")
    assert encrypt_secret(enc) == enc  # never double-encrypts
    assert encrypt_secret(None) is None
    assert encrypt_secret("") == ""


def test_legacy_plaintext_is_readable():
    assert decrypt_secret("plain-old-token") == "plain-old-token"
    assert decrypt_secret(None) is None


def test_undecryptable_value_returns_none():
    assert decrypt_secret("enc:v1:not-a-valid-fernet-token") is None


def test_redact_url_credentials_and_tokens():
    text = "fatal: unable to access 'https://oauth2:glpat-abcdefghij1234@gitlab.com/g/p.git/'"
    out = redact(text)
    assert "glpat-" not in out and "gitlab.com/g/p.git" in out
    assert "ghp_" not in redact("token ghp_abcdefghijklmnopqrstuvwxyz0123456789 leaked")
    assert redact("Authorization: Bearer abc.def.ghi") == "Authorization: Bearer ***"
    assert redact("push failed for sekrit-value-123", "sekrit-value-123") == "push failed for ***"
    assert redact(None) == ""


def test_oauth_state_binds_user_and_provider():
    state = make_oauth_state("user-1", "github")
    verify_oauth_state(state, "user-1", "github")  # ok
    for args in [(state, "user-2", "github"), (state, "user-1", "zoho"), (None, "user-1", "github"), ("garbage", "user-1", "github")]:
        with pytest.raises(HTTPException) as exc:
            verify_oauth_state(*args)
        assert exc.value.status_code == 400


def test_zoho_accounts_server_allow_list():
    assert valid_accounts_server("https://accounts.zoho.in/") == "https://accounts.zoho.in"
    assert valid_accounts_server("https://accounts.zoho.com.au") == "https://accounts.zoho.com.au"
    for bad in ["https://evil.example", "https://accounts.zoho.com.evil.io", "http://accounts.zoho.com", "", None]:
        assert valid_accounts_server(bad) is None


def test_accounts_base_derives_from_api_domain():
    class Cfg:
        api_domain = "https://www.zohoapis.eu"
    assert accounts_base(Cfg()) == "https://accounts.zoho.eu"
    assert accounts_base(override="https://evil.example") == accounts_base()
