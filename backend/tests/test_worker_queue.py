"""Unit and API tests for the RQ worker, timeout/crash isolation, and status endpoint."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bson.errors import InvalidDocument
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_submission_repository, get_tool_result_repository
from app.api.submissions import router as submissions_router
from app.models import Submission, SubmissionStatus, ToolResult
from app.workers.analysis import process_submission, run_analyzer_isolated
from app.workers.analyzer_stub import StubAnalyzerContext, StubAnalyzerResult
from app.workers.queue import JOB_ENTRY_POINT, enqueue_submission


class InMemorySubmissionRepo:
    def __init__(self, initial: list[Submission] | None = None) -> None:
        self.items: dict[str, Submission] = {s.id: s for s in (initial or [])}
        self.status_history: list[SubmissionStatus] = []

    async def get(self, submission_id: str) -> Submission | None:
        return self.items.get(submission_id)

    async def set_status(self, submission_id: str, status: SubmissionStatus) -> bool:
        sub = self.items.get(submission_id)
        if sub is None:
            return False
        sub.status = status
        self.status_history.append(status)
        return True

    async def claim_for_processing(
        self, submission_id: str, planned_analyzers: int
    ) -> bool:
        sub = self.items.get(submission_id)
        if sub is None or sub.status != "queued":
            return False
        sub.status = "running"
        sub.planned_analyzers = planned_analyzers
        self.status_history.append("running")
        return True


class InMemoryToolResultRepo:
    def __init__(self) -> None:
        self.results: list[ToolResult] = []

    async def add(self, result: ToolResult) -> ToolResult:
        self.results.append(result)
        return result

    async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
        return [r for r in self.results if r.submission_id == submission_id]


def _make_submission(
    tmp_path: Path,
    *,
    submission_id: str = "sub-1",
    status: SubmissionStatus = "queued",
    deep: bool = False,
    encrypted_password: str | None = None,
    create_file: bool = True,
) -> Submission:
    sha = "a" * 64
    if create_file:
        (tmp_path / f"{sha}.bin").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    now = datetime.now(UTC)
    return Submission(
        id=submission_id,
        sha256=sha,
        filename="secret.png",
        mime="image/png",
        size=72,
        status=status,
        created_at=now,
        expires_at=now + timedelta(hours=24),
        options={"deep": deep},
        encrypted_password=encrypted_password,
    )


@dataclass
class _FastOkAnalyzer:
    name: str = "fast_ok"
    label: str = "Fast OK"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 5.0

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        return StubAnalyzerResult(
            status="found",
            summary="Hidden comment found",
            output=f"Checked {ctx.file_path.name}",
            files=["fast_ok/out.txt"],
            meta={"bytes": ctx.file_path.stat().st_size},
        )


@dataclass
class _CrashingAnalyzer:
    name: str = "crasher"
    label: str = "Crasher"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 5.0

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        raise RuntimeError("kaboom")


@dataclass
class _SlowAnalyzer:
    name: str = "slow_hang"
    label: str = "Slow Hang"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 0.25

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        time.sleep(5.0)
        return StubAnalyzerResult(status="nothing", summary="Finished")


@dataclass
class _LeakyPasswordAnalyzer:
    name: str = "leaky"
    label: str = "Leaky"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = True
    timeout: float = 5.0

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        return StubAnalyzerResult(
            status="found",
            summary=f"Used {ctx.password} to unlock",
            output=f"pw={ctx.password}",
            files=["bitplanes/r_bit_0.png"],
            meta={"echo": ctx.password},
        )


def _in_process_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
    res = analyzer.run(ctx)
    return {
        "status": res.status,
        "summary": res.summary,
        "output": res.output,
        "files": res.files,
        "meta": res.meta,
    }


def test_process_submission_transitions_queued_running_completed_and_isolates_crashes(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path)
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_CrashingAnalyzer(), _FastOkAnalyzer()],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_in_process_runner,
        )
    )

    assert result_sub is not None
    assert result_sub.status == "completed"
    assert sub_repo.status_history == ["running", "completed"]
    assert len(tool_repo.results) == 2

    by_tool = {r.tool: r for r in tool_repo.results}
    assert by_tool["crasher"].status == "error"
    assert by_tool["fast_ok"].status == "ok"
    assert by_tool["fast_ok"].files == ["fast_ok/out.txt"]


def test_process_submission_redacts_decrypted_password(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path, encrypted_password="encrypted-blob")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_LeakyPasswordAnalyzer()],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_in_process_runner,
            password_decryptor=lambda _: "hunter2-secret",
        )
    )

    assert len(tool_repo.results) == 1
    saved = tool_repo.results[0]
    assert "hunter2-secret" not in saved.summary
    assert "hunter2-secret" not in saved.output["text"]
    assert "hunter2-secret" not in str(saved.output["meta"])
    assert "[redacted]" in saved.summary
    assert saved.files == ["bitplanes/r_bit_0.png"]


def test_process_submission_preserves_file_paths_when_password_matches_filename(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, encrypted_password="enc")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_LeakyPasswordAnalyzer()],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_in_process_runner,
            password_decryptor=lambda _: "bit",
        )
    )

    saved = tool_repo.results[0]
    assert "[redacted]" in saved.summary
    assert saved.files == ["bitplanes/r_bit_0.png"]


def test_process_submission_isolates_bson_serialization_errors(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path)
    sub_repo = InMemorySubmissionRepo([sub])

    class _BsonCheckingToolRepo(InMemoryToolResultRepo):
        async def add(self, result: ToolResult) -> ToolResult:
            if result.output.get("meta", {}).get("$bad"):
                raise InvalidDocument("key '$bad' must not start with '$'")
            return await super().add(result)

    tool_repo = _BsonCheckingToolRepo()

    def _bad_meta_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
        if analyzer.name == "bad_bson":
            return {"status": "found", "summary": "ok", "meta": {"$bad": 1}}
        return _in_process_runner(analyzer, ctx, timeout)

    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_FastOkAnalyzer(name="bad_bson"), _FastOkAnalyzer(name="good_after")],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_bad_meta_runner,
        )
    )

    assert result_sub is not None
    assert result_sub.status == "completed"
    by_tool = {r.tool: r for r in tool_repo.results}
    assert by_tool["bad_bson"].status == "error"
    assert "serialize" in by_tool["bad_bson"].summary.lower()
    assert by_tool["good_after"].status == "ok"


def test_process_submission_enforces_global_time_limit(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path)
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    def _slow_mock_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
        time.sleep(0.06)
        return {"status": "nothing", "summary": "Done"}

    asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[
                _FastOkAnalyzer(name="tool_one"),
                _FastOkAnalyzer(name="tool_two"),
            ],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_slow_mock_runner,
            global_time_limit=0.04,
        )
    )

    assert sub.status == "completed"
    by_tool = {r.tool: r for r in tool_repo.results}
    assert by_tool["tool_one"].status == "ok"
    assert by_tool["tool_two"].status == "error"
    assert by_tool["tool_two"].output["analyzer_status"] == "timeout"


def test_process_submission_idempotent_on_duplicate_delivery(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path, status="running")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_FastOkAnalyzer()],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_in_process_runner,
        )
    )

    assert tool_repo.results == []
    assert sub_repo.status_history == []


def test_run_analyzer_isolated_kills_timed_out_child_process(tmp_path: Path) -> None:
    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    ctx = StubAnalyzerContext(
        file_path=img,
        result_dir=tmp_path / "results",
        mime="image/png",
    )

    started = time.monotonic()
    payload = run_analyzer_isolated(_SlowAnalyzer(), ctx, timeout=0.25)
    elapsed = time.monotonic() - started

    assert payload["status"] == "timeout"
    assert elapsed < 3.0


def test_enqueue_submission_queues_only_submission_id() -> None:
    recorded: dict[str, Any] = {}

    class _FakeQueue:
        def enqueue_call(self, **kwargs: Any) -> str:
            recorded.update(kwargs)
            return "job-123"

    job = enqueue_submission("sub-42", queue=_FakeQueue(), job_timeout=180)  # type: ignore[arg-type]
    assert job == "job-123"
    assert recorded["func"] == JOB_ENTRY_POINT
    assert recorded["args"] == ("sub-42",)
    assert recorded["job_id"] == "analyze:sub-42"
    assert recorded["timeout"] == 180


def test_get_submission_status_api_states_and_progress(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-api")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    test_app = FastAPI()
    test_app.include_router(submissions_router, prefix="/api")
    test_app.dependency_overrides[get_submission_repository] = lambda: sub_repo
    test_app.dependency_overrides[get_tool_result_repository] = lambda: tool_repo
    client = TestClient(test_app)

    # 404 on unknown submission
    assert client.get("/api/submissions/unknown").status_code == 404

    # Queued -> 0%
    r1 = client.get("/api/submissions/sub-api")
    assert r1.status_code == 200
    assert r1.json()["status"] == "queued"
    assert r1.json()["progress"] == 0

    # Running with 1 of 2 finished -> 50%
    sub.status = "running"
    sub.planned_analyzers = 2
    tool_repo.results.append(
        ToolResult(
            submission_id="sub-api",
            tool="file_info",
            status="ok",
            summary="File size: 72 bytes",
            output={"analyzer_status": "nothing", "text": "", "meta": {}},
            files=[],
            duration_ms=4,
        )
    )
    r2 = client.get("/api/submissions/sub-api")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["status"] == "running"
    assert body2["progress"] == 50
    assert body2["completed_tools"] == 1
    assert body2["total_tools"] == 2
    assert len(body2["results"]) == 1

    # Completed -> mapped to "done" and 100%
    sub.status = "completed"
    r3 = client.get("/api/submissions/sub-api")
    assert r3.status_code == 200
    assert r3.json()["status"] == "done"
    assert r3.json()["progress"] == 100

    # Past expires_at -> mapped to "expired" and 0% before TTL reaper deletes doc
    sub.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    r4 = client.get("/api/submissions/sub-api")
    assert r4.status_code == 200
    assert r4.json()["status"] == "expired"
    assert r4.json()["progress"] == 0
