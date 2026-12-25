"""FastAPI dependencies for database access and background job queueing."""

from collections.abc import Callable
from typing import Any

from app.db.client import get_database
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.workers.queue import enqueue_submission


def get_submission_repository() -> SubmissionRepository:
    """Return a submission repository bound to the shared database."""
    return SubmissionRepository(get_database())


def get_tool_result_repository() -> ToolResultRepository:
    """Return a tool result repository bound to the shared database."""
    return ToolResultRepository(get_database())


def get_job_enqueuer() -> Callable[[str], Any]:
    """Return the callable used to enqueue analysis jobs in Redis (RQ)."""
    return enqueue_submission
