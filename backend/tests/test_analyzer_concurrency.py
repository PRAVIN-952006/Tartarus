"""Tests for bounded analyzer concurrency, cancellation, and process cleanup."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.analyzers import (
    AnalyzerContext,
    AnalyzerResult,
    BoundedAnalyzerRunner,
    configure_max_concurrent_analyzers,
    run_analyzer,
    run_analyzer_bounded,
    run_analyzers_bounded,
)
from app.config import Settings
from tests.concurrency_test_helpers import (
    BrokenSkipReasonAnalyzer,
    BrokenSupportsMimeAnalyzer,
    CleanupSignalAnalyzer,
    CrashingAnalyzer,
    DelayedWriteAnalyzer,
    IsoFileSizeAnalyzer,
    MarkerSleepAnalyzer,
)


@pytest.fixture(autouse=True)
def _restore_default_concurrency_limit() -> Iterator[None]:
    """Restore global concurrency limit after each test, including on failure."""
    yield
    configure_max_concurrent_analyzers(None)


def _is_pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while _is_pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _is_pid_alive(pid)


def _make_ctx(tmp_path: Path, name: str, content: bytes = b"png") -> AnalyzerContext:
    img = tmp_path / f"{name}.png"
    img.write_bytes(content)
    res_dir = tmp_path / f"res_{name}"
    res_dir.mkdir(exist_ok=True)
    return AnalyzerContext(
        file_path=img,
        result_dir=res_dir,
        mime="image/png",
        submission_id=name,
    )


def test_concurrency_configuration_validation() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, analyzer_max_workers=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, analyzer_max_workers=-2)
    with pytest.raises(ValueError, match="positive integer"):
        BoundedAnalyzerRunner(0)
    with pytest.raises(ValueError, match="positive integer"):
        BoundedAnalyzerRunner(True)


def test_configurable_concurrency_limit_enforces_peak_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = configure_max_concurrent_analyzers(2)
    assert runner.max_concurrent == 2

    active_lock = threading.Lock()
    active = 0
    peak = 0
    entered_two = threading.Event()

    def fake_run_analyzer(
        analyzer, ctx: AnalyzerContext, *, cancel_event=None
    ) -> AnalyzerResult:
        nonlocal active, peak
        with active_lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                entered_two.set()
        entered_two.wait(timeout=2.0)
        time.sleep(0.05)
        with active_lock:
            active -= 1
        return AnalyzerResult(status="found", summary=f"ok {ctx.submission_id}")

    monkeypatch.setattr("app.analyzers.concurrency.run_analyzer", fake_run_analyzer)

    analyzer = IsoFileSizeAnalyzer()
    contexts = [_make_ctx(tmp_path, f"sub_{i}") for i in range(6)]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(
                lambda ctx: run_analyzer_bounded(analyzer, ctx, runner=runner),
                contexts,
            )
        )

    assert all(r.status == "found" for r in results)
    assert peak <= 2
    assert runner.peak_active <= 2
    assert runner.active_count == 0


def test_concurrent_upload_isolation(tmp_path: Path) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=2)
    ctx_a = _make_ctx(tmp_path, "upload_a", b"A" * 100)
    ctx_b = _make_ctx(tmp_path, "upload_b", b"B" * 2500)

    analyzers = (IsoFileSizeAnalyzer(),)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(run_analyzers_bounded, analyzers, ctx_a, runner=runner)
        fut_b = pool.submit(run_analyzers_bounded, analyzers, ctx_b, runner=runner)
        res_a = fut_a.result(timeout=20.0)
        res_b = fut_b.result(timeout=20.0)

    assert res_a["file_size"].meta["size_bytes"] == 100
    assert res_b["file_size"].meta["size_bytes"] == 2500
    assert runner.active_count == 0


def test_capacity_recovers_after_analyzer_errors(tmp_path: Path) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "err_case", b"12345")

    err_res = runner.run(CrashingAnalyzer(), ctx)
    assert err_res.status == "error"
    assert runner.active_count == 0

    ok_res = runner.run(IsoFileSizeAnalyzer(), ctx)
    assert ok_res.status == "nothing"
    assert ok_res.meta["size_bytes"] == 5
    assert runner.active_count == 0


def test_case_a_cancellation_before_execution_never_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    started = threading.Event()
    release = threading.Event()

    def blocking_run(
        analyzer, ctx: AnalyzerContext, *, cancel_event=None
    ) -> AnalyzerResult:
        started.set()
        release.wait(timeout=5.0)
        return AnalyzerResult(status="nothing", summary="done")

    monkeypatch.setattr("app.analyzers.concurrency.run_analyzer", blocking_run)

    ctx_running = _make_ctx(tmp_path, "running")
    ctx_waiting = _make_ctx(tmp_path, "waiting")
    cancel_waiting = threading.Event()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_running = pool.submit(runner.run, IsoFileSizeAnalyzer(), ctx_running)
        assert started.wait(timeout=2.0)
        assert runner.active_count == 1

        fut_waiting = pool.submit(
            runner.run, IsoFileSizeAnalyzer(), ctx_waiting, cancel_event=cancel_waiting
        )
        time.sleep(0.05)
        cancel_waiting.set()
        waiting_res = fut_waiting.result(timeout=2.0)
        assert waiting_res.status == "skipped"
        assert "Cancelled" in waiting_res.summary
        assert runner.active_count == 1

        release.set()
        assert fut_running.result(timeout=2.0).status == "nothing"
        assert runner.active_count == 0


def test_case_b_cancellation_during_execution_terminates_child_process(
    tmp_path: Path,
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "cancel_running")
    cancel_event = threading.Event()
    pid_file = ctx.result_dir / "pid_cancel_running.txt"

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            runner.run, DelayedWriteAnalyzer(), ctx, cancel_event=cancel_event
        )
        deadline = time.monotonic() + 10.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists()
        assert runner.active_count == 1

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        cancel_event.set()
        res = fut.result(timeout=10.0)

    assert res.status == "skipped"
    assert "cancelled" in res.summary.lower()
    assert runner.active_count == 0
    assert _wait_pid_dead(child_pid)
    assert not (ctx.result_dir / "delayed_cancel_running.txt").exists()

    # Capacity recovered cleanly for next run.
    ok_res = runner.run(IsoFileSizeAnalyzer(), _make_ctx(tmp_path, "post_cancel", b"xy"))
    assert ok_res.status == "nothing"
    assert ok_res.meta["size_bytes"] == 2


def test_case_c_cancellation_during_timeout_cleanup_waits_for_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "cancel_cleanup")
    cancel_event = threading.Event()
    pid_file = ctx.result_dir / "pid_cancel_cleanup.txt"
    cleanup_file = ctx.result_dir / "cleanup_entered_cancel_cleanup.txt"
    release_file = ctx.result_dir / "release_cleanup_cancel_cleanup.txt"

    cleanup_entered = threading.Event()
    allow_cleanup_finish = threading.Event()

    if os.name != "posix":
        # Windows TerminateProcess() does not deliver SIGTERM to Python handlers.
        from app.analyzers import registry as reg_mod

        orig_terminate = reg_mod._terminate_process_group

        def slow_terminate(process) -> None:
            cleanup_entered.set()
            allow_cleanup_finish.wait(timeout=5.0)
            orig_terminate(process)

        monkeypatch.setattr(reg_mod, "_terminate_process_group", slow_terminate)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            runner.run, CleanupSignalAnalyzer(), ctx, cancel_event=cancel_event
        )
        try:
            if os.name == "posix":
                deadline = time.monotonic() + 15.0
                while not cleanup_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert cleanup_file.exists()
            else:
                assert cleanup_entered.wait(timeout=20.0)

            assert pid_file.exists()
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            # Slot MUST remain occupied while child cleanup is still in progress.
            assert runner.active_count == 1
            cancel_event.set()
            time.sleep(0.05)
            assert runner.active_count == 1
        finally:
            release_file.write_text("release", encoding="utf-8")
            allow_cleanup_finish.set()

        res = fut.result(timeout=15.0)

    assert res.status == "timeout"
    assert runner.active_count == 0
    assert _wait_pid_dead(child_pid)

    # Slot is available again only after child exit and cleanup completion.
    ok_res = runner.run(IsoFileSizeAnalyzer(), _make_ctx(tmp_path, "post_case_c", b"ok"))
    assert ok_res.status == "nothing"
    assert ok_res.meta["size_bytes"] == 2
    assert runner.active_count == 0


def test_capacity_recovers_only_after_timed_out_process_exits(tmp_path: Path) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "timeout_case")

    res = runner.run(DelayedWriteAnalyzer(), ctx)
    assert res.status == "timeout"
    assert runner.active_count == 0

    pid_file = ctx.result_dir / "pid_timeout_case.txt"
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(child_pid)

    ok_res = runner.run(
        IsoFileSizeAnalyzer(), _make_ctx(tmp_path, "after_timeout", b"abc")
    )
    assert ok_res.status == "nothing"
    assert ok_res.meta["size_bytes"] == 3


@pytest.mark.parametrize("run_idx", range(4))
def test_delayed_write_cannot_occur_after_timeout_cleanup(
    tmp_path: Path, run_idx: int
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, f"delayed_{run_idx}")

    res = runner.run(DelayedWriteAnalyzer(), ctx)
    assert res.status == "timeout"
    assert runner.active_count == 0

    pid_file = ctx.result_dir / f"pid_delayed_{run_idx}.txt"
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    assert _wait_pid_dead(child_pid)

    delayed_file = ctx.result_dir / f"delayed_delayed_{run_idx}.txt"
    assert not delayed_file.exists()
    time.sleep(0.2)
    assert not delayed_file.exists()


def test_marker_sleep_analyzer_runs_within_concurrency_limit(tmp_path: Path) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=2)
    contexts = [_make_ctx(tmp_path, f"m_{i}") for i in range(4)]

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda c: runner.run(MarkerSleepAnalyzer(), c), contexts)
        )

    assert all(r.status == "found" for r in results)
    assert runner.peak_active <= 2
    assert runner.active_count == 0


def test_run_analyzer_original_two_arg_signature_backward_compatible(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path, "compat", b"hello")
    res = run_analyzer(IsoFileSizeAnalyzer(), ctx)
    assert res.status == "nothing"
    assert res.meta["size_bytes"] == 5


def test_broken_skip_reason_isolated_and_healthy_plugin_still_runs(
    tmp_path: Path,
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "broken_skip", b"payload")

    results = runner.run_all((BrokenSkipReasonAnalyzer(), IsoFileSizeAnalyzer()), ctx)

    assert set(results) == {"broken_skip_reason", "file_size"}
    assert results["broken_skip_reason"].status == "error"
    assert "eligibility" in results["broken_skip_reason"].summary.lower()
    assert results["file_size"].status == "nothing"
    assert results["file_size"].meta["size_bytes"] == 7
    assert runner.active_count == 0
    assert runner.waiting_count == 0


def test_broken_supports_mime_isolated_and_healthy_plugin_still_runs(
    tmp_path: Path,
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    ctx = _make_ctx(tmp_path, "broken_mime", b"abc123")

    results = runner.run_all(
        (BrokenSupportsMimeAnalyzer(), IsoFileSizeAnalyzer()), ctx
    )

    assert set(results) == {"broken_supports_mime", "file_size"}
    assert results["broken_supports_mime"].status == "error"
    assert "eligibility" in results["broken_supports_mime"].summary.lower()
    assert results["file_size"].status == "nothing"
    assert results["file_size"].meta["size_bytes"] == 6
    assert runner.active_count == 0


def test_cancellation_before_slot_acquisition_never_acquires_or_spawns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = BoundedAnalyzerRunner(max_concurrent=1)
    called = False

    def fail_if_called(
        analyzer, ctx: AnalyzerContext, *, cancel_event=None
    ) -> AnalyzerResult:
        nonlocal called
        called = True
        return AnalyzerResult(status="nothing", summary="unexpected")

    monkeypatch.setattr("app.analyzers.concurrency.run_analyzer", fail_if_called)
    cancel_event = threading.Event()
    cancel_event.set()

    res = runner.run(
        IsoFileSizeAnalyzer(), _make_ctx(tmp_path, "pre_cancel"), cancel_event=cancel_event
    )
    assert res.status == "skipped"
    assert res.summary == "Cancelled before execution"
    assert not called
    assert runner.active_count == 0
    assert runner.waiting_count == 0
    assert runner.peak_active == 0


def test_reconfigure_while_busy_preserves_active_slots_and_blocks_waiting_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = configure_max_concurrent_analyzers(1)
    started_a = threading.Event()
    release_a = threading.Event()
    started_b = threading.Event()
    obs_lock = threading.Lock()
    obs_active = 0
    obs_peak = 0

    def gated_run(
        analyzer, ctx: AnalyzerContext, *, cancel_event=None
    ) -> AnalyzerResult:
        nonlocal obs_active, obs_peak
        with obs_lock:
            obs_active += 1
            obs_peak = max(obs_peak, obs_active)
        try:
            if ctx.submission_id == "slot_a":
                started_a.set()
                assert release_a.wait(timeout=5.0)
            elif ctx.submission_id == "slot_b":
                started_b.set()
            return AnalyzerResult(status="found", summary=f"ok {ctx.submission_id}")
        finally:
            with obs_lock:
                obs_active -= 1

    monkeypatch.setattr("app.analyzers.concurrency.run_analyzer", gated_run)

    ctx_a = _make_ctx(tmp_path, "slot_a")
    ctx_b = _make_ctx(tmp_path, "slot_b")
    ctx_c = _make_ctx(tmp_path, "slot_c")

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(run_analyzer_bounded, IsoFileSizeAnalyzer(), ctx_a)
        assert started_a.wait(timeout=2.0)
        assert runner.active_count == 1

        fut_b = pool.submit(run_analyzer_bounded, IsoFileSizeAnalyzer(), ctx_b)
        deadline = time.monotonic() + 2.0
        while runner.waiting_count < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert runner.waiting_count == 1

        # Reconfiguring while busy must preserve occupied slots and keep B blocked.
        reconfigured = configure_max_concurrent_analyzers(1)
        assert reconfigured is runner
        with pytest.raises(ValueError, match="positive integer"):
            configure_max_concurrent_analyzers(0)

        assert not started_b.wait(timeout=0.15)
        assert runner.active_count == 1
        assert runner.peak_active == 1

        release_a.set()
        assert fut_a.result(timeout=2.0).status == "found"
        assert fut_b.result(timeout=2.0).status == "found"

    assert started_b.is_set()
    assert obs_peak == 1
    assert runner.active_count == 0
    assert runner.waiting_count == 0
    assert runner.peak_active == 1

    # Subsequent execution works normally after reconfiguration.
    res_c = run_analyzer_bounded(IsoFileSizeAnalyzer(), ctx_c)
    assert res_c.status == "found"
    assert runner.active_count == 0


def test_concurrent_run_all_calls_respect_shared_global_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = configure_max_concurrent_analyzers(1)
    active_lock = threading.Lock()
    active = 0
    peak = 0

    def tracking_run(
        analyzer, ctx: AnalyzerContext, *, cancel_event=None
    ) -> AnalyzerResult:
        nonlocal active, peak
        with active_lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with active_lock:
            active -= 1
        return AnalyzerResult(status="found", summary=ctx.submission_id)

    monkeypatch.setattr("app.analyzers.concurrency.run_analyzer", tracking_run)

    ctx_1 = _make_ctx(tmp_path, "batch_1")
    ctx_2 = _make_ctx(tmp_path, "batch_2")
    analyzers = (IsoFileSizeAnalyzer(), BrokenSkipReasonAnalyzer())

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_analyzers_bounded, analyzers, ctx_1)
        f2 = pool.submit(run_analyzers_bounded, analyzers, ctx_2)
        r1 = f1.result(timeout=5.0)
        r2 = f2.result(timeout=5.0)

    assert len(r1) == 2 and len(r2) == 2
    assert peak == 1
    assert runner.peak_active == 1
    assert runner.active_count == 0
