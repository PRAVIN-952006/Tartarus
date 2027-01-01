"""Unit and real-Redis integration tests for SSE live progress (Issue #218)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import redis.asyncio as aioredis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from redis import Redis
from redis.exceptions import RedisError

from app.api.deps import get_submission_repository, get_tool_result_repository
from app.api.events import get_event_subscriber
from app.api.events import router as events_router
from app.api.submissions import router as submissions_router
from app.config import settings
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.main import app
from app.middleware import ratelimit
from app.models import Submission, ToolResult
from app.services.events import (
    format_sse,
    publish_submission_event,
    submission_events_channel,
    subscribe_submission_events,
)
from app.workers.analysis import process_submission


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    """Parse raw text/event-stream body into a list of structured frames."""
    frames: list[dict[str, Any]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {}
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith(":"):
                frame.setdefault("comments", []).append(line[1:].strip())
            elif line.startswith("event:"):
                frame["event"] = line.split(":", 1)[1].strip()
            elif line.startswith("id:"):
                frame["id"] = line.split(":", 1)[1].strip()
            elif line.startswith("retry:"):
                frame["retry"] = int(line.split(":", 1)[1].strip())
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            frame["data"] = json.loads("\n".join(data_lines))
        frames.append(frame)
    return frames


class _FakeSubmissionRepo:
    def __init__(self, items: dict[str, Submission] | None = None) -> None:
        self._items: dict[str, Submission] = dict(items or {})

    async def get(self, submission_id: str) -> Submission | None:
        return self._items.get(submission_id)


class _FakeToolResultRepo:
    def __init__(self, items: dict[str, list[ToolResult]] | None = None) -> None:
        self._items: dict[str, list[ToolResult]] = {
            k: list(v) for k, v in (items or {}).items()
        }

    async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
        return list(self._items.get(submission_id, []))


class _FakePubSub:
    """In-memory Pub/Sub double that tracks open/closed subscriptions."""

    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for msg in messages or []:
            self._queue.put_nowait(msg)
        self.closed = False

    def push(self, event: str, data: dict[str, Any]) -> None:
        self._queue.put_nowait(
            {
                "type": "message",
                "data": json.dumps({"event": event, "data": data}),
            }
        )

    async def get_message(
        self,
        *,
        ignore_subscribe_messages: bool = True,
        timeout: float = 0.5,
    ) -> dict[str, Any] | None:
        del ignore_subscribe_messages
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=min(timeout, 0.05))
        except TimeoutError:
            return None


def _make_submission(
    submission_id: str = "sub-1",
    *,
    status: str = "running",
    planned_analyzers: int = 3,
    expires_delta: timedelta = timedelta(hours=2),
) -> Submission:
    now = datetime.now(UTC)
    expires_at = now + expires_delta
    created_at = (
        expires_at - timedelta(minutes=10)
        if expires_delta.total_seconds() <= 0
        else now
    )
    return Submission(
        id=submission_id,
        filename="sample.png",
        mime="image/png",
        size=1234,
        sha256="a" * 64,
        status=status,
        planned_analyzers=planned_analyzers,
        created_at=created_at,
        expires_at=expires_at,
    )


def _make_tool_result(
    submission_id: str = "sub-1",
    tool: str = "exif",
    status: str = "ok",
) -> ToolResult:
    return ToolResult(
        submission_id=submission_id,
        tool=tool,
        status=status,
        summary=f"{tool} complete",
        output={"ok": tool},
        duration_ms=42,
    )


def _override_repos(
    sub_repo: _FakeSubmissionRepo,
    tool_repo: _FakeToolResultRepo,
    subscriber_factory: Any,
) -> None:
    app.dependency_overrides[get_submission_repository] = lambda: sub_repo
    app.dependency_overrides[get_tool_result_repository] = lambda: tool_repo
    app.dependency_overrides[get_event_subscriber] = lambda: subscriber_factory


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def test_event_stream_reconnects_share_the_read_quota(monkeypatch):
    redis_url = _require_or_skip_redis()
    monkeypatch.setattr(ratelimit, "KEY_PREFIX", uuid4().hex)
    config = settings.model_copy(update={"redis_url": redis_url, "read_rate_limit": "3/minute"})
    api = FastAPI()
    api.include_router(events_router, prefix="/api")
    api.include_router(submissions_router, prefix="/api")
    api.add_middleware(ratelimit.RateLimitMiddleware, config=config)
    sub = _make_submission(status="completed")
    submissions = _FakeSubmissionRepo({sub.id: sub})
    api.dependency_overrides[get_submission_repository] = lambda: submissions
    api.dependency_overrides[get_tool_result_repository] = lambda: _FakeToolResultRepo()
    attempts = []

    @asynccontextmanager
    async def tracked_subscription(submission_id):
        attempts.append(submission_id)
        async with (
            aioredis.from_url(redis_url) as client,
            subscribe_submission_events(submission_id, redis_client=client) as pubsub,
        ):
            yield pubsub

    api.dependency_overrides[get_event_subscriber] = lambda: tracked_subscription
    path = f"/api/submissions/{sub.id}"
    with TestClient(api) as client:
        assert client.get(path).status_code == 200
        for headers in ({}, {"Last-Event-ID": f"{sub.id}:snapshot:1"}):
            with client.stream("GET", path + "/events", headers=headers) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                frames = _parse_sse_frames(response.read().decode())
                assert [f["event"] for f in frames if "event" in f] == ["snapshot", "done"]
        assert attempts == [sub.id, sub.id]
        blocked = client.get(path + "/events", headers={"Last-Event-ID": f"{sub.id}:done:2"})
        assert blocked.status_code == 429
        assert blocked.json()["scope"] == "reads"
        assert int(blocked.headers["Retry-After"]) > 0
        assert attempts == [sub.id, sub.id]


def test_format_sse_frame() -> None:
    frame = format_sse(
        "progress",
        {"submission_id": "sub-1", "progress": 50},
        event_id="sub-1:1",
        retry_ms=2000,
    )
    assert frame.endswith("\n\n")
    parsed = _parse_sse_frames(frame)
    assert len(parsed) == 1
    assert parsed[0]["retry"] == 2000
    assert parsed[0]["id"] == "sub-1:1"
    assert parsed[0]["event"] == "progress"
    assert parsed[0]["data"] == {"submission_id": "sub-1", "progress": 50}


def test_sse_returns_404_for_unknown_submission() -> None:
    sub_repo = _FakeSubmissionRepo()
    tool_repo = _FakeToolResultRepo()

    @asynccontextmanager
    async def unused_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        yield _FakePubSub()

    _override_repos(sub_repo, tool_repo, unused_sub)
    client = TestClient(app)
    res = client.get("/api/submissions/does-not-exist/events")
    assert res.status_code == 404


def test_sse_expired_submission_emits_expired_and_closes() -> None:
    sub = _make_submission("sub-exp", status="running", expires_delta=timedelta(minutes=-5))
    sub_repo = _FakeSubmissionRepo({sub.id: sub})
    tool_repo = _FakeToolResultRepo()

    @asynccontextmanager
    async def unused_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        yield _FakePubSub()

    _override_repos(sub_repo, tool_repo, unused_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub.id}/events")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    frames = _parse_sse_frames(res.text)
    assert len(frames) == 1
    assert frames[0]["event"] == "expired"
    assert frames[0]["data"]["status"] == "expired"


def test_sse_completed_submission_emits_snapshot_and_done_then_closes() -> None:
    sub = _make_submission("sub-done", status="completed", planned_analyzers=2)
    r1 = _make_tool_result(sub.id, "exif")
    r2 = _make_tool_result(sub.id, "strings")
    sub_repo = _FakeSubmissionRepo({sub.id: sub})
    tool_repo = _FakeToolResultRepo({sub.id: [r1, r2]})

    closed_count = 0

    @asynccontextmanager
    async def tracked_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        nonlocal closed_count
        ps = _FakePubSub()
        try:
            yield ps
        finally:
            ps.closed = True
            closed_count += 1

    _override_repos(sub_repo, tool_repo, tracked_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "done"]
    assert frames[0]["data"]["status"] == "done"
    assert frames[0]["data"]["progress"] == 100
    assert len(frames[0]["data"]["results"]) == 2
    assert closed_count == 1


def test_sse_streams_live_events_deduplicates_and_scopes_to_submission() -> None:
    sub = _make_submission("sub-live", status="running", planned_analyzers=3)
    existing = _make_tool_result(sub.id, "exif")
    second = _make_tool_result(sub.id, "strings")
    third = _make_tool_result(sub.id, "zsteg")

    sub_done = _make_submission(sub.id, status="completed", planned_analyzers=3)

    class _LiveSeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub.id: sub})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_done if self.calls >= 3 else sub

    sub_repo = _LiveSeqSubRepo()
    tool_repo = _FakeToolResultRepo({sub.id: [existing]})

    pubsub = _FakePubSub()
    # Duplicate of tool already in snapshot (must be suppressed)
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub.id,
            "status": "running",
            "progress": 33,
            "completed_tools": 1,
            "total_tools": 3,
            "result": existing.model_dump(mode="json"),
        },
    )
    # Cross-submission noise (must be ignored)
    pubsub.push(
        "tool_finished",
        {
            "submission_id": "other-submission",
            "status": "running",
            "progress": 50,
            "completed_tools": 1,
            "total_tools": 2,
            "result": _make_tool_result("other-submission", "steghide").model_dump(
                mode="json"
            ),
        },
    )
    # Genuine live tool completions + done
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub.id,
            "status": "running",
            "progress": 66,
            "completed_tools": 2,
            "total_tools": 3,
            "result": second.model_dump(mode="json"),
        },
    )
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub.id,
            "status": "running",
            "progress": 99,
            "completed_tools": 3,
            "total_tools": 3,
            "result": third.model_dump(mode="json"),
        },
    )
    pubsub.push(
        "done",
        {
            "submission_id": sub.id,
            "status": "done",
            "progress": 100,
            "completed_tools": 3,
            "total_tools": 3,
        },
    )

    @asynccontextmanager
    async def live_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, live_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == [
        "snapshot",
        "tool_finished",
        "tool_finished",
        "snapshot",
        "done",
    ]
    assert [r["tool"] for r in frames[0]["data"]["results"]] == ["exif"]
    assert frames[1]["data"]["result"]["tool"] == "strings"
    assert frames[2]["data"]["result"]["tool"] == "zsteg"
    assert pubsub.closed is True


def test_sse_reconnect_recovers_missed_results_without_duplicates() -> None:
    sub = _make_submission("sub-recon", status="running", planned_analyzers=3)
    t1 = _make_tool_result(sub.id, "exif")
    t2 = _make_tool_result(sub.id, "strings")
    t3 = _make_tool_result(sub.id, "bitplanes")

    # During disconnect, t2 finished and was persisted to DB.
    sub_done = _make_submission(sub.id, status="completed", planned_analyzers=3)

    class _ReconSeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub.id: sub})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_done if self.calls >= 3 else sub

    sub_repo = _ReconSeqSubRepo()
    tool_repo = _FakeToolResultRepo({sub.id: [t1, t2]})

    pubsub = _FakePubSub()
    # Replay of t2 arriving right after reconnect should be deduplicated.
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub.id,
            "status": "running",
            "progress": 66,
            "completed_tools": 2,
            "total_tools": 3,
            "result": t2.model_dump(mode="json"),
        },
    )
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub.id,
            "status": "running",
            "progress": 99,
            "completed_tools": 3,
            "total_tools": 3,
            "result": t3.model_dump(mode="json"),
        },
    )
    pubsub.push(
        "done",
        {
            "submission_id": sub.id,
            "status": "done",
            "progress": 100,
            "completed_tools": 3,
            "total_tools": 3,
        },
    )

    @asynccontextmanager
    async def reconnect_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        yield pubsub

    _override_repos(sub_repo, tool_repo, reconnect_sub)
    client = TestClient(app)
    res = client.get(
        f"/api/submissions/{sub.id}/events",
        headers={"Last-Event-ID": f"{sub.id}:tool_finished:1"},
    )
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    snapshot_tools = [r["tool"] for r in frames[0]["data"]["results"]]
    live_tools = [
        f["data"]["result"]["tool"] for f in frames if f["event"] == "tool_finished"
    ]
    assert snapshot_tools == ["exif", "strings"]
    assert live_tools == ["bitplanes"]


def test_sse_db_check_emits_final_snapshot_and_closes_when_done_event_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Redis drops the done event, periodic DB checks emit a final snapshot and close."""
    import app.api.events as events_api

    monkeypatch.setattr(events_api, "DB_TERMINAL_CHECK_INTERVAL_SECONDS", 0.05)

    sub_running = _make_submission("sub-lost-done", status="running", planned_analyzers=2)
    sub_done = _make_submission("sub-lost-done", status="completed", planned_analyzers=2)
    t1 = _make_tool_result(sub_running.id, "exif")
    t2 = _make_tool_result(sub_running.id, "strings")

    class _TransitioningSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            if self.calls >= 3:
                return sub_done
            return sub_running

    class _TransitioningToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [t1]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            if self.calls >= 2:
                return [t1, t2]
            return [t1]

    sub_repo = _TransitioningSubRepo()
    tool_repo = _TransitioningToolRepo()
    pubsub = _FakePubSub()

    @asynccontextmanager
    async def silent_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, silent_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "snapshot", "done"]
    assert [r["tool"] for r in frames[0]["data"]["results"]] == ["exif"]
    assert [r["tool"] for r in frames[1]["data"]["results"]] == ["exif", "strings"]
    assert frames[1]["data"]["status"] == "done"
    assert frames[1]["data"]["progress"] == 100
    assert frames[2]["data"]["status"] == "done"
    assert pubsub.closed is True


def test_sse_db_check_emits_final_snapshot_and_closes_when_failed_event_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Redis drops the failed event, periodic DB checks emit a final snapshot and close."""
    import app.api.events as events_api

    monkeypatch.setattr(events_api, "DB_TERMINAL_CHECK_INTERVAL_SECONDS", 0.05)

    sub_running = _make_submission("sub-lost-fail", status="running", planned_analyzers=2)
    sub_failed = _make_submission("sub-lost-fail", status="failed", planned_analyzers=2)

    class _FailingSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_failed if self.calls >= 3 else sub_running

    sub_repo = _FailingSubRepo()
    tool_repo = _FakeToolResultRepo({sub_running.id: []})
    pubsub = _FakePubSub()

    @asynccontextmanager
    async def silent_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, silent_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "snapshot", "failed"]
    assert frames[1]["data"]["status"] == "failed"
    assert frames[2]["data"]["status"] == "failed"
    assert pubsub.closed is True


def test_sse_recovers_dropped_tool_finished_via_final_snapshot_before_done() -> None:
    """If a tool_finished publish is dropped before done, a final DB snapshot recovers it."""
    sub_running = _make_submission("sub-dropped-done", status="running", planned_analyzers=2)
    sub_done = _make_submission("sub-dropped-done", status="completed", planned_analyzers=2)
    t1 = _make_tool_result(sub_running.id, "exif")
    t2 = _make_tool_result(sub_running.id, "strings")

    class _SeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            # 1: initial endpoint check, 2: post-subscribe snapshot, 3: pre-done final snapshot
            return sub_done if self.calls >= 3 else sub_running

    class _SeqToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [t1]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            # 1: initial snapshot only has t1; 2: final DB snapshot has both t1 and t2
            return [t1, t2] if self.calls >= 2 else [t1]

    sub_repo = _SeqSubRepo()
    tool_repo = _SeqToolRepo()
    pubsub = _FakePubSub()
    # Intermediate tool_finished for t2 ("strings") was dropped; only done reaches Pub/Sub.
    pubsub.push(
        "done",
        {
            "submission_id": sub_running.id,
            "status": "done",
            "progress": 100,
            "completed_tools": 2,
            "total_tools": 2,
        },
    )

    @asynccontextmanager
    async def dropped_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, dropped_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "snapshot", "done"]
    assert [r["tool"] for r in frames[0]["data"]["results"]] == ["exif"]
    assert [r["tool"] for r in frames[1]["data"]["results"]] == ["exif", "strings"]
    assert frames[1]["data"]["status"] == "done"
    assert frames[1]["data"]["completed_tools"] == 2
    assert frames[1]["data"]["progress"] == 100
    assert frames[2]["data"]["status"] == "done"
    assert pubsub.closed is True


def test_sse_recovers_dropped_tool_finished_via_final_snapshot_before_failed() -> None:
    """If a tool_finished publish is dropped before failed, a final DB snapshot recovers it."""
    sub_running = _make_submission("sub-dropped-fail", status="running", planned_analyzers=2)
    sub_failed = _make_submission("sub-dropped-fail", status="failed", planned_analyzers=2)
    t1 = _make_tool_result(sub_running.id, "exif")
    t2 = _make_tool_result(sub_running.id, "strings", status="error")

    class _SeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_failed if self.calls >= 3 else sub_running

    class _SeqToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [t1]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            return [t1, t2] if self.calls >= 2 else [t1]

    sub_repo = _SeqSubRepo()
    tool_repo = _SeqToolRepo()
    pubsub = _FakePubSub()
    # Intermediate tool_finished for t2 was dropped; only failed reaches Pub/Sub.
    pubsub.push(
        "failed",
        {
            "submission_id": sub_running.id,
            "status": "failed",
            "progress": 50,
            "completed_tools": 2,
            "total_tools": 2,
        },
    )

    @asynccontextmanager
    async def dropped_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, dropped_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "snapshot", "failed"]
    assert [r["tool"] for r in frames[0]["data"]["results"]] == ["exif"]
    assert [r["tool"] for r in frames[1]["data"]["results"]] == ["exif", "strings"]
    assert frames[1]["data"]["status"] == "failed"
    assert frames[2]["data"]["status"] == "failed"
    assert pubsub.closed is True


def test_sse_emits_only_expired_when_submission_expires_before_initial_snapshot() -> None:
    """If a submission expires between initial lookup and post-subscribe snapshot, only expired is sent."""
    sub_running = _make_submission("sub-exp-race", status="running", planned_analyzers=2)
    sub_expired = _make_submission(
        "sub-exp-race",
        status="running",
        planned_analyzers=2,
        expires_delta=timedelta(minutes=-1),
    )
    t1 = _make_tool_result(sub_running.id, "exif")

    class _ExpiringSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_running if self.calls == 1 else sub_expired

    sub_repo = _ExpiringSubRepo()
    tool_repo = _FakeToolResultRepo({sub_running.id: [t1]})
    pubsub = _FakePubSub()

    @asynccontextmanager
    async def tracked_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, tracked_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["expired"]
    assert frames[0]["data"]["status"] == "expired"
    assert frames[0]["data"]["completed_tools"] == 0
    assert frames[0]["data"]["total_tools"] == 0
    assert pubsub.closed is True


def test_sse_emits_only_expired_on_redis_fallback_when_submission_expired() -> None:
    """If Redis fails and the submission expired before the fallback lookup, only expired is sent."""
    sub_running = _make_submission("sub-exp-fallback", status="running", planned_analyzers=2)
    sub_expired = _make_submission(
        "sub-exp-fallback",
        status="expired",
        planned_analyzers=2,
        expires_delta=timedelta(minutes=-1),
    )
    t1 = _make_tool_result(sub_running.id, "exif")

    class _ExpiringSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_running if self.calls == 1 else sub_expired

    sub_repo = _ExpiringSubRepo()
    tool_repo = _FakeToolResultRepo({sub_running.id: [t1]})

    @asynccontextmanager
    async def failing_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        raise RedisError("redis connection failed")
        yield _FakePubSub()  # pragma: no cover

    _override_repos(sub_repo, tool_repo, failing_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["expired"]
    assert frames[0]["data"]["status"] == "expired"
    assert frames[0]["data"]["completed_tools"] == 0
    assert frames[0]["data"]["total_tools"] == 0


def test_sse_allows_changed_tool_result_on_retry_while_filtering_identical_duplicates() -> None:
    """Retried analyzer results (error -> ok) stream live before done while identical duplicates are suppressed."""
    sub_running = _make_submission("sub-retry", status="running", planned_analyzers=2)
    sub_done = _make_submission("sub-retry", status="completed", planned_analyzers=2)
    failed_exif = ToolResult(
        submission_id=sub_running.id,
        tool="exif",
        status="error",
        summary="exif timed out",
        output={"error": "timeout"},
        duration_ms=5000,
    )
    ok_exif = ToolResult(
        submission_id=sub_running.id,
        tool="exif",
        status="ok",
        summary="exif succeeded on retry",
        output={"ok": "exif"},
        duration_ms=35,
    )

    class _SeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            return sub_done if self.calls >= 3 else sub_running

    class _SeqToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [failed_exif]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            return [ok_exif] if self.calls >= 2 else [failed_exif]

    sub_repo = _SeqSubRepo()
    tool_repo = _SeqToolRepo()
    pubsub = _FakePubSub()

    # 1. Identical duplicate of the initial failed result -> must be suppressed.
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub_running.id,
            "status": "running",
            "progress": 50,
            "completed_tools": 1,
            "total_tools": 2,
            "result": failed_exif.model_dump(mode="json"),
        },
    )
    # 2. Retry succeeds with changed result -> must pass through before done.
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub_running.id,
            "status": "running",
            "progress": 50,
            "completed_tools": 1,
            "total_tools": 2,
            "result": ok_exif.model_dump(mode="json"),
        },
    )
    # 3. Identical duplicate of the updated ok result -> must be suppressed.
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub_running.id,
            "status": "running",
            "progress": 50,
            "completed_tools": 1,
            "total_tools": 2,
            "result": ok_exif.model_dump(mode="json"),
        },
    )
    pubsub.push(
        "done",
        {
            "submission_id": sub_running.id,
            "status": "done",
            "progress": 100,
            "completed_tools": 1,
            "total_tools": 2,
        },
    )

    @asynccontextmanager
    async def retry_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, retry_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == [
        "snapshot",
        "tool_finished",
        "snapshot",
        "done",
    ]
    assert frames[0]["data"]["results"][0]["status"] == "error"
    assert frames[1]["data"]["result"]["tool"] == "exif"
    assert frames[1]["data"]["result"]["status"] == "ok"
    assert frames[1]["data"]["result"]["summary"] == "exif succeeded on retry"
    assert frames[2]["data"]["results"][0]["status"] == "ok"
    assert frames[3]["data"]["status"] == "done"
    assert pubsub.closed is True


def test_sse_emits_expired_on_live_event_after_expiry_without_idle_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active stream checks expires_at before forwarding live events using a deterministic clock."""
    import app.api.events as events_api

    base_now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    clock = [base_now]
    monkeypatch.setattr(events_api, "_utcnow", lambda: clock[0])

    sub = _make_submission("sub-active-exp", status="running", planned_analyzers=2)
    sub.expires_at = base_now + timedelta(seconds=60)
    t1 = _make_tool_result(sub.id, "exif")
    sub_repo = _FakeSubmissionRepo({sub.id: sub})
    tool_repo = _FakeToolResultRepo({sub.id: []})

    class _ControlledClockPubSub(_FakePubSub):
        async def get_message(
            self,
            ignore_subscribe_messages: bool = True,
            timeout: float = 0.5,
        ) -> dict[str, Any] | None:
            # Advance controlled clock past expires_at and return a live tool_finished directly (never None).
            clock[0] = base_now + timedelta(seconds=61)
            return {
                "type": "message",
                "data": json.dumps(
                    {
                        "event": "tool_finished",
                        "data": {
                            "submission_id": sub.id,
                            "status": "running",
                            "progress": 50,
                            "completed_tools": 1,
                            "total_tools": 2,
                            "result": t1.model_dump(mode="json"),
                        },
                    }
                ),
            }

    pubsub = _ControlledClockPubSub()

    @asynccontextmanager
    async def controlled_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, controlled_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == ["snapshot", "expired"]
    assert frames[1]["data"]["status"] == "expired"
    assert frames[1]["data"]["completed_tools"] == 0
    assert frames[1]["data"]["total_tools"] == 0
    assert pubsub.closed is True


@pytest.mark.parametrize(
    "path_name",
    ["initial", "terminal", "idle_recovery", "redis_fallback"],
)
def test_sse_emits_expired_when_submission_expires_during_tool_query(
    monkeypatch: pytest.MonkeyPatch,
    path_name: str,
) -> None:
    """All four snapshot paths recheck expiry after tools.list_for_submission() before emitting."""
    import app.api.events as events_api

    base_now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    clock = [base_now]
    monkeypatch.setattr(events_api, "_utcnow", lambda: clock[0])

    sub_running = _make_submission(f"sub-race-{path_name}", status="running", planned_analyzers=2)
    sub_running.expires_at = base_now + timedelta(seconds=60)
    sub_done = _make_submission(f"sub-race-{path_name}", status="completed", planned_analyzers=2)
    sub_done.expires_at = base_now + timedelta(seconds=60)
    t1 = _make_tool_result(sub_running.id, "exif")

    expire_on_tool_call = 1 if path_name in {"initial", "redis_fallback"} else 2

    class _ExpiringToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [t1]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            if self.calls == expire_on_tool_call:
                clock[0] = base_now + timedelta(seconds=61)
            return [t1]

    class _TransitionSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            if path_name in {"terminal", "idle_recovery"} and self.calls >= 3:
                return sub_done
            return sub_running

    sub_repo = _TransitionSubRepo()
    tool_repo = _ExpiringToolRepo()
    pubsub = _FakePubSub()

    if path_name == "terminal":
        pubsub.push(
            "done",
            {
                "submission_id": sub_running.id,
                "status": "done",
                "progress": 100,
                "completed_tools": 1,
                "total_tools": 2,
            },
        )
    elif path_name == "idle_recovery":
        monkeypatch.setattr(events_api, "DB_TERMINAL_CHECK_INTERVAL_SECONDS", 0.0)
        monkeypatch.setattr(events_api, "PUBSUB_POLL_TIMEOUT_SECONDS", 0.01)

    @asynccontextmanager
    async def path_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        if path_name == "redis_fallback":
            raise RedisError("redis connection failed")
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, path_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)

    if path_name in {"initial", "redis_fallback"}:
        assert [f["event"] for f in frames] == ["expired"]
    else:
        assert [f["event"] for f in frames] == ["snapshot", "expired"]

    assert frames[-1]["data"]["status"] == "expired"
    assert frames[-1]["data"]["completed_tools"] == 0
    assert frames[-1]["data"]["total_tools"] == 0
    if path_name != "redis_fallback":
        assert pubsub.closed is True


def test_sse_ignores_stale_failed_event_during_active_retry_and_delivers_next_result() -> None:
    """A delayed failed event from an earlier attempt is ignored while DB shows active retry."""
    sub_running = _make_submission("sub-stale-fail", status="running", planned_analyzers=2)
    sub_done = _make_submission("sub-stale-fail", status="completed", planned_analyzers=2)
    t1 = _make_tool_result(sub_running.id, "exif")
    t2 = _make_tool_result(sub_running.id, "strings")

    class _RetrySeqSubRepo(_FakeSubmissionRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: sub_running})
            self.calls = 0

        async def get(self, submission_id: str) -> Submission | None:
            self.calls += 1
            # Calls 1 & 2: initial + post-subscribe snapshot -> running
            # Call 3: DB check for stale failed event -> still running (retry active)
            # Call 4+: DB check for genuine done event -> completed
            return sub_done if self.calls >= 4 else sub_running

    class _RetrySeqToolRepo(_FakeToolResultRepo):
        def __init__(self) -> None:
            super().__init__({sub_running.id: [t1]})
            self.calls = 0

        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            self.calls += 1
            return [t1, t2] if self.calls >= 2 else [t1]

    sub_repo = _RetrySeqSubRepo()
    tool_repo = _RetrySeqToolRepo()
    pubsub = _FakePubSub()

    # 1. Delayed failed event from a previous attempt while DB is already retrying (running).
    pubsub.push(
        "failed",
        {
            "submission_id": sub_running.id,
            "status": "failed",
            "progress": 50,
            "completed_tools": 1,
            "total_tools": 2,
        },
    )
    # 2. Retry's next tool_finished event must still be delivered live.
    pubsub.push(
        "tool_finished",
        {
            "submission_id": sub_running.id,
            "status": "running",
            "progress": 99,
            "completed_tools": 2,
            "total_tools": 2,
            "result": t2.model_dump(mode="json"),
        },
    )
    # 3. Genuine done event once retry completes in DB.
    pubsub.push(
        "done",
        {
            "submission_id": sub_running.id,
            "status": "done",
            "progress": 100,
            "completed_tools": 2,
            "total_tools": 2,
        },
    )

    @asynccontextmanager
    async def retry_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
        try:
            yield pubsub
        finally:
            pubsub.closed = True

    _override_repos(sub_repo, tool_repo, retry_sub)
    client = TestClient(app)
    res = client.get(f"/api/submissions/{sub_running.id}/events")
    assert res.status_code == 200
    frames = _parse_sse_frames(res.text)
    assert [f["event"] for f in frames] == [
        "snapshot",
        "tool_finished",
        "snapshot",
        "done",
    ]
    assert frames[1]["data"]["result"]["tool"] == "strings"
    assert [r["tool"] for r in frames[2]["data"]["results"]] == ["exif", "strings"]
    assert frames[3]["data"]["status"] == "done"
    assert pubsub.closed is True


def test_twenty_concurrent_sse_streams_release_all_subscriptions() -> None:
    async def _run() -> None:
        sub = _make_submission("sub-20tabs", status="running", planned_analyzers=1)
        sub_done = _make_submission("sub-20tabs", status="completed", planned_analyzers=1)

        class _ConcurrentSubRepo(_FakeSubmissionRepo):
            def __init__(self) -> None:
                super().__init__({sub.id: sub})
                self.calls = 0

            async def get(self, submission_id: str) -> Submission | None:
                self.calls += 1
                # First 40 lookups (initial + post-subscribe for 20 tabs) see running;
                # terminal validation lookups see completed.
                return sub_done if self.calls > 40 else sub

        sub_repo = _ConcurrentSubRepo()
        tool_repo = _FakeToolResultRepo({sub.id: []})

        active_subscriptions = 0
        peak_subscriptions = 0

        @asynccontextmanager
        async def counted_sub(_sid: str) -> AsyncIterator[_FakePubSub]:
            nonlocal active_subscriptions, peak_subscriptions
            ps = _FakePubSub()
            ps.push(
                "done",
                {
                    "submission_id": sub.id,
                    "status": "done",
                    "progress": 100,
                    "completed_tools": 1,
                    "total_tools": 1,
                },
            )
            active_subscriptions += 1
            peak_subscriptions = max(peak_subscriptions, active_subscriptions)
            try:
                await asyncio.sleep(0.02)
                yield ps
            finally:
                active_subscriptions -= 1

        _override_repos(sub_repo, tool_repo, counted_sub)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            responses = await asyncio.gather(
                *(client.get(f"/api/submissions/{sub.id}/events") for _ in range(20))
            )

        assert len(responses) == 20
        assert all(r.status_code == 200 for r in responses)
        assert peak_subscriptions > 0
        assert active_subscriptions == 0

    asyncio.run(_run())


def test_worker_publishes_progress_tool_finished_and_done(tmp_path: Path) -> None:
    async def _run() -> None:
        sub = _make_submission("sub-worker", status="queued", planned_analyzers=0)
        img_path = tmp_path / f"{sub.sha256}.bin"
        Image.new("RGB", (4, 4), color=(10, 20, 30)).save(img_path, format="PNG")

        class _MemCollection:
            def __init__(self) -> None:
                self.docs: dict[str, dict[str, Any]] = {}

            async def find_one(
                self, query: dict[str, Any], projection: dict[str, int] | None = None
            ) -> dict[str, Any] | None:
                del projection
                for doc in self.docs.values():
                    if all(doc.get(k) == v for k, v in query.items()):
                        return dict(doc)
                return None

            def find(self, query: dict[str, Any]) -> Any:
                matches = [
                    dict(doc)
                    for doc in self.docs.values()
                    if all(doc.get(k) == v for k, v in query.items())
                ]

                class _Cursor:
                    def sort(self, _field: str, _direction: int) -> _Cursor:
                        return self

                    def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
                        async def _gen() -> AsyncIterator[dict[str, Any]]:
                            for item in matches:
                                yield item

                        return _gen()

                return _Cursor()

            async def insert_one(self, document: dict[str, Any]) -> None:
                key = str(document.get("_id") or len(self.docs))
                self.docs[key] = dict(document)

            async def replace_one(
                self,
                query: dict[str, Any],
                document: dict[str, Any],
                upsert: bool = False,
            ) -> Any:
                for key, existing in self.docs.items():
                    if all(existing.get(k) == v for k, v in query.items()):
                        self.docs[key] = dict(document)

                        class _Res:
                            matched_count = 1
                            modified_count = 1

                        return _Res()
                if upsert:
                    key = str(document.get("_id") or f"u-{len(self.docs)}")
                    self.docs[key] = dict(document)
                return type("_Res", (), {"matched_count": 0, "modified_count": 0})()

            async def update_one(
                self,
                query: dict[str, Any],
                update: dict[str, Any],
            ) -> Any:
                for key, existing in self.docs.items():
                    match = True
                    for k, v in query.items():
                        if isinstance(v, dict) and "$in" in v:
                            if existing.get(k) not in v["$in"]:
                                match = False
                                break
                        elif existing.get(k) != v:
                            match = False
                            break
                    if match:
                        updated = dict(existing)
                        updated.update(update.get("$set", {}))
                        self.docs[key] = updated
                        return type("_Res", (), {"matched_count": 1, "modified_count": 1})()
                return type("_Res", (), {"matched_count": 0, "modified_count": 0})()

        class _MemDB:
            def __init__(self) -> None:
                self._cols = {
                    "submissions": _MemCollection(),
                    "tool_results": _MemCollection(),
                }

            def __getitem__(self, name: str) -> _MemCollection:
                return self._cols[name]

        db = _MemDB()
        sub_repo = SubmissionRepository(db)  # type: ignore[arg-type]
        tool_repo = ToolResultRepository(db)  # type: ignore[arg-type]
        await sub_repo.add(sub)

        published: list[tuple[str, str, dict[str, Any]]] = []

        async def capture_event(
            submission_id: str, event: str, payload: dict[str, Any]
        ) -> bool:
            published.append((submission_id, event, dict(payload)))
            return True

        class _FastAnalyzer:
            name = "fast_dummy"
            supported_mimes = frozenset({"image/png"})
            timeout_seconds = 5

            def supports(self, mime: str) -> bool:
                return mime in self.supported_mimes

        def _fast_runner(analyzer: Any, _ctx: Any, _timeout: float) -> dict[str, Any]:
            return {
                "tool": analyzer.name,
                "status": "ok",
                "summary": "fast_dummy complete",
                "output": {"ok": analyzer.name},
                "duration_ms": 12,
            }

        final = await process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            analyzers=[_FastAnalyzer()],
            upload_dir=tmp_path,
            runner=_fast_runner,
            event_publisher=capture_event,
        )

        assert final is not None
        assert final.status == "completed"
        assert [ev for _, ev, _ in published] == ["progress", "tool_finished", "done"]
        assert all(sid == sub.id for sid, _, _ in published)
        assert published[1][2]["result"]["tool"] == "fast_dummy"
        assert published[2][2]["progress"] == 100

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Real Redis Pub/Sub Integration Tests (mandatory in CI)
# ---------------------------------------------------------------------------


def _require_or_skip_redis() -> str:
    redis_url = os.environ.get("REDIS_URL") or settings.redis_url
    require_redis = os.environ.get("TARTARUS_REQUIRE_REDIS_TESTS", "").lower() in {
        "1",
        "true",
        "yes",
    }
    client = Redis.from_url(
        redis_url, socket_connect_timeout=1.0, socket_timeout=1.0
    )
    try:
        client.ping()
    except (RedisError, OSError) as exc:
        if require_redis:
            pytest.fail(
                f"TARTARUS_REQUIRE_REDIS_TESTS=1 but Redis at {redis_url} is unreachable: {exc}"
            )
        pytest.skip(f"Redis not available locally at {redis_url}: {exc}")
    finally:
        client.close()
    return redis_url


@pytest.mark.integration
def test_redis_pubsub_end_to_end_and_no_leaked_subscribers_20_tabs() -> None:
    """Verify real Redis Pub/Sub delivery and zero leaked subscribers across 20 clients."""
    redis_url = _require_or_skip_redis()

    async def _run() -> None:
        submission_id = f"sse-int-{uuid4().hex[:10]}"
        channel = submission_events_channel(submission_id)

        client = aioredis.from_url(redis_url, decode_responses=True, max_connections=64)
        try:
            ready = asyncio.Event()
            release = asyncio.Event()
            received_counts: list[int] = []
            opened = 0

            async def open_tab() -> None:
                nonlocal opened
                async with subscribe_submission_events(
                    submission_id, redis_client=client
                ) as pubsub:
                    opened += 1
                    if opened == 20:
                        ready.set()
                    await release.wait()
                    msg = None
                    for _ in range(5):
                        msg = await pubsub.get_message(
                            ignore_subscribe_messages=True, timeout=0.5
                        )
                        if msg is not None:
                            break
                    received_counts.append(1 if msg is not None else 0)

            tasks = [asyncio.create_task(open_tab()) for _ in range(20)]
            await asyncio.wait_for(ready.wait(), timeout=5.0)

            numsub_before = dict(await client.pubsub_numsub(channel))
            assert numsub_before.get(channel, 0) == 20

            ok = await publish_submission_event(
                submission_id,
                "tool_finished",
                {
                    "submission_id": submission_id,
                    "status": "running",
                    "progress": 50,
                    "completed_tools": 1,
                    "total_tools": 2,
                    "result": _make_tool_result(submission_id, "exif").model_dump(
                        mode="json"
                    ),
                },
                redis_url=redis_url,
            )
            assert ok is True

            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
            assert sum(received_counts) == 20

            # After all 20 tabs close, Redis must report 0 subscribers on the channel.
            numsub_after = dict(await client.pubsub_numsub(channel))
            assert numsub_after.get(channel, 0) == 0
        finally:
            await client.aclose()

    asyncio.run(_run())
