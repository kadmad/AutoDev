import json
import os
import signal

import redis
from datetime import datetime
from app.config import settings
from app.services.redaction import redact

# Text client (decode_responses=True) for logs, pub/sub, flags and sets.
redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)

# rq stores pickled (binary) job payloads, so it needs a NON-decoding connection.
rq_connection = redis.from_url(settings.REDIS_URL)

# How long to keep the log buffer after pipeline finishes (2 hours)
LOG_BUFFER_TTL = 7200

QUEUE_NAME = "pipeline:default"

# ── Run lock ─────────────────────────────────────────────────────────────────
# At most one worker may drive a given pipeline run at a time. The lock has a short TTL that the
# running job keeps extending (heartbeat), so a crashed worker releases it within ~RUN_LOCK_TTL.
RUN_LOCK_TTL = 120
RUN_LOCK_HEARTBEAT = 30


def run_lock_key(run_id: str) -> str:
    return f"pipeline:lock:{run_id}"


def run_lock_held(run_id: str) -> bool:
    return bool(redis_client.exists(run_lock_key(run_id)))


def enqueue_pipeline(run_id: str, project_id: str):
    """Enqueue a pipeline job (any fresh enqueue means the user wants the run to proceed, so it
    also clears a previous cancel flag)."""
    from rq import Queue
    clear_cancelled(run_id)
    q = Queue(QUEUE_NAME, connection=rq_connection)
    q.enqueue(
        "app.workers.pipeline_worker.run_pipeline",
        run_id=run_id,
        project_id=project_id,
        job_timeout=settings.PIPELINE_JOB_TIMEOUT,
    )


def queued_run_ids() -> set[str]:
    """run_ids of pipeline jobs that are queued or currently executing (for the stuck-run reaper)."""
    from rq import Queue
    from rq.registry import StartedJobRegistry

    ids: set[str] = set()
    for name in (QUEUE_NAME, "pipeline:agents"):
        q = Queue(name, connection=rq_connection)
        jobs = list(q.jobs)
        try:
            started_ids = StartedJobRegistry(queue=q).get_job_ids()
            jobs += [j for j in (q.fetch_job(jid) for jid in started_ids) if j]
        except Exception:
            pass
        for job in jobs:
            rid = (job.kwargs or {}).get("run_id")
            if rid:
                ids.add(str(rid))
    return ids


# ── Cancellation ─────────────────────────────────────────────────────────────

def _cancel_key(run_id: str) -> str:
    return f"pipeline:cancel:{run_id}"


def _pids_key(run_id: str) -> str:
    return f"pipeline:pids:{run_id}"


def set_cancelled(run_id: str):
    redis_client.set(_cancel_key(run_id), "1", ex=86400)


def clear_cancelled(run_id: str):
    redis_client.delete(_cancel_key(run_id))


def is_cancelled(run_id: str) -> bool:
    return bool(redis_client.exists(_cancel_key(run_id)))


def register_process(run_id: str, pid: int):
    """Remember a spawned `claude` process group so a cancel request can kill it."""
    redis_client.sadd(_pids_key(run_id), str(pid))
    redis_client.expire(_pids_key(run_id), 86400)


def unregister_process(run_id: str, pid: int):
    redis_client.srem(_pids_key(run_id), str(pid))


def kill_registered_processes(run_id: str) -> int:
    """SIGKILL every registered process group for this run. Returns how many were signalled."""
    killed = 0
    for raw in redis_client.smembers(_pids_key(run_id)):
        try:
            pid = int(raw)
        except ValueError:
            continue
        try:
            os.killpg(pid, signal.SIGKILL)  # spawned with start_new_session=True → pgid == pid
            killed += 1
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except OSError:
                pass
    redis_client.delete(_pids_key(run_id))
    return killed


# ── Logging / events ─────────────────────────────────────────────────────────

def publish_log(run_id: str, line: str, agent: str = "system"):
    """Publish a log line to Redis pub/sub AND append to persistent buffer."""
    message = json.dumps({
        "type": "log",
        "line": redact(line),
        "agent": agent,
        "ts": datetime.utcnow().isoformat(),
    })
    buf_key = f"pipeline:logbuf:{run_id}"
    pipe = redis_client.pipeline()
    pipe.rpush(buf_key, message)
    pipe.expire(buf_key, LOG_BUFFER_TTL)
    pipe.publish(f"pipeline:logs:{run_id}", message)
    pipe.execute()


def publish_stage(run_id: str, stage: str):
    """Publish a stage transition event AND buffer it."""
    message = json.dumps({
        "type": "stage",
        "stage": stage,
        "ts": datetime.utcnow().isoformat(),
    })
    buf_key = f"pipeline:logbuf:{run_id}"
    pipe = redis_client.pipeline()
    pipe.rpush(buf_key, message)
    pipe.expire(buf_key, LOG_BUFFER_TTL)
    pipe.publish(f"pipeline:status:{run_id}", message)
    pipe.execute()


def get_log_buffer(run_id: str) -> list[str]:
    """Return all buffered log lines for a run (for WS replay on connect)."""
    return redis_client.lrange(f"pipeline:logbuf:{run_id}", 0, -1)


def publish_pipeline_event(user_id: str, run_id: str, status: str, stage: str, extra: dict | None = None):
    """Publish a pipeline state change to the user-level channel for Dashboard WebSocket."""
    message = json.dumps({
        **(extra or {}),
        "type": "pipeline_update",
        "run_id": run_id,
        "status": status,
        "stage": stage,
        "ts": datetime.utcnow().isoformat(),
    })
    redis_client.publish(f"user:pipelines:{user_id}", message)


def get_redis():
    return redis_client


# ── Per-project AI concurrency ───────────────────────────────────────────────
# Only one Claude/agent-driven stage may run at a time *per project*. Human gates
# (plan_review, testing waiting for you, pr_open, local_ready, …) do NOT block
# starting another pipeline on the same project. Other projects are independent.

AI_BUSY_STATUSES = ("task_received", "planning", "developing", "creating_mr")
# testing uses Claude for Playwright while the worker lock is held; once the job
# exits and leaves status=testing for human review, the project is free again.
