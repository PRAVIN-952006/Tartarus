"""Submission status, incremental tool-result polling, and artifact download API."""

from __future__ import annotations

import mimetypes
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.deps import get_submission_repository, get_tool_result_repository
from app.config import settings
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.models import ToolResult
from app.services.events import compute_submission_progress

router = APIRouter(tags=["submissions"])

PublicSubmissionStatus = Literal["queued", "running", "done", "failed", "expired"]


class SubmissionStatusResponse(BaseModel):
    """Status and results, with file metadata only while the submission is available."""

    submission_id: str
    status: PublicSubmissionStatus
    filename: str | None = None
    mime: str | None = None
    size: int | None = None
    sha256: str | None = None
    progress: int = Field(ge=0, le=100)
    completed_tools: int = Field(ge=0)
    total_tools: int = Field(ge=0)
    results: list[ToolResult]


def _is_expired(status: str, expires_at: datetime) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return status == "expired" or expires_at <= datetime.now(UTC)


def _normalize_relative_artifact_path(raw_path: str) -> str:
    """Validate and normalize a relative POSIX artifact path."""
    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned or cleaned.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid artifact path")

    pure = PurePosixPath(cleaned)
    if pure.is_absolute() or not pure.parts or any(part in {"", ".", ".."} for part in pure.parts):
        raise HTTPException(status_code=400, detail="Invalid artifact path")

    return pure.as_posix()


def _detect_media_type(artifact: Path) -> str:
    """Resolve media type from filename, falling back to magic bytes for redacted extensions."""
    guessed = mimetypes.guess_type(artifact.name)[0]
    if guessed:
        return guessed
    try:
        with artifact.open("rb") as fh:
            head = fh.read(12)
    except OSError:
        return "application/octet-stream"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def _resolve_results_root() -> Path:
    if settings.results_dir:
        return Path(settings.results_dir)
    return Path(settings.upload_dir) / "results"


def _collect_allowed_artifacts(results: list[ToolResult]) -> set[str]:
    """Return the set of normalized relative artifact paths declared by tool results."""
    allowed: set[str] = set()
    for result in results:
        for file_path in result.files:
            if isinstance(file_path, str) and file_path.strip():
                allowed.add(PurePosixPath(file_path.strip()).as_posix())
        meta = result.output.get("meta") if isinstance(result.output, dict) else None
        views = meta.get("views") if isinstance(meta, dict) else None
        if isinstance(views, dict):
            for entry in views.values():
                if isinstance(entry, str) and entry.strip():
                    allowed.add(PurePosixPath(entry.strip()).as_posix())
                elif isinstance(entry, dict):
                    for key in ("full", "preview"):
                        val = entry.get(key)
                        if isinstance(val, str) and val.strip():
                            allowed.add(PurePosixPath(val.strip()).as_posix())
    return allowed


@router.get(
    "/submissions/{submission_id}",
    response_model=SubmissionStatusResponse,
    response_model_exclude_none=True,
)
async def get_submission_status(
    submission_id: str,
    submissions: Annotated[SubmissionRepository, Depends(get_submission_repository)],
    tools: Annotated[ToolResultRepository, Depends(get_tool_result_repository)],
) -> SubmissionStatusResponse:
    """Return current job status, progress percentage, and finished tool results."""
    submission = await submissions.get(submission_id)
    if submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")

    def expired_response() -> SubmissionStatusResponse:
        return SubmissionStatusResponse(
            submission_id=submission.id,
            status="expired",
            progress=0,
            completed_tools=0,
            total_tools=0,
            results=[],
        )

    if _is_expired(submission.status, submission.expires_at):
        return expired_response()

    results = await tools.list_for_submission(submission_id)
    # As with live snapshots, the submission can expire while we read its reports.
    if _is_expired(submission.status, submission.expires_at):
        return expired_response()

    finished_tools = len({result.tool for result in results})
    status, progress, total_tools = compute_submission_progress(
        submission.status, finished_tools, submission.planned_analyzers
    )

    return SubmissionStatusResponse(
        submission_id=submission.id,
        status=status,
        filename=submission.filename,
        mime=submission.mime,
        size=submission.size,
        sha256=submission.sha256,
        progress=progress,
        completed_tools=finished_tools,
        total_tools=total_tools,
        results=results,
    )


@router.get("/submissions/{submission_id}/files/{file_path:path}")
async def get_submission_artifact(
    submission_id: str,
    file_path: str,
    submissions: Annotated[SubmissionRepository, Depends(get_submission_repository)],
    tools: Annotated[ToolResultRepository, Depends(get_tool_result_repository)],
) -> FileResponse:
    """Serve a validated analyzer output artifact for a submission."""
    normalized_path = _normalize_relative_artifact_path(file_path)

    submission = await submissions.get(submission_id)
    if submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")

    if _is_expired(submission.status, submission.expires_at):
        raise HTTPException(status_code=410, detail="Submission has expired")

    results = await tools.list_for_submission(submission_id)
    allowed_paths = _collect_allowed_artifacts(results)
    if normalized_path not in allowed_paths:
        raise HTTPException(status_code=404, detail="Artifact not found")

    submission_dir = (_resolve_results_root() / submission.id).resolve()
    artifact = (submission_dir / normalized_path).resolve()
    if not artifact.is_relative_to(submission_dir) or not artifact.is_file():
        raise HTTPException(status_code=404, detail="Artifact file missing")

    media_type = _detect_media_type(artifact)
    return FileResponse(
        path=artifact,
        media_type=media_type,
        filename=artifact.name,
        headers={"Cache-Control": "private, no-cache, must-revalidate", "Pragma": "no-cache"},
    )
