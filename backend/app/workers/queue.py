"""RQ queue helpers for enqueueing submission analysis jobs."""

from __future__ import annotations

from redis import Redis, WatchError
from redis.backoff import NoBackoff
from redis.retry import Retry
from rq import Callback, Queue
from rq.job import Job

from app.config import settings

DEFAULT_QUEUE = "default"
JOB_ENTRY_POINT = "app.workers.analysis.analyze_submission"
FAILURE_CALLBACK = "app.workers.analysis.handle_job_failure"


class QueueFullError(Exception):
    """The pending queue has reached its configured capacity."""


def redis_options():
    timeout = 2
    return {
        "socket_connect_timeout": timeout,
        "socket_timeout": timeout,
        "retry": Retry(NoBackoff(), 0),
    }


# Redis opens pooled connections lazily on first use.
connection = Redis.from_url(settings.redis_url, **redis_options())


def check_capacity():
    if Queue(DEFAULT_QUEUE, connection=connection).count >= settings.max_queue_length:
        raise QueueFullError


def enqueue_submission(
    submission_id: str,
    *,
    queue: Queue | None = None,
    job_timeout: int | None = None,
) -> Job:
    """Enqueue an ``analyze_submission`` job in Redis (RQ).

    Only the opaque ``submission_id`` is placed in Redis. File paths are
    derived from ``settings.upload_dir`` inside the worker, and optional
    passphrases remain Fernet-encrypted in MongoDB until execution.
    """
    timeout = job_timeout if job_timeout is not None else settings.job_timeout_seconds
    if queue is None:
        queue = Queue(DEFAULT_QUEUE, connection=connection)

    # Let RQ populate the transaction, including metadata and callbacks.
    # A push or pop between LLEN and EXEC invalidates the watched snapshot.
    for attempt in range(5):
        with queue.connection.pipeline() as pipe:
            try:
                pipe.watch(queue.key)
                if pipe.llen(queue.key) >= settings.max_queue_length:
                    raise QueueFullError
                pipe.multi()
                job = queue.enqueue_call(
                    func=JOB_ENTRY_POINT,
                    args=(submission_id,),
                    job_id=f"analyze-{submission_id}",
                    timeout=timeout,
                    on_failure=Callback(FAILURE_CALLBACK),
                    pipeline=pipe,
                )
                pipe.execute()
                return job
            except WatchError:
                if attempt == 4:
                    raise
