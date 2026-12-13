"""
rq worker entry point for pipeline jobs.
Run with: rq worker pipeline:default pipeline:agents
"""
import asyncio
import threading

# Import all models so SQLAlchemy can resolve relationship strings
import app.models.user  # noqa: F401
import app.models.project  # noqa: F401
import app.models.pipeline_run  # noqa: F401
import app.models.plan  # noqa: F401
import app.models.agent_run  # noqa: F401
import app.models.test_result  # noqa: F401
import app.models.merge_request  # noqa: F401
import app.models.git_config  # noqa: F401

from app.agents.orchestrator import run_pipeline as _run_pipeline
from app.services.redis_service import (
    RUN_LOCK_HEARTBEAT,
    RUN_LOCK_TTL,
    is_cancelled,
    publish_log,
    redis_client,
    run_lock_key,
)

# A job that finds the run locked waits this long before concluding it is a true duplicate.
# (A legitimate re-enqueue after a human gate can arrive while the previous job is still exiting.)
LOCK_WAIT_SECONDS = 45


def run_pipeline(run_id: str, project_id: str):
    """Synchronous wrapper for rq — runs the async orchestrator.

    Guarantees:
      * only one job drives a given run at a time (duplicate jobs exit without doing anything);
      * the lock is heart-beaten while the job runs and expires within RUN_LOCK_TTL seconds if the
        worker dies, which is what lets the stuck-run reaper notice an orphaned run.
    """
    if is_cancelled(run_id):
        publish_log(run_id, "[Worker] Run was cancelled — skipping job")
        return

    # thread_local=False so the heartbeat thread can extend a lock acquired on this thread.
    lock = redis_client.lock(run_lock_key(run_id), timeout=RUN_LOCK_TTL, thread_local=False)
    if not lock.acquire(blocking=True, blocking_timeout=LOCK_WAIT_SECONDS):
        publish_log(run_id, "[Worker] Another job is already running this pipeline — duplicate job skipped")
        print(f"[Worker] duplicate job for run {run_id} skipped (lock held)", flush=True)
        return

    stop = threading.Event()

    def _heartbeat():
        while not stop.wait(RUN_LOCK_HEARTBEAT):
            try:
                lock.extend(RUN_LOCK_TTL, replace_ttl=True)
            except Exception:
                break

    beat = threading.Thread(target=_heartbeat, name=f"lock-heartbeat-{run_id[:8]}", daemon=True)
    beat.start()
    try:
        asyncio.run(_run_pipeline(run_id, project_id))
    finally:
        stop.set()
        try:
            lock.release()
        except Exception:
            pass  # already expired / released


def start_worker():
    """Start rq worker programmatically (optional helper)."""
    from rq import Worker
    from app.services.redis_service import rq_connection

    queues = ["pipeline:default", "pipeline:agents"]
    worker = Worker(queues, connection=rq_connection)
    worker.work()


if __name__ == "__main__":
    start_worker()
