"""Repository layer for MongoDB access.

Route handlers and workers never touch a collection directly. They use
these classes, which keeps the storage details (collection names, the
``_id`` mapping, query shapes) in one place.
"""

from collections.abc import AsyncIterator
from uuid import uuid4

from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from app.models import Submission, SubmissionStatus, ToolResult

SUBMISSIONS = "submissions"
TOOL_RESULTS = "tool_results"


class SubmissionRepository:
    """Reads and writes for uploaded images."""

    def __init__(self, database: AsyncDatabase) -> None:
        self._collection = database[SUBMISSIONS]

    async def add(self, submission: Submission) -> Submission:
        """Store a new submission, or return the existing one on a duplicate."""
        document = submission.to_document()
        try:
            await self._collection.insert_one(document)
        except DuplicateKeyError:
            existing = await self.find_by_fingerprint(
                document["sha256"], document["options_hash"]
            )
            if existing is None:
                raise
            return existing
        return submission

    async def get(self, submission_id: str) -> Submission | None:
        """Return one submission, or ``None`` when it does not exist."""
        document = await self._collection.find_one({"_id": submission_id})
        if document is None:
            return None
        return Submission.from_document(document)

    async def find_by_fingerprint(
        self, sha256: str, options_hash: str
    ) -> Submission | None:
        """Return the submission with this image hash and options hash."""
        document = await self._collection.find_one(
            {"sha256": sha256, "options_hash": options_hash}
        )
        if document is None:
            return None
        return Submission.from_document(document)

    async def has_image_reference(self, sha256: str) -> bool:
        """Check whether any submission references the stored image."""
        document = await self._collection.find_one(
            {"sha256": sha256}, {"_id": 1}
        )
        return document is not None

    async def set_status(
        self, submission_id: str, status: SubmissionStatus
    ) -> bool:
        """Update the status of a submission and report whether it changed."""
        result = await self._collection.update_one(
            {"_id": submission_id},
            {"$set": {"status": status}},
        )
        return result.modified_count == 1

    async def claim_for_processing(
        self,
        submission_id: str,
        planned_analyzers: int,
        attempt_id: str | None = None,
    ) -> bool:
        """Atomically transition a queued submission to running and record ``attempt_id``."""
        result = await self._collection.update_one(
            {"_id": submission_id, "status": "queued"},
            {
                "$set": {
                    "status": "running",
                    "planned_analyzers": planned_analyzers,
                    "attempt_id": attempt_id or uuid4().hex,
                }
            },
        )
        return result.modified_count == 1

    async def requeue_failed(self, submission_id: str) -> bool:
        """Atomically transition a failed submission back to queued for retry."""
        result = await self._collection.update_one(
            {"_id": submission_id, "status": "failed"},
            {"$set": {"status": "queued"}},
        )
        return result.modified_count == 1

    async def mark_failed_if_running(
        self,
        submission_id: str,
        attempt_id: str | None = None,
    ) -> bool:
        """Atomically transition a running submission to failed for the owning attempt.

        Checks ``status == "running"`` and ``attempt_id`` together in a single
        atomic database update so a stale callback can never overwrite a
        completed, requeued, or newer retry attempt.
        """
        result = await self._collection.update_one(
            {
                "_id": submission_id,
                "status": "running",
                "attempt_id": attempt_id,
            },
            {"$set": {"status": "failed"}},
        )
        return result.modified_count == 1


class ToolResultRepository:
    """Reads and writes for analyzer results."""

    def __init__(self, database: AsyncDatabase) -> None:
        self._collection = database[TOOL_RESULTS]
        self._submissions = database[SUBMISSIONS]

    async def _build_document(self, result: ToolResult) -> dict:
        """Build a tool result document inheriting expiry from its submission."""
        submission = await self._submissions.find_one(
            {"_id": result.submission_id}, {"expires_at": 1}
        )
        if submission is None:
            raise ValueError("Cannot store a result for a missing submission")
        document = result.to_document()
        document["expires_at"] = submission["expires_at"]
        return document

    async def add(self, result: ToolResult) -> ToolResult:
        """Store the result with the same expiry as its submission."""
        document = await self._build_document(result)
        await self._collection.insert_one(document)
        return result

    async def upsert(self, result: ToolResult) -> ToolResult:
        """Replace any prior result for the same submission and tool, keeping expiry."""
        document = await self._build_document(result)
        await self._collection.replace_one(
            {"submission_id": result.submission_id, "tool": result.tool},
            document,
            upsert=True,
        )
        return result

    async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
        """Return every result stored for a submission sorted by ``_id``.

        ObjectId timestamps only have one-second resolution, so results
        written by different workers in the same second can come back in
        any order within that second.
        """
        cursor: AsyncIterator[dict] = self._collection.find(
            {"submission_id": submission_id}
        ).sort("_id", 1)
        return [ToolResult.from_document(document) async for document in cursor]
