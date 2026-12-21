"""Submission status and incremental tool-result polling API."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import get_submission_repository, get_tool_result_repository
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.models import ToolResult

router = APIRouter(tags=["submissions"])

PublicSubmissionStatus = Literal["queued", "running", "done", "failed", "expired"]


class SubmissionStatusResponse(BaseModel):
    """Status, progress percentage, and completed tool results for one submission."""

    submission_id: str
    status: PublicSubmissionStatus
    progress: int = Field(ge=0, le=100)
    completed_tools: int = Field(ge=0)
    total_tools: int = Field(ge=0)
    results: list[ToolResult]


@router.get("/submissions/{submission_id}", response_model=SubmissionStatusResponse)
async def get_submission_status(
    submission_id: str,
    submissions: Annotated[SubmissionRepository, Depends(get_submission_repository)],
    tools: Annotated[ToolResultRepository, Depends(get_tool_result_repository)],
) -> SubmissionStatusResponse:
    """Return current job status, progress percentage, and finished tool results."""
    submission = await submissions.get(submission_id)
    if submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")

    results = await tools.list_for_submission(submission_id)
    finished_tools = len({result.tool for result in results})
    total_tools = max(submission.planned_analyzers, finished_tools)

    expires_at = submission.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if submission.status == "expired" or expires_at <= datetime.now(UTC):
        return SubmissionStatusResponse(
            submission_id=submission.id,
            status="expired",
            progress=0,
            completed_tools=finished_tools,
            total_tools=total_tools,
            results=results,
        )

    if submission.status == "completed":
        return SubmissionStatusResponse(
            submission_id=submission.id,
            status="done",
            progress=100,
            completed_tools=finished_tools,
            total_tools=total_tools,
            results=results,
        )

    progress = 0
    if submission.status == "running" and submission.planned_analyzers > 0:
        progress = min(99, (100 * finished_tools) // submission.planned_analyzers)

    return SubmissionStatusResponse(
        submission_id=submission.id,
        status=submission.status,
        progress=progress,
        completed_tools=finished_tools,
        total_tools=total_tools,
        results=results,
    )
