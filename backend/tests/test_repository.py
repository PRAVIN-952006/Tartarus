"""Tests for duplicate submissions and tool result expiry."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pymongo.errors import DuplicateKeyError

from app.db import repository as repository_module
from app.db.indexes import ensure_indexes
from app.db.repository import (
    SUBMISSIONS,
    TOOL_RESULTS,
    SubmissionRepository,
    ToolResultRepository,
)
from app.models import Submission, ToolResult

SHA = "a" * 64
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def make_submission(**overrides: Any) -> Submission:
    data: dict[str, Any] = {
        "sha256": SHA,
        "filename": "cat.png",
        "mime": "image/png",
        "size": 1024,
        "created_at": NOW,
        "expires_at": NOW + timedelta(hours=24),
        "options": {"analyzers": ["lsb"], "password": None},
    }
    data.update(overrides)
    return Submission(**data)


class FakeCollection:
    def __init__(self, existing: dict[str, Any] | None = None) -> None:
        self.existing = existing
        self.last_query: dict[str, Any] | None = None

    async def insert_one(self, document: dict[str, Any]) -> None:
        raise DuplicateKeyError("duplicate key")

    async def delete_one(self, query: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(deleted_count=0)

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        self.last_query = query
        return self.existing


class FakeDatabase:
    def __init__(self, collection: FakeCollection) -> None:
        self._collection = collection

    def __getitem__(self, name: str) -> FakeCollection:
        assert name == SUBMISSIONS
        return self._collection


def test_add_returns_existing_on_duplicate_key() -> None:
    existing = make_submission()
    existing.expires_at = datetime.now(UTC) + timedelta(hours=1)
    duplicate = make_submission()
    collection = FakeCollection(existing=existing.to_document())
    repo = SubmissionRepository(FakeDatabase(collection))  # type: ignore[arg-type]

    saved = asyncio.run(repo.add(duplicate))

    assert saved.id == existing.id
    assert collection.last_query == {
        "sha256": duplicate.sha256,
        "options_hash": duplicate.options_hash,
    }


def test_add_reraises_duplicate_key_when_missing() -> None:
    submission = make_submission()
    collection = FakeCollection(existing=None)
    repo = SubmissionRepository(FakeDatabase(collection))  # type: ignore[arg-type]

    with pytest.raises(DuplicateKeyError):
        asyncio.run(repo.add(submission))


def make_result() -> ToolResult:
    return ToolResult(
        submission_id="sample", tool="lsb", status="ok", summary="Done", duration_ms=5
    )


def test_result_inherits_submission_expiry() -> None:
    db = {SUBMISSIONS: AsyncMock(), TOOL_RESULTS: AsyncMock()}
    expiry = NOW + timedelta(hours=2)
    db[SUBMISSIONS].find_one.return_value = {"expires_at": expiry}
    result = make_result()
    repo = ToolResultRepository(db)  # type: ignore[arg-type]

    asyncio.run(repo.add(result))

    db[SUBMISSIONS].find_one.assert_awaited_once_with({"_id": "sample"}, {"expires_at": 1})
    document = db[TOOL_RESULTS].insert_one.await_args.args[0]
    assert document["expires_at"] == expiry
    assert ToolResult.from_document(document) == result


def test_missing_submission_prevents_orphan_result() -> None:
    db = {SUBMISSIONS: AsyncMock(), TOOL_RESULTS: AsyncMock()}
    db[SUBMISSIONS].find_one.return_value = None
    repo = ToolResultRepository(db)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="missing submission"):
        asyncio.run(repo.add(make_result()))
    db[TOOL_RESULTS].insert_one.assert_not_awaited()


def test_tool_results_expire_at_stored_deadline() -> None:
    db = {SUBMISSIONS: AsyncMock(), TOOL_RESULTS: AsyncMock()}
    asyncio.run(ensure_indexes(db))  # type: ignore[arg-type]
    db[TOOL_RESULTS].create_index.assert_awaited_once_with(
        "expires_at", expireAfterSeconds=0, name="tool_result_ttl"
    )


def test_upsert_replaces_existing_tool_result_preserving_expiry() -> None:
    db = {SUBMISSIONS: AsyncMock(), TOOL_RESULTS: AsyncMock()}
    expiry = NOW + timedelta(hours=6)
    db[SUBMISSIONS].find_one.return_value = {"expires_at": expiry}
    result = ToolResult(
        submission_id="sample",
        tool="lsb",
        status="ok",
        summary="Recovered on retry",
        duration_ms=12,
    )
    repo = ToolResultRepository(db)  # type: ignore[arg-type]

    asyncio.run(repo.upsert(result))

    db[SUBMISSIONS].find_one.assert_awaited_once_with({"_id": "sample"}, {"expires_at": 1})
    db[TOOL_RESULTS].delete_one.assert_not_awaited()
    db[TOOL_RESULTS].delete_many.assert_not_awaited()
    db[TOOL_RESULTS].replace_one.assert_awaited_once()
    call_args = db[TOOL_RESULTS].replace_one.await_args
    assert call_args.args[0] == {"submission_id": "sample", "tool": "lsb"}
    replaced_doc = call_args.args[1]
    assert replaced_doc["expires_at"] == expiry
    assert ToolResult.from_document(replaced_doc) == result
    assert call_args.kwargs == {"upsert": True}


def test_upsert_missing_submission_prevents_orphan_result() -> None:
    db = {SUBMISSIONS: AsyncMock(), TOOL_RESULTS: AsyncMock()}
    db[SUBMISSIONS].find_one.return_value = None
    repo = ToolResultRepository(db)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="missing submission"):
        asyncio.run(repo.upsert(make_result()))
    db[TOOL_RESULTS].replace_one.assert_not_awaited()


def test_replaces_a_duplicate_that_expires_during_the_lookup(monkeypatch) -> None:
    start = datetime(2027, 1, 1, tzinfo=UTC)
    clock = [start]
    old = SimpleNamespace(expires_at=start + timedelta(seconds=1))
    stored = [old]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    class Collection:
        async def insert_one(self, document):
            if stored:
                raise DuplicateKeyError("duplicate fingerprint")

        async def delete_one(self, query):
            cutoff = query["expires_at"]["$lte"]
            removed = [item for item in stored if item.expires_at <= cutoff]
            for item in removed:
                stored.remove(item)
            return SimpleNamespace(deleted_count=len(removed))

    async def slow_lookup(**fingerprint):
        clock[0] = start + timedelta(seconds=2)
        return old

    monkeypatch.setattr(repository_module, "datetime", Clock)
    target = repository_module.SubmissionRepository({repository_module.SUBMISSIONS: Collection()})
    monkeypatch.setattr(target, "find_by_fingerprint", slow_lookup)
    new = SimpleNamespace(
        created_at=start,
        to_document=lambda: {"sha256": "a" * 64, "options_hash": "b"},
    )

    assert asyncio.run(target.add(new)) is new
    assert stored == []
