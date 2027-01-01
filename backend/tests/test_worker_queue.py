"""Unit and API tests for the RQ worker, timeout/crash isolation, and status endpoint."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bson.errors import InvalidDocument
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import Redis
from rq.job import Job

from app.api.deps import (
    get_submission_repository,
    get_tool_result_repository,
)
from app.api.submissions import router as submissions_router
from app.models import Submission, SubmissionStatus, ToolResult
from app.utils.runner import run_tool
from app.workers.analysis import process_submission, run_analyzer_isolated
from app.workers.analyzer_stub import StubAnalyzerContext, StubAnalyzerResult
from app.workers.queue import JOB_ENTRY_POINT, enqueue_submission


class InMemorySubmissionRepo:
    def __init__(self, initial: list[Submission] | None = None) -> None:
        self.items: dict[str, Submission] = {s.id: s for s in (initial or [])}
        self.status_history: list[SubmissionStatus] = []

    async def add(self, submission: Submission) -> Submission:
        for existing in self.items.values():
            if (
                existing.sha256 == submission.sha256
                and existing.options_hash == submission.options_hash
            ):
                return existing
        self.items[submission.id] = submission
        return submission

    async def get(self, submission_id: str) -> Submission | None:
        return self.items.get(submission_id)

    async def has_image_reference(self, sha256: str) -> bool:
        return any(s.sha256 == sha256 for s in self.items.values())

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

    async def requeue_failed(self, submission_id: str) -> bool:
        sub = self.items.get(submission_id)
        if sub is None or sub.status != "failed":
            return False
        sub.status = "queued"
        self.status_history.append("queued")
        return True


class InMemoryToolResultRepo:
    def __init__(self) -> None:
        self.results: list[ToolResult] = []

    async def add(self, result: ToolResult) -> ToolResult:
        self.results.append(result)
        return result

    async def upsert(self, result: ToolResult) -> ToolResult:
        added = await self.add(result)
        existing_idx = next(
            (
                idx
                for idx, existing in enumerate(self.results[:-1])
                if existing.submission_id == added.submission_id
                and existing.tool == added.tool
            ),
            None,
        )
        if existing_idx is not None:
            self.results[existing_idx] = added
            self.results.pop()
        return added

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
class _SigtermIgnoringGrandchildAnalyzer:
    name: str = "stubborn_child"
    label: str = "Stubborn Child"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 0.4

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        ctx.result_dir.mkdir(parents=True, exist_ok=True)
        pid_file = ctx.result_dir / "grandchild.pid"
        # Spawn a descendant in the same POSIX process group that ignores SIGTERM.
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
            ]
        )
        pid_file.write_text(str(child.pid), encoding="utf-8")

        # Parent exits promptly on SIGTERM while leaving the descendant alive.
        def _exit_now(signum: int, frame: Any) -> None:
            os._exit(0)

        signal.signal(signal.SIGTERM, _exit_now)
        time.sleep(30.0)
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


@dataclass
class _SecretFilenameAnalyzer:
    name: str = "secret_file"
    label: str = "Secret File"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = True
    timeout: float = 5.0

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        secret = ctx.password or "none"
        rel = Path(f"extract_{secret}") / f"payload_{secret}.txt"
        target = ctx.result_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("extracted-artifact-content", encoding="utf-8")
        return StubAnalyzerResult(
            status="found",
            summary=f"Extracted with {secret}",
            output="done",
            files=[rel.as_posix()],
            meta={},
        )


@dataclass
class _BrokenSkipReasonAnalyzer:
    name: str = "broken_skip"
    label: str = "Broken Skip"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 5.0

    def skip_reason(self, ctx: StubAnalyzerContext) -> str | None:
        raise RuntimeError("skip check exploded")

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        return StubAnalyzerResult(status="nothing", summary="unreachable")


@dataclass
class _RealRunnerCliAnalyzer:
    name: str = "real_runner_cli"
    label: str = "Real Runner CLI"
    supported_mimes: frozenset[str] = field(default_factory=lambda: frozenset({"image/*"}))
    deep_only: bool = False
    needs_password: bool = False
    timeout: float = 0.8

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        ctx.result_dir.mkdir(parents=True, exist_ok=True)
        (ctx.result_dir / "analyzer.pid").write_text(str(os.getpid()), encoding="utf-8")
        cli_pid_file = ctx.result_dir / "cli.pid"
        cli_script = (
            "import os, pathlib, time; "
            f"pathlib.Path({str(cli_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "time.sleep(30.0)"
        )
        run_tool([sys.executable, "-c", cli_script], timeout=30.0)
        return StubAnalyzerResult(status="nothing", summary="unreachable")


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


def test_process_submission_redacts_password_in_filenames_and_renames_artifacts(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, encrypted_password="enc")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()
    results_root = tmp_path / "results"

    asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_SecretFilenameAnalyzer()],
            upload_dir=tmp_path,
            results_root=results_root,
            runner=_in_process_runner,
            password_decryptor=lambda _: "topsecret99",
        )
    )

    saved = tool_repo.results[0]
    assert len(saved.files) == 1
    redacted_rel = saved.files[0]
    assert "topsecret99" not in redacted_rel
    assert "redacted" in redacted_rel

    sub_dir = results_root / sub.id
    old_path = sub_dir / "extract_topsecret99" / "payload_topsecret99.txt"
    new_path = sub_dir / redacted_rel
    assert not old_path.exists()
    assert new_path.is_file()
    assert new_path.read_text(encoding="utf-8") == "extracted-artifact-content"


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


def test_process_submission_marks_failed_on_setup_errors(tmp_path: Path) -> None:
    # 1. Directory creation fails when results_root is an existing regular file.
    sub_dir_err = _make_submission(tmp_path, submission_id="sub-mkdir-fail")
    sub_repo_1 = InMemorySubmissionRepo([sub_dir_err])
    tool_repo_1 = InMemoryToolResultRepo()
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("blocker", encoding="utf-8")

    with pytest.raises(OSError):
        asyncio.run(
            process_submission(
                sub_dir_err.id,
                sub_repo_1,
                tool_repo_1,
                context_factory=StubAnalyzerContext,
                analyzers=[_FastOkAnalyzer()],
                upload_dir=tmp_path,
                results_root=blocking_file,
                runner=_in_process_runner,
            )
        )
    assert sub_dir_err.status == "failed"
    assert sub_repo_1.status_history == ["running", "failed"]

    # 2. Context initialization raises an unexpected exception.
    sub_ctx_err = _make_submission(tmp_path, submission_id="sub-ctx-fail")
    sub_repo_2 = InMemorySubmissionRepo([sub_ctx_err])
    tool_repo_2 = InMemoryToolResultRepo()

    def _broken_context_factory(**kwargs: Any) -> Any:
        raise RuntimeError("context init failed")

    with pytest.raises(RuntimeError, match="context init failed"):
        asyncio.run(
            process_submission(
                sub_ctx_err.id,
                sub_repo_2,
                tool_repo_2,
                context_factory=_broken_context_factory,
                analyzers=[_FastOkAnalyzer()],
                upload_dir=tmp_path,
                results_root=tmp_path / "results_ok",
                runner=_in_process_runner,
            )
        )
    assert sub_ctx_err.status == "failed"
    assert sub_repo_2.status_history == ["running", "failed"]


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


def test_run_analyzer_isolated_kills_descendant_ignoring_sigterm(tmp_path: Path) -> None:
    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    result_dir = tmp_path / "results_descendant"
    ctx = StubAnalyzerContext(
        file_path=img,
        result_dir=result_dir,
        mime="image/png",
    )

    payload = run_analyzer_isolated(
        _SigtermIgnoringGrandchildAnalyzer(), ctx, timeout=2.0
    )
    assert payload["status"] == "timeout"

    pid_file = result_dir / "grandchild.pid"
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Give the OS a brief moment to reap the SIGKILLed process.
    # On Linux inside containers without a zombie-reaping PID 1, a SIGKILLed
    # orphan remains as State: Z (zombie) where os.kill(pid, 0) still succeeds.
    def _is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        status_path = Path(f"/proc/{pid}/status")
        if status_path.is_file():
            try:
                for line in status_path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("State:"):
                        return not line.split(":", 1)[1].strip().startswith("Z")
            except OSError:
                return False
        return True

    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        if not _is_alive(grandchild_pid):
            alive = False
            break
        time.sleep(0.05)

    if alive:
        try:
            os.kill(grandchild_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert not alive, f"Grandchild process {grandchild_pid} survived process-group SIGKILL"


def test_process_submission_marks_queued_failed_on_discovery_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-discovery-fail")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    def _broken_load_analyzers() -> Any:
        raise ImportError("broken plugin module")

    monkeypatch.setattr("app.workers.analysis.load_analyzers", _broken_load_analyzers)

    with pytest.raises(ImportError, match="broken plugin module"):
        asyncio.run(
            process_submission(
                sub.id,
                sub_repo,
                tool_repo,
                upload_dir=tmp_path,
                results_root=tmp_path / "results",
            )
        )

    assert sub.status == "failed"
    assert sub_repo.status_history == ["failed"]
    assert tool_repo.results == []

    # Non-queued submissions must not be overwritten if a duplicate job arrives.
    done_sub = _make_submission(tmp_path, submission_id="sub-already-done", status="completed")
    done_repo = InMemorySubmissionRepo([done_sub])
    res = asyncio.run(
        process_submission(
            done_sub.id,
            done_repo,
            tool_repo,
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
        )
    )
    assert res is not None
    assert res.status == "completed"
    assert done_repo.status_history == []


def test_process_submission_isolates_skip_reason_errors_and_runs_next_analyzer(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-skip-err")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_BrokenSkipReasonAnalyzer(), _FastOkAnalyzer()],
            upload_dir=tmp_path,
            results_root=tmp_path / "results",
            runner=_in_process_runner,
        )
    )

    assert result_sub is not None
    assert result_sub.status == "completed"
    assert len(tool_repo.results) == 2
    by_tool = {r.tool: r for r in tool_repo.results}
    assert by_tool["broken_skip"].status == "error"
    assert "RuntimeError" in by_tool["broken_skip"].summary
    assert by_tool["fast_ok"].status == "ok"


def test_worker_timeout_terminates_detached_run_tool_cli_process(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-cli-timeout")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()
    results_root = tmp_path / "results_cli"

    started = time.monotonic()
    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_RealRunnerCliAnalyzer()],
            upload_dir=tmp_path,
            results_root=results_root,
        )
    )
    elapsed = time.monotonic() - started

    assert result_sub is not None
    assert result_sub.status == "completed"
    assert elapsed < 5.0
    assert len(tool_repo.results) == 1
    saved = tool_repo.results[0]
    assert saved.status == "error"
    assert saved.output["analyzer_status"] == "timeout"

    sub_dir = results_root / sub.id
    analyzer_pid = int((sub_dir / "analyzer.pid").read_text(encoding="utf-8").strip())
    cli_pid = int((sub_dir / "cli.pid").read_text(encoding="utf-8").strip())
    assert analyzer_pid != cli_pid

    def _is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        status_path = Path(f"/proc/{pid}/status")
        if status_path.is_file():
            try:
                for line in status_path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("State:"):
                        return not line.split(":", 1)[1].strip().startswith("Z")
            except OSError:
                return False
        return True

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _is_alive(analyzer_pid) and not _is_alive(cli_pid):
            break
        time.sleep(0.05)

    for pid in (analyzer_pid, cli_pid):
        if _is_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            pytest.fail(f"Process {pid} survived worker timeout cleanup")


def test_enqueue_submission_queues_only_submission_id() -> None:
    recorded: dict[str, Any] = {}

    from unittest.mock import MagicMock

    class _FakeQueue:
        key = "rq:queue:test"
        connection = MagicMock()
        connection.pipeline.return_value.__enter__.return_value.llen.return_value = 0

        def enqueue_call(self, **kwargs: Any) -> str:
            recorded.update(kwargs)
            return "job-123"

    job = enqueue_submission("sub-42", queue=_FakeQueue(), job_timeout=180)  # type: ignore[arg-type]
    assert job == "job-123"
    assert recorded["func"] == JOB_ENTRY_POINT
    assert recorded["args"] == ("sub-42",)
    assert recorded["job_id"] == "analyze-sub-42"
    assert recorded["timeout"] == 180


def test_enqueue_submission_job_id_valid_in_real_rq() -> None:
    # Verify real RQ accepts our hyphenated job ID format and rejects colons.
    conn = Redis.from_url("redis://localhost:6379/0")
    valid_job = Job.create(
        JOB_ENTRY_POINT,
        args=("sub-42",),
        id="analyze-sub-42",
        connection=conn,
    )
    assert valid_job.id == "analyze-sub-42"
    assert ":" not in valid_job.id

    with pytest.raises(ValueError, match="Job ID"):
        Job.create(
            JOB_ENTRY_POINT,
            args=("sub-42",),
            id="analyze:sub-42",
            connection=conn,
        )


def test_get_submission_status_api_states_and_progress(tmp_path: Path) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-api", encrypted_password="private")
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

    # Shared links only expose content metadata, regardless of analysis status.
    sub.status = "failed"
    failed = client.get("/api/submissions/sub-api")
    assert failed.json()["status"] == "failed"
    assert failed.json()["progress"] == 50  # Same as the live snapshot.
    metadata = {
        "mime": sub.mime,
        "size": sub.size,
        "sha256": sub.sha256,
    }
    for response in (r1, r2, r3, failed):
        body = response.json()
        assert {key: body[key] for key in metadata} == metadata
        assert {"filename", "encrypted_password", "options", "options_hash"}.isdisjoint(body)

    # Hide file details and results both at expiry and after an explicit status change.
    sub.status = "expired"
    expired = client.get("/api/submissions/sub-api").json()
    sub.status = "completed"
    sub.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    r4 = client.get("/api/submissions/sub-api")
    assert r4.status_code == 200
    body4 = r4.json()
    assert body4["status"] == "expired"
    assert body4["progress"] == 0
    assert body4["completed_tools"] == 0
    assert body4["total_tools"] == 0
    assert body4["results"] == []
    assert metadata.keys().isdisjoint(body4)
    assert "filename" not in body4
    assert expired == body4

    class ExpiringRepo(InMemoryToolResultRepo):
        async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
            sub.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            return await tool_repo.list_for_submission(submission_id)

    sub.expires_at = datetime.now(UTC) + timedelta(hours=1)
    test_app.dependency_overrides[get_tool_result_repository] = ExpiringRepo
    assert client.get("/api/submissions/sub-api").json() == expired


def test_process_submission_runs_merged_file_size_analyzer_end_to_end(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-merged-e2e")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    # Uses default load_analyzers() -> real app.analyzers.registry.discover_analyzers()
    # and default run_analyzer_isolated() subprocess execution.
    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            upload_dir=tmp_path,
            results_root=tmp_path / "results_e2e",
        )
    )

    assert result_sub is not None
    assert result_sub.status == "completed"
    assert sub_repo.status_history == ["running", "completed"]
    by_tool = {r.tool: r for r in tool_repo.results}
    assert "file_size" in by_tool
    assert by_tool["file_size"].status == "ok"
    assert "72" in by_tool["file_size"].summary
    assert by_tool["file_size"].output["meta"]["size_bytes"] == 72


def test_process_submission_retry_skips_completed_tools_without_duplicates(
    tmp_path: Path,
) -> None:
    sub = _make_submission(tmp_path, submission_id="sub-partial-retry", status="failed")
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    # Simulate one tool already persisted before a prior failure.
    tool_repo.results.append(
        ToolResult(
            submission_id=sub.id,
            tool="fast_ok",
            status="ok",
            summary="Already finished",
            output={"analyzer_status": "nothing", "text": "", "meta": {}},
            files=[],
            duration_ms=5,
        )
    )

    executed: list[str] = []

    def _tracking_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
        executed.append(analyzer.name)
        return _in_process_runner(analyzer, ctx, timeout)

    assert asyncio.run(sub_repo.requeue_failed(sub.id)) is True
    result_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=[_FastOkAnalyzer(name="fast_ok"), _FastOkAnalyzer(name="second_tool")],
            upload_dir=tmp_path,
            results_root=tmp_path / "results_retry",
            runner=_tracking_runner,
        )
    )

    assert result_sub is not None
    assert result_sub.status == "completed"
    assert executed == ["second_tool"]
    assert [r.tool for r in tool_repo.results] == ["fast_ok", "second_tool"]


def test_selective_retry_keeps_ok_and_skipped_reruns_error_and_unfinished_repeatedly(
    tmp_path: Path,
) -> None:
    sub = _make_submission(
        tmp_path,
        submission_id="sub-selective-retry",
        status="failed",
        deep=False,
    )
    sub.planned_analyzers = 4
    sub_repo = InMemorySubmissionRepo([sub])
    tool_repo = InMemoryToolResultRepo()

    test_app = FastAPI()
    test_app.include_router(submissions_router, prefix="/api")
    test_app.dependency_overrides[get_submission_repository] = lambda: sub_repo
    test_app.dependency_overrides[get_tool_result_repository] = lambda: tool_repo
    client = TestClient(test_app)

    tool_repo.results.extend(
        [
            ToolResult(
                submission_id=sub.id,
                tool="ok_tool",
                status="ok",
                summary="Initial OK",
                output={"analyzer_status": "found", "text": "", "meta": {}},
                files=[],
                duration_ms=5,
            ),
            ToolResult(
                submission_id=sub.id,
                tool="skipped_tool",
                status="skipped",
                summary="Requires deep analysis mode",
                output={"analyzer_status": "skipped", "text": "", "meta": {}},
                files=[],
                duration_ms=0,
            ),
            ToolResult(
                submission_id=sub.id,
                tool="failed_tool",
                status="error",
                summary="Initial transient failure",
                output={"analyzer_status": "error", "text": "", "meta": {}},
                files=[],
                duration_ms=7,
            ),
        ]
    )

    analyzers = [
        _FastOkAnalyzer(name="ok_tool"),
        _FastOkAnalyzer(name="skipped_tool", deep_only=True),
        _FastOkAnalyzer(name="failed_tool"),
        _FastOkAnalyzer(name="unfinished_tool"),
    ]

    retry1_executed: list[str] = []
    seen_before_retry1_replace: dict[str, Any] = {}

    def _retry1_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
        retry1_executed.append(analyzer.name)
        if analyzer.name == "failed_tool":
            # Verify old error stays readable via status API until replacement is saved.
            snapshot = client.get(f"/api/submissions/{sub.id}").json()
            seen_before_retry1_replace.update(
                {r["tool"]: (r["status"], r["summary"]) for r in snapshot["results"]}
            )
            return {"status": "error", "summary": "Second transient failure"}
        if analyzer.name == "unfinished_tool":
            raise RuntimeError("Worker interrupted before saving unfinished_tool")
        return _in_process_runner(analyzer, ctx, timeout)

    # Simulate DB write failure right after unfinished_tool's runner raises or
    # fail the retry cleanly when unfinished_tool raises during result persistence.
    orig_upsert = tool_repo.upsert

    async def _fail_unfinished_once(result: ToolResult) -> ToolResult:
        if result.tool == "unfinished_tool" and len(retry2_executed) == 0:
            raise RuntimeError("Simulated persistence failure before unfinished_tool completes")
        return await orig_upsert(result)

    retry2_executed: list[str] = []
    tool_repo.upsert = _fail_unfinished_once  # type: ignore[method-assign]

    assert asyncio.run(sub_repo.requeue_failed(sub.id)) is True
    with pytest.raises(RuntimeError, match="Simulated persistence failure"):
        asyncio.run(
            process_submission(
                sub.id,
                sub_repo,
                tool_repo,
                context_factory=StubAnalyzerContext,
                analyzers=analyzers,
                upload_dir=tmp_path,
                results_root=tmp_path / "results_sel_retry",
                runner=_retry1_runner,
            )
        )

    assert retry1_executed == ["failed_tool", "unfinished_tool"]
    assert seen_before_retry1_replace["failed_tool"] == (
        "error",
        "Initial transient failure",
    )
    assert sub.status == "failed"
    assert [r.tool for r in tool_repo.results] == [
        "ok_tool",
        "skipped_tool",
        "failed_tool",
    ]
    by_tool_after_r1 = {r.tool: r for r in tool_repo.results}
    assert by_tool_after_r1["failed_tool"].status == "error"
    assert by_tool_after_r1["failed_tool"].summary == "Second transient failure"

    # Repeated retry (#2): failed_tool and unfinished_tool rerun and succeed cleanly.
    seen_before_retry2_replace: dict[str, Any] = {}

    def _retry2_runner(analyzer: Any, ctx: Any, timeout: float) -> dict[str, Any]:
        retry2_executed.append(analyzer.name)
        if analyzer.name == "failed_tool":
            snapshot = client.get(f"/api/submissions/{sub.id}").json()
            seen_before_retry2_replace.update(
                {r["tool"]: (r["status"], r["summary"]) for r in snapshot["results"]}
            )
            return {"status": "found", "summary": "Recovered on retry 2"}
        if analyzer.name == "unfinished_tool":
            return {"status": "found", "summary": "Completed on retry 2"}
        return _in_process_runner(analyzer, ctx, timeout)

    assert asyncio.run(sub_repo.requeue_failed(sub.id)) is True
    final_sub = asyncio.run(
        process_submission(
            sub.id,
            sub_repo,
            tool_repo,
            context_factory=StubAnalyzerContext,
            analyzers=analyzers,
            upload_dir=tmp_path,
            results_root=tmp_path / "results_sel_retry",
            runner=_retry2_runner,
        )
    )

    assert retry2_executed == ["failed_tool", "unfinished_tool"]
    assert seen_before_retry2_replace["failed_tool"] == (
        "error",
        "Second transient failure",
    )
    assert final_sub is not None
    assert final_sub.status == "completed"

    assert [r.tool for r in tool_repo.results] == [
        "ok_tool",
        "skipped_tool",
        "failed_tool",
        "unfinished_tool",
    ]
    by_tool = {r.tool: r for r in tool_repo.results}
    assert by_tool["ok_tool"].status == "ok"
    assert by_tool["ok_tool"].summary == "Initial OK"
    assert by_tool["skipped_tool"].status == "skipped"
    assert by_tool["skipped_tool"].summary == "Requires deep analysis mode"
    assert by_tool["failed_tool"].status == "ok"
    assert by_tool["failed_tool"].summary == "Recovered on retry 2"
    assert by_tool["unfinished_tool"].status == "ok"
    assert by_tool["unfinished_tool"].summary == "Completed on retry 2"

    status_resp = client.get(f"/api/submissions/{sub.id}")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["status"] == "done"
    assert body["progress"] == 100
    assert body["completed_tools"] == 4
    assert body["total_tools"] == 4
    assert [r["tool"] for r in body["results"]] == [
        "ok_tool",
        "skipped_tool",
        "failed_tool",
        "unfinished_tool",
    ]

