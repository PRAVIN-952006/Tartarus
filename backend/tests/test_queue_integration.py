"""Real Redis + RQ worker integration tests for Tartarus Issue #160.

In CI, ``TARTARUS_REQUIRE_REDIS_TESTS=1`` is set with a ``redis:7-alpine``
service container, so these tests are mandatory and fail if Redis is unreachable.
Locally without a running Redis server, they skip cleanly.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from PIL import Image
from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, SimpleWorker
from rq.job import Job

from app.config import settings
from app.db.repository import SUBMISSIONS, TOOL_RESULTS
from app.models import Submission, ToolResult
from app.workers.analysis import handle_job_failure
from app.workers.queue import JOB_ENTRY_POINT, enqueue_submission


class _InMemoryAsyncCollection:
    """Minimal async MongoDB collection double backed by a shared dict."""

    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    async def find_one(
        self, query: dict[str, Any], projection: dict[str, int] | None = None
    ) -> dict[str, Any] | None:
        for doc in self._store.values():
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    async def insert_one(self, document: dict[str, Any]) -> None:
        key = str(document.get("_id") or f"{document.get('submission_id')}::{document.get('tool')}::{len(self._store)}")
        self._store[key] = dict(document)

    async def replace_one(
        self,
        query: dict[str, Any],
        document: dict[str, Any],
        upsert: bool = False,
    ) -> Any:
        for key, existing in self._store.items():
            if all(existing.get(k) == v for k, v in query.items()):
                replacement = dict(document)
                if "_id" not in replacement and "_id" in existing:
                    replacement["_id"] = existing["_id"]
                self._store[key] = replacement

                class _MatchedRes:
                    matched_count = 1
                    modified_count = 1
                    upserted_id = None

                return _MatchedRes()

        if upsert:
            replacement = dict(document)
            new_id = replacement.get("_id")
            if new_id is None:
                new_id = f"upsert-{len(self._store)}"
                replacement["_id"] = new_id
            key = str(new_id)
            self._store[key] = replacement

            class _UpsertedRes:
                matched_count = 0
                modified_count = 0
                upserted_id = new_id

            return _UpsertedRes()

        class _MissRes:
            matched_count = 0
            modified_count = 0
            upserted_id = None

        return _MissRes()

    async def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> Any:
        doc = self._store.get(query.get("_id", ""))
        matched = doc is not None and all(doc.get(k) == v for k, v in query.items())

        class _Res:
            matched_count = 1 if matched else 0
            modified_count = 1 if matched else 0

        if matched and doc is not None:
            doc.update(update["$set"])
        return _Res()

    def find(self, query: dict[str, Any]) -> Any:
        matches = [
            dict(doc)
            for doc in self._store.values()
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


def _require_redis() -> Redis:
    conn = Redis.from_url(settings.redis_url, socket_connect_timeout=1.0)
    try:
        conn.ping()
    except (RedisError, OSError) as exc:
        if os.environ.get("TARTARUS_REQUIRE_REDIS_TESTS") == "1":
            pytest.fail(f"Redis is required in CI but unreachable: {exc}")
        pytest.skip(f"Redis not available locally: {exc}")
    return conn


@pytest.mark.integration
def test_real_redis_rq_enqueue_and_worker_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _require_redis()
    queue_name = f"tartarus-test-{uuid4().hex[:12]}"
    sub_id = str(uuid4())
    expected_job_id = f"analyze-{sub_id}"

    buf = BytesIO()
    Image.new("RGB", (8, 8), "green").save(buf, format="PNG")
    png_bytes = buf.getvalue()

    sha = "a" * 64
    (tmp_path / f"{sha}.bin").write_bytes(png_bytes)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))

    sub = Submission(
        id=sub_id,
        sha256=sha,
        filename="integration.png",
        mime="image/png",
        size=len(png_bytes),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    sub_store: dict[str, dict[str, Any]] = {sub_id: sub.to_document()}
    res_store: dict[str, dict[str, Any]] = {}
    fake_db = {
        SUBMISSIONS: _InMemoryAsyncCollection(sub_store),
        TOOL_RESULTS: _InMemoryAsyncCollection(res_store),
    }

    async def _noop() -> None:
        return None

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)

    rq_queue = Queue(queue_name, connection=conn)
    try:
        enqueued_job = enqueue_submission(sub_id, queue=rq_queue, job_timeout=60)
        assert enqueued_job.id == expected_job_id

        fetched = Job.fetch(expected_job_id, connection=conn)
        assert fetched.func_name == JOB_ENTRY_POINT
        assert list(fetched.args) == [sub_id]
        assert fetched.failure_callback is handle_job_failure

        worker = SimpleWorker([rq_queue], connection=conn)
        worker.work(burst=True)

        finished = Job.fetch(expected_job_id, connection=conn)
        assert finished.get_status() == "finished"
        assert sub_store[sub_id]["status"] == "completed"
        assert len(res_store) >= 1
    finally:
        for key in (f"rq:job:{expected_job_id}", f"rq:queue:{queue_name}"):
            conn.delete(key)
        conn.close()


@pytest.mark.integration
def test_real_redis_rq_forced_failure_triggers_callback_and_retains_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _require_redis()
    queue_name = f"tartarus-fail-{uuid4().hex[:12]}"
    sub_id = str(uuid4())
    expected_job_id = f"analyze-{sub_id}"

    sub = Submission(
        id=sub_id,
        sha256="c" * 64,
        filename="fail.png",
        mime="image/png",
        size=16,
        status="running",
        attempt_id="attempt-forced-fail",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    existing_tool = ToolResult(
        submission_id=sub_id,
        tool="file_size",
        status="ok",
        summary="16 bytes",
        output={"text": "16 bytes"},
        duration_ms=3,
    )
    sub_store: dict[str, dict[str, Any]] = {sub_id: sub.to_document()}
    res_store: dict[str, dict[str, Any]] = {
        "existing": existing_tool.to_document()
    }
    fake_db = {
        SUBMISSIONS: _InMemoryAsyncCollection(sub_store),
        TOOL_RESULTS: _InMemoryAsyncCollection(res_store),
    }

    async def _noop() -> None:
        return None

    def _boom(_submission_id: str) -> None:
        from rq import get_current_job

        job = get_current_job()
        if job is not None:
            job.meta["attempt_id"] = "attempt-forced-fail"
            job.save_meta()
        raise RuntimeError("forced worker crash")

    monkeypatch.setattr("app.workers.analysis.connect", _noop)
    monkeypatch.setattr("app.workers.analysis.disconnect", _noop)
    monkeypatch.setattr("app.workers.analysis.get_database", lambda: fake_db)
    monkeypatch.setattr("app.workers.analysis.analyze_submission", _boom)

    rq_queue = Queue(queue_name, connection=conn)
    try:
        enqueue_submission(sub_id, queue=rq_queue, job_timeout=60)
        fetched = Job.fetch(expected_job_id, connection=conn)
        assert list(fetched.args) == [sub_id]

        worker = SimpleWorker([rq_queue], connection=conn)
        worker.work(burst=True)

        failed_job = Job.fetch(expected_job_id, connection=conn)
        assert failed_job.get_status() == "failed"
        assert sub_store[sub_id]["status"] == "failed"
        assert len(res_store) == 1
        assert res_store["existing"]["tool"] == "file_size"
    finally:
        for key in (f"rq:job:{expected_job_id}", f"rq:queue:{queue_name}"):
            conn.delete(key)
        conn.close()


def test_inmemory_collection_replace_one_and_upsert() -> None:
    import asyncio

    store: dict[str, dict[str, Any]] = {}
    col = _InMemoryAsyncCollection(store)

    miss = asyncio.run(
        col.replace_one({"submission_id": "s1", "tool": "exif"}, {"v": 1}, upsert=False)
    )
    assert miss.matched_count == 0
    assert miss.modified_count == 0
    assert miss.upserted_id is None
    assert store == {}

    upserted = asyncio.run(
        col.replace_one(
            {"submission_id": "s1", "tool": "exif"},
            {"submission_id": "s1", "tool": "exif", "status": "error"},
            upsert=True,
        )
    )
    assert upserted.matched_count == 0
    assert upserted.modified_count == 0
    assert upserted.upserted_id is not None
    assert len(store) == 1

    replaced = asyncio.run(
        col.replace_one(
            {"submission_id": "s1", "tool": "exif"},
            {"submission_id": "s1", "tool": "exif", "status": "ok"},
            upsert=True,
        )
    )
    assert replaced.matched_count == 1
    assert replaced.modified_count == 1
    assert replaced.upserted_id is None
    saved = next(iter(store.values()))
    assert saved["_id"] == upserted.upserted_id
    assert saved["status"] == "ok"
