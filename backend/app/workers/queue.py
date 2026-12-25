"""RQ queue helpers for enqueueing submission analysis jobs."""

from __future__ import annotations

from redis import Redis
from rq import Queue
from rq.job import Job

from app.config import settings

DEFAULT_QUEUE = "default"
JOB_ENTRY_POINT = "app.workers.analysis.analyze_submission"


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
    job_id = f"analyze-{submission_id}"

    if queue is not None:
        return queue.enqueue_call(
            func=JOB_ENTRY_POINT,
            args=(submission_id,),
            job_id=job_id,
            timeout=timeout,
        )

    connection = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    try:
        rq_queue = Queue(DEFAULT_QUEUE, connection=connection)
        return rq_queue.enqueue_call(
            func=JOB_ENTRY_POINT,
            args=(submission_id,),
            job_id=job_id,
            timeout=timeout,
        )
    finally:
        connection.close()
