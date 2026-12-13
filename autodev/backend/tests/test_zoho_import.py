import pytest
from app.services.zoho_service import (
    parse_task_url, task_is_open, task_assigned_to, normalize_task,
    parse_status_filter, task_matches_statuses,
)


def test_parse_urls():
    assert parse_task_url(
        "https://projects.zoho.com/portal/acme#zp/task-detail/2649374000000092586"
    ) == {"portal": "acme", "project_id": None, "task_id": "2649374000000092586"}
    assert parse_task_url("https://projects.zoho.in/portal/acme#zp/projects/123/tasks/456") == {
        "portal": "acme", "project_id": "123", "task_id": "456"}
    assert parse_task_url("https://projects.zoho.com/portal/acme#taskdetail/1/2/3")["task_id"] == "3"
    assert parse_task_url("98765432100")["task_id"] == "98765432100"
    with pytest.raises(ValueError):
        parse_task_url("https://example.com/nothing")
    with pytest.raises(ValueError):
        parse_task_url("")


def test_open_detection():
    assert task_is_open({"status": {"name": "In Progress", "type": "open"}})
    assert not task_is_open({"status": {"name": "Closed", "type": "closed"}})
    assert not task_is_open({"status": {"name": "Open"}, "completed": True})
    assert not task_is_open({"status": {"name": "Open"}, "percent_complete": "100"})


def test_assignment():
    t = {"details": {"owners": [{"id": "11", "name": "A"}]}}
    assert task_assigned_to(t, "11", None) is True
    assert task_assigned_to(t, "99", None) is False
    assert task_assigned_to({"details": {"owners": {"users": [{"zuid": "5"}]}}}, "5", None) is True
    assert task_assigned_to({"details": {}}, "11", None) is None
    assert task_assigned_to(t, None, None) is None
    assert task_assigned_to({"details": {"owners": [{"email": "A@x.com"}]}}, None, "a@x.com") is True


def test_normalize():
    n = normalize_task({"id": 7, "id_string": "7", "key": "P-T1", "name": "Do it", "description": "d",
                        "status": {"name": "Open"}})
    assert n["task_id"] == "7" and n["task_number"] == "P-T1" and n["title"] == "Do it"


def test_status_filter():
    assert parse_status_filter(None) == []
    assert parse_status_filter("") == []
    assert parse_status_filter("  Open, In Progress , ") == ["Open", "In Progress"]
    t_open = {"status": {"name": "Open", "type": "open"}}
    t_ip = {"status": {"name": "In Progress", "type": "open"}}
    t_to = {"status": {"name": "To Verify", "type": "open"}}
    assert task_matches_statuses(t_open, []) is True  # blank filter = all
    assert task_matches_statuses(t_open, ["Open", "In Progress"]) is True
    assert task_matches_statuses(t_ip, ["open"]) is False  # exact name, case-insensitive
    assert task_matches_statuses(t_ip, ["In Progress"]) is True
    assert task_matches_statuses(t_to, ["Open", "In Progress"]) is False
