
from app.services.zoho_service import pick_status_for_stage

STATUSES = [
    {"id": "1", "name": "Open", "type": "open", "is_start": True},
    {"id": "2", "name": "In Progress", "type": "open", "is_start": False},
    {"id": "3", "name": "Code Review", "type": "open", "is_start": False},
    {"id": "4", "name": "Closed", "type": "closed", "is_start": False},
]


def test_start_picks_in_progress():
    assert pick_status_for_stage(STATUSES, "task_received")["name"] == "In Progress"
    assert pick_status_for_stage(STATUSES, "planning")["id"] == "2"
    assert pick_status_for_stage(STATUSES, "developing")["name"] == "In Progress"


def test_pr_and_done():
    assert pick_status_for_stage(STATUSES, "pr_open")["name"] == "Code Review"
    assert pick_status_for_stage(STATUSES, "completed")["name"] == "Closed"


def test_fallback_skips_open_start():
    # No "In Progress" by name — still skip the is_start Open status
    statuses = [
        {"id": "1", "name": "Open", "type": "open", "is_start": True},
        {"id": "9", "name": "Working", "type": "open", "is_start": False},
        {"id": "4", "name": "Closed", "type": "closed", "is_start": False},
    ]
    assert pick_status_for_stage(statuses, "task_received")["name"] == "Working"
