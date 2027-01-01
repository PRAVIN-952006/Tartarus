"""Unit tests for RQ failure callback wiring and late-callback guards."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from rq import Callback

from app.db.repository import SubmissionRepository, ToolResultRepository
from app.models import Submission, ToolResult
from app.workers.analysis import (
    _mark_submission_failed_on_callback,
    handle_job_failure,
)
from app.workers.queue import FAILURE_CALLBACK, JOB_ENTRY_POINT, enqueue_submission


class _InMemorySubmissionsCol:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    async def find_one(
        self, query: dict[str, Any], projection: dict[str, int] | None = None
    ) -> dict[str, Any] | None:
        doc = self._store.get(query.get("_id", ""))
        if doc is None:
            return None
        return dict(doc)

    async def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> Any:
        doc = self._store.get(query.get("_id", ""))
        matched = doc is not None and all(doc.get(k) == v for k, v in query.items())

        class _Res:
            matched_count = 1 if matched else 0
            modified_count = 1 if matched else 0

        if matched and doc is not None:
            doc.update(update["$set"])
        return _Res()


class _InMemoryToolResultsCol:
    def __init__(self, store: list[dict[str, Any]]) -> None:
        self._store = store

    def find(self, query: dict[str, Any]) -> Any:
        matches = [
            dict(doc)
            for doc in self._store
            if all(doc.get(k) == v for k, v in query.items())
        ]

        class _Cursor:
            def sort(self, *_args: Any) -> _Cursor:
                return self

            def __aiter__(self) -> _Cursor:
                self._iter = iter(matches)
                return self

            async def __anext__(self) -> dict[str, Any]:
                try:
                    return next(self._iter)
                except StopIteration as exc:
                    raise StopAsyncIteration from exc

        return _Cursor()


class _FakeDb:
    def __init__(
        self,
        sub_store: dict[str, dict[str, Any]],
        res_store: list[dict[str, Any]],
    ) -> None:
        self._cols: dict[str, Any] = {
            "submissions": _InMemorySubmissionsCol(sub_store),
            "tool_results": _InMemoryToolResultsCol(res_store),
        }

    def __getitem__(self, name: str) -> Any:
        return self._cols[name]


def test_both_enqueue_paths_wire_failure_callback_and_only_submission_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class _FakeQueue:
        key = "rq:queue:test"
        connection = MagicMock()
        connection.pipeline.return_value.__enter__.return_value.llen.return_value = 0

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def enqueue_call(self, **kwargs: Any) -> str:
            calls.append(kwargs)
            return "job-ok"

    # Path 1: caller-supplied queue
    res1 = enqueue_submission("sub-1", queue=_FakeQueue(), job_timeout=120)  # type: ignore[arg-type]
    assert res1 == "job-ok"

    # Path 2: default queue
    monkeypatch.setattr("app.workers.queue.Queue", _FakeQueue)
    res2 = enqueue_submission("sub-2", job_timeout=240)
    assert res2 == "job-ok"
    assert _FakeQueue.connection.pipeline.call_count == 2

    assert len(calls) == 2
    for idx, sub_id in enumerate(("sub-1", "sub-2")):
        assert calls[idx]["func"] == JOB_ENTRY_POINT
        assert calls[idx]["args"] == (sub_id,)
        assert calls[idx]["job_id"] == f"analyze-{sub_id}"
        assert isinstance(calls[idx]["on_failure"], Callback)
        assert calls[idx]["on_failure"].func in (FAILURE_CALLBACK, handle_job_failure)


def test_callback_marks_running_failed_and_preserves_completed_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = Submission(
        sha256="a" * 64,
        filename="img.png",
        mime="image/png",
        size=10,
        status="running",
        attempt_id="attempt-1",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    tool_res = ToolResult(
        submission_id=sub.id,
        tool="file_size",
        status="ok",
        summary="10 bytes",
        output={"text": "10 bytes"},
        duration_ms=5,
    )
    sub_store = {sub.id: sub.to_document()}
    res_store = [tool_res.to_document()]
    fake_db = _FakeDb(sub_store, res_store)

    async def _noop() -> None:
        return None

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)

    fake_job = MagicMock(
        id=f"analyze-{sub.id}",
        args=(sub.id,),
        origin="default",
        enqueued_at=datetime.now(UTC),
        meta={"attempt_id": "attempt-1"},
    )
    handle_job_failure(fake_job, None, TimeoutError, TimeoutError("hard timeout"), None)

    updated = asyncio.run(SubmissionRepository(fake_db).get(sub.id))  # type: ignore[arg-type]
    assert updated is not None
    assert updated.status == "failed"

    retained = asyncio.run(ToolResultRepository(fake_db).list_for_submission(sub.id))  # type: ignore[arg-type]
    assert len(retained) == 1
    assert retained[0].tool == "file_size"
    assert retained[0].status == "ok"


@pytest.mark.parametrize("terminal_or_retried", ["completed", "queued"])
def test_late_callback_does_not_overwrite_completed_or_requeued_submission(
    monkeypatch: pytest.MonkeyPatch,
    terminal_or_retried: str,
) -> None:
    sub = Submission(
        sha256="b" * 64,
        filename="img.png",
        mime="image/png",
        size=10,
        status=terminal_or_retried,  # type: ignore[arg-type]
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    sub_store = {sub.id: sub.to_document()}
    fake_db = _FakeDb(sub_store, [])

    async def _noop() -> None:
        return None

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)

    changed = asyncio.run(_mark_submission_failed_on_callback(sub.id))
    assert changed is False
    assert sub_store[sub.id]["status"] == terminal_or_retried


def test_late_callback_ignored_when_newer_rq_job_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _should_not_run(_sub_id: str) -> bool:
        nonlocal called
        called = True
        return True

    monkeypatch.setattr(
        "app.workers.analysis._mark_submission_failed_on_callback",
        _should_not_run,
    )

    old_job = MagicMock(
        id="analyze-sub-99",
        args=("sub-99",),
        origin="default",
        enqueued_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        meta={"attempt_id": "attempt-old"},
    )
    newer_job = MagicMock(
        is_queued=False,
        is_started=True,
        enqueued_at=datetime(2026, 1, 1, 12, 5, tzinfo=UTC),
    )

    class _FakeQueue:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def fetch_job(self, _job_id: str) -> Any:
            return newer_job

    monkeypatch.setattr("app.workers.analysis.Queue", _FakeQueue)
    handle_job_failure(old_job, MagicMock(), RuntimeError, RuntimeError("old"), None)
    assert called is False


def test_stale_callback_ignored_on_redis_lookup_failure_when_attempt_id_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test A: Redis lookup fails; stale attempt-A callback must not fail attempt-B."""
    sub = Submission(
        sha256="d" * 64,
        filename="race_a.png",
        mime="image/png",
        size=10,
        status="queued",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    sub_store = {sub.id: sub.to_document()}
    fake_db = _FakeDb(sub_store, [])
    repo = SubmissionRepository(fake_db)  # type: ignore[arg-type]

    # Attempt A claims, fails/requeues, then Attempt B claims.
    assert asyncio.run(repo.claim_for_processing(sub.id, 1, attempt_id="attempt-A"))
    assert asyncio.run(repo.mark_failed_if_running(sub.id, attempt_id="attempt-A"))
    assert asyncio.run(repo.requeue_failed(sub.id))
    assert asyncio.run(repo.claim_for_processing(sub.id, 1, attempt_id="attempt-B"))

    async def _noop() -> None:
        return None

    class _FailingQueue:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def fetch_job(self, _job_id: str) -> Any:
            raise ConnectionError("Redis unavailable during lookup")

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)
    monkeypatch.setattr("app.workers.analysis.Queue", _FailingQueue)

    stale_job_a = MagicMock(
        id=f"analyze-{sub.id}",
        args=(sub.id,),
        origin="default",
        enqueued_at=datetime.now(UTC),
        meta={"attempt_id": "attempt-A"},
    )
    handle_job_failure(
        stale_job_a, MagicMock(), RuntimeError, RuntimeError("stale A"), None
    )

    assert sub_store[sub.id]["status"] == "running"
    assert sub_store[sub.id]["attempt_id"] == "attempt-B"


def test_stale_callback_ignored_when_retry_starts_between_lookup_and_db_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test B: Retry B claims between callback's Redis lookup and atomic DB update."""
    sub = Submission(
        sha256="e" * 64,
        filename="race_b.png",
        mime="image/png",
        size=10,
        status="queued",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    sub_store = {sub.id: sub.to_document()}
    fake_db = _FakeDb(sub_store, [])
    repo = SubmissionRepository(fake_db)  # type: ignore[arg-type]

    assert asyncio.run(repo.claim_for_processing(sub.id, 1, attempt_id="attempt-A"))

    class _RaceQueue:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def fetch_job(self, _job_id: str) -> Any:
            # Lookup sees no newer job yet; then Retry B starts before DB update.
            sub_store[sub.id]["status"] = "running"
            sub_store[sub.id]["attempt_id"] = "attempt-B"
            return None

    async def _noop() -> None:
        return None

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)
    monkeypatch.setattr("app.workers.analysis.Queue", _RaceQueue)

    stale_job_a = MagicMock(
        id=f"analyze-{sub.id}",
        args=(sub.id,),
        origin="default",
        enqueued_at=datetime.now(UTC),
        meta={"attempt_id": "attempt-A"},
    )
    handle_job_failure(
        stale_job_a, MagicMock(), TimeoutError, TimeoutError("stale timeout A"), None
    )

    assert sub_store[sub.id]["status"] == "running"
    assert sub_store[sub.id]["attempt_id"] == "attempt-B"
