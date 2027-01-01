"""Secure image upload endpoint."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from filelock import AsyncFileLock
from pymongo.errors import PyMongoError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_job_enqueuer, get_submission_repository
from app.config import settings
from app.db.repository import SubmissionRepository
from app.middleware.ratelimit import unavailable
from app.models import Submission
from app.services.passwords import protect_password
from app.services.storage import (
    UnsupportedImage,
    UploadTooLarge,
    publish_image,
    safe_filename,
    stage_image,
)
from app.workers.queue import QueueFullError

router = APIRouter(tags=["uploads"])
logger = logging.getLogger(__name__)


@router.post("/upload")
async def upload_image(
    file: Annotated[UploadFile, File()],
    repository: Annotated[SubmissionRepository, Depends(get_submission_repository)],
    enqueue: Annotated[Callable[[str], Any], Depends(get_job_enqueuer)],
    password: Annotated[str | None, Form()] = None,
    deep: Annotated[bool, Form()] = False,
):
    # Validate filenames before writing any file to disk.
    filename = safe_filename(file.filename)
    encrypted_password = None
    password_fingerprint = None

    if password:
        try:
            encrypted_password, password_fingerprint = protect_password(password)
        except ValueError:
            await file.close()
            raise HTTPException(
                status_code=503,
                detail="Password protection is not configured",
            ) from None

    # Hash and validate outside of the lock: unrelated files can stream in
    # parallel. The temporary file stays private until publication.
    try:
        staged = await stage_image(
            file, settings.upload_dir, settings.max_upload_size
        )
    except UploadTooLarge:
        raise HTTPException(
            status_code=413, detail="File exceeds maximum upload size"
        ) from None
    except UnsupportedImage:
        raise HTTPException(
            status_code=415, detail="Unsupported image format"
        ) from None
    finally:
        await file.close()

    try:
        lock_directory = Path(settings.upload_dir) / ".locks"
        lock_directory.mkdir(parents=True, exist_ok=True)

        # All writes and reference checks for this SHA share one lock,
        # including the periodic orphan-file reconciler.
        async with AsyncFileLock(
            str(lock_directory / f"{staged.sha256}.lock")
        ):
            stored = await publish_image(staged)
            now = datetime.now(UTC)
            submission = Submission(
                sha256=stored.sha256,
                filename=filename,
                mime=stored.mime,
                size=stored.size,
                created_at=now,
                expires_at=now + timedelta(seconds=settings.submission_ttl_seconds),
                options={
                    "deep": deep,
                    "password_fingerprint": password_fingerprint,
                },
                encrypted_password=encrypted_password,
            )

            try:
                existing = await repository.add(submission)
            except PyMongoError:
                if stored.created:
                    try:
                        if not await repository.has_image_reference(
                            stored.sha256
                        ):
                            stored.path.unlink(missing_ok=True)
                    except (PyMongoError, OSError):
                        # Do not delete on an ambiguous DB outcome. A
                        # startup/periodic reconciler will retry safely.
                        logger.warning(
                            "Upload cleanup deferred for sha256 %s",
                            stored.sha256,
                        )
                raise HTTPException(
                    status_code=503, detail="Unable to save submission"
                ) from None

            should_enqueue = (
                existing.id == submission.id and existing.status == "queued"
            )
            response_status = existing.status

            if not should_enqueue and existing.status == "failed":
                try:
                    requeued = await repository.requeue_failed(existing.id)
                except PyMongoError:
                    raise HTTPException(
                        status_code=503, detail="Unable to retry failed submission"
                    ) from None
                if requeued:
                    should_enqueue = True
                    response_status = "queued"
                else:
                    refreshed = await repository.get(existing.id)
                    if refreshed is not None:
                        response_status = refreshed.status

            if should_enqueue:
                try:
                    await run_in_threadpool(enqueue, existing.id)
                except Exception as exc:
                    logger.exception(
                        "Failed to enqueue analysis job for submission %s",
                        existing.id,
                    )
                    try:
                        await repository.set_status(existing.id, "failed")
                    except PyMongoError:
                        logger.warning(
                            "Could not mark submission %s as failed after enqueue error",
                            existing.id,
                        )
                    if isinstance(exc, (QueueFullError, RedisError)):
                        return unavailable(isinstance(exc, QueueFullError))
                    raise HTTPException(
                        status_code=503,
                        detail="Unable to queue analysis job",
                    ) from None

            return {
                "submission_id": existing.id,
                "sha256": existing.sha256,
                "status": response_status,
            }
    finally:
        staged.temp_path.unlink(missing_ok=True)
