"""Delete expired submissions, their files and their analysis results.

Run as a long-lived service (see ``docker-compose.yml``):
    python -m app.workers.cleanup
"""

import asyncio
import logging
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from app.config import settings
from app.db.client import connect, disconnect, get_database
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.services.upload_cleanup import reconcile_orphaned_uploads

logger = logging.getLogger(__name__)

# A partial upload may still be in progress, so never remove one sooner than this.
MIN_PARTIAL_UPLOAD_AGE_SECONDS = 60 * 60


@dataclass
class CleanupReport:
    submissions: int = 0
    files: int = 0
    orphan_folders: int = 0


def _is_submission_id(name: str) -> bool:
    try:
        return str(UUID(name)) == name
    except (AttributeError, TypeError, ValueError):
        return False


def _remove_result_dir(results_root: Path, submission_id: str) -> tuple[int, bool]:
    """Remove one result folder.

    Return how many files were removed, and whether the folder is gone. When it
    is not (unsafe or failed removal), the record must be kept.
    """
    if not _is_submission_id(submission_id):
        logger.warning("Refusing to clean up an invalid submission id: %r", submission_id)
        return 0, False

    path = results_root / submission_id
    try:
        mode = path.lstat().st_mode  # does not follow symlinks
    except FileNotFoundError:
        return 0, True  # the folder itself is missing, so there is nothing to delete
    except OSError as exc:
        logger.warning("Cannot inspect results %s: %s", submission_id, type(exc).__name__)
        return 0, False

    files: list[Path] = []
    try:
        if not stat.S_ISDIR(mode):
            logger.warning("Results entry %s is not a directory", submission_id)
            return 0, False
        if path.resolve().parent != results_root.resolve():
            logger.warning("Results %s are outside the results folder", submission_id)
            return 0, False
        files = [item for item in path.rglob("*") if not item.is_dir()]
        shutil.rmtree(path)
    except OSError as exc:
        # A child vanishing mid-delete can stop rmtree with files still left.
        # Keep the record unless the whole folder is gone.
        try:
            path.lstat()
        except FileNotFoundError:
            return len(files), True
        except OSError:
            pass  # cannot tell whether it is gone, so keep the record
        logger.warning("Cannot remove results %s: %s", submission_id, type(exc).__name__)
        # Count what did go now, because a retry will no longer see those files.
        return sum(1 for item in files if _is_gone(item)), False
    return len(files), True


def _is_gone(path: Path) -> bool:
    """Return True only when the file is confirmed to be missing."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _remove_partial_uploads(upload_dir: Path, older_than: float) -> int:
    removed = 0
    for partial in upload_dir.glob(".upload-*.tmp"):
        try:
            if partial.stat().st_mtime <= older_than:
                partial.unlink()
                removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Cannot remove partial upload: %s", type(exc).__name__)
    return removed


async def run_cleanup(
    submissions: SubmissionRepository,
    tools: ToolResultRepository,
    *,
    upload_dir: Path,
    results_root: Path,
    ttl_seconds: int,
    now: datetime | None = None,
) -> CleanupReport:
    """Run one cleanup pass and report what was removed."""
    now = now or datetime.now(UTC)
    report = CleanupReport()

    # 1. Expired records. Files go first, so a failure is retried next run.
    for submission_id in await submissions.list_expired_ids(now):
        count, gone = _remove_result_dir(results_root, submission_id)
        report.files += count
        if not gone:
            continue
        await tools.delete_for_submission(submission_id)
        # 0 if MongoDB's TTL monitor removed the record after it was listed.
        report.submissions += await submissions.delete(submission_id)

    # 2. Folders whose record is already gone, for example because MongoDB's
    #    TTL index removed it first. Only folders named like a submission id.
    if results_root.is_dir():
        for folder in results_root.iterdir():
            if not _is_submission_id(folder.name):
                continue
            if await submissions.get(folder.name) is not None:
                continue
            count, gone = _remove_result_dir(results_root, folder.name)
            report.files += count
            if not gone:
                continue
            await tools.delete_for_submission(folder.name)
            report.orphan_folders += 1

    # 3. Images that no remaining submission references (shared ones are kept).
    report.files += await reconcile_orphaned_uploads(upload_dir, submissions)

    # 4. Leftovers from interrupted uploads.
    age = max(ttl_seconds, MIN_PARTIAL_UPLOAD_AGE_SECONDS)
    report.files += _remove_partial_uploads(upload_dir, now.timestamp() - age)

    return report


async def cleanup_once() -> CleanupReport:
    """Run one pass with the configured database and folders, then log it."""
    await connect()
    database = get_database()
    upload_dir = Path(settings.upload_dir)
    report = await run_cleanup(
        SubmissionRepository(database),
        ToolResultRepository(database),
        upload_dir=upload_dir,
        results_root=Path(settings.results_dir or upload_dir / "results"),
        ttl_seconds=settings.submission_ttl_seconds,
    )
    logger.info(
        "Cleanup removed %d submissions, %d orphaned result folders and %d files",
        report.submissions,
        report.orphan_folders,
        report.files,
    )
    return report


async def main() -> None:
    logger.info(
        "Cleanup service started (ttl=%ds, interval=%ds)",
        settings.submission_ttl_seconds,
        settings.cleanup_interval_seconds,
    )
    try:
        while True:
            try:
                await cleanup_once()
            except Exception:  # one failed run must not stop the service
                logger.exception("Cleanup run failed; retrying next interval")
            await asyncio.sleep(settings.cleanup_interval_seconds)
    finally:
        await disconnect()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(main())
