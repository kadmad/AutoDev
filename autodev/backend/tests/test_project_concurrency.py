
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from app.services.project_concurrency import find_project_ai_blocker, blocker_detail
from app.services.redis_service import AI_BUSY_STATUSES
import uuid

@pytest.mark.asyncio
async def test_busy_status_blocks():
    run = SimpleNamespace(id=uuid.uuid4(), status="planning", zoho_task_number="TA1-T1", zoho_task_title="x")
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [run]
    db.execute = AsyncMock(return_value=result)
    with patch("app.services.project_concurrency.run_lock_held", return_value=False):
        assert await find_project_ai_blocker(db, uuid.uuid4()) is run
    assert "TA1-T1" in blocker_detail(run)


@pytest.mark.asyncio
async def test_testing_without_lock_allows():
    run = SimpleNamespace(id=uuid.uuid4(), status="testing", zoho_task_number="T", zoho_task_title="x")
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [run]
    db.execute = AsyncMock(return_value=result)
    with patch("app.services.project_concurrency.run_lock_held", return_value=False):
        assert await find_project_ai_blocker(db, uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_testing_with_lock_blocks():
    run = SimpleNamespace(id=uuid.uuid4(), status="testing", zoho_task_number="T", zoho_task_title="x")
    db = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [run]
    db.execute = AsyncMock(return_value=result)
    with patch("app.services.project_concurrency.run_lock_held", return_value=True):
        assert await find_project_ai_blocker(db, uuid.uuid4()) is run


def test_ai_busy_set():
    assert "planning" in AI_BUSY_STATUSES and "plan_review" not in AI_BUSY_STATUSES
