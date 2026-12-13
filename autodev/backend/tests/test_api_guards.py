"""HTTP-level behaviour that does not need a database: route order, inbound-auth guard, WS auth."""
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.dependencies import get_current_user


class _FakeUser:
    id = "00000000-0000-0000-0000-000000000001"


@pytest.fixture()
def client():
    app.dependency_overrides[get_current_user] = lambda: _FakeUser()
    yield TestClient(app)  # no `with`: lifespan (DB init, reaper) is not needed here
    app.dependency_overrides.clear()


def test_tech_stacks_route_is_not_shadowed_by_project_id(client):
    r = client.get("/api/v1/projects/tech-stacks")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["backend"] and body["frontend"]  # a project-id route would have returned 422/404


def test_task_assign_rejects_proxied_requests_without_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "TASK_ASSIGN_SECRET", "")
    r = client.post("/task-assign", headers={"X-Forwarded-For": "1.2.3.4"},
                    data={"task_owner": "a@b.c", "description": "x"})
    assert r.status_code == 403


def test_task_assign_requires_token_when_secret_set(client, monkeypatch):
    monkeypatch.setattr(settings, "TASK_ASSIGN_SECRET", "s3cret-value")
    assert client.post("/task-assign", data={"task_owner": "a@b.c", "description": "x"}).status_code == 401
    bad = client.post("/task-assign", headers={"X-AutoDev-Token": "nope"}, data={"task_owner": "a@b.c", "description": "x"})
    assert bad.status_code == 401


def test_github_webhook_requires_valid_signature_when_secret_set(client, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "whsec")
    r = client.post("/github-webhook", content=b"{}", headers={"X-Hub-Signature-256": "sha256=bad", "X-GitHub-Event": "ping"})
    assert r.status_code == 401


def test_github_webhook_without_secret_rejects_tunnelled_requests(client, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "TASK_ASSIGN_SECRET", "")
    r = client.post("/github-webhook", content=b"{}", headers={"X-Forwarded-For": "9.9.9.9", "X-GitHub-Event": "ping"})
    assert r.status_code == 403


def test_pipeline_websocket_requires_token(client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/pipeline/00000000-0000-0000-0000-000000000009") as ws:
            ws.receive_text()
    assert exc.value.code == 4001
