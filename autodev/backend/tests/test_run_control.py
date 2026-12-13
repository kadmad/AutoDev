"""Cancel flag, per-run lock and process registry (needs the local Redis used by the app)."""
import os
import signal
import subprocess
import time
import uuid

import pytest

from app.services import redis_service as rs

try:
    rs.redis_client.ping()
except Exception:  # pragma: no cover
    pytest.skip("Redis not available", allow_module_level=True)


@pytest.fixture()
def run_id():
    rid = f"test-{uuid.uuid4()}"
    yield rid
    rs.clear_cancelled(rid)
    rs.redis_client.delete(rs.run_lock_key(rid), rs._pids_key(rid), f"pipeline:logbuf:{rid}")


def test_cancel_flag_round_trip(run_id):
    assert not rs.is_cancelled(run_id)
    rs.set_cancelled(run_id)
    assert rs.is_cancelled(run_id)
    rs.clear_cancelled(run_id)
    assert not rs.is_cancelled(run_id)


def test_run_lock_is_exclusive(run_id):
    lock = rs.redis_client.lock(rs.run_lock_key(run_id), timeout=30, thread_local=False)
    assert lock.acquire(blocking=False)
    assert rs.run_lock_held(run_id)
    other = rs.redis_client.lock(rs.run_lock_key(run_id), timeout=30, thread_local=False)
    assert not other.acquire(blocking=False)  # a duplicate job cannot start
    lock.release()
    assert not rs.run_lock_held(run_id)


def test_kill_registered_processes_kills_whole_group(run_id):
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)  # same spawn mode as run_claude
    rs.register_process(run_id, proc.pid)
    assert rs.kill_registered_processes(run_id) == 1
    deadline = time.time() + 5
    while proc.poll() is None and time.time() < deadline:
        time.sleep(0.05)
    assert proc.returncode == -signal.SIGKILL
    assert rs.kill_registered_processes(run_id) == 0  # registry cleared


def test_logs_are_redacted_before_buffering(run_id):
    rs.publish_log(run_id, "pushing to https://x-access-token:ghp_abcdefghijklmnopqrstuvwxyz012345@github.com/o/r.git")
    buffered = " ".join(rs.get_log_buffer(run_id))
    assert "ghp_" not in buffered and "github.com/o/r.git" in buffered
