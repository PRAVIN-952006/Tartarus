"""Lightweight picklable analyzers for process-isolated concurrency tests."""

from __future__ import annotations

import os
import signal
import time
from typing import ClassVar

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.file_size import FileSizeAnalyzer


class MarkerSleepAnalyzer(BaseAnalyzer):
    """Writes a started marker and sleeps briefly to overlap concurrent runs."""

    name: ClassVar[str] = "marker_sleep"
    label: ClassVar[str] = "Marker Sleep"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 25.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        marker = ctx.result_dir / f"started_{ctx.submission_id}.txt"
        marker.write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(0.35)
        return AnalyzerResult(
            status="found",
            summary=f"finished {ctx.submission_id}",
            meta={"submission_id": ctx.submission_id},
        )


class DelayedWriteAnalyzer(BaseAnalyzer):
    """Records PID immediately, then attempts a delayed file write after timeout."""

    name: ClassVar[str] = "delayed_write"
    label: ClassVar[str] = "Delayed Write"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 15.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        (ctx.result_dir / f"pid_{ctx.submission_id}.txt").write_text(
            str(os.getpid()), encoding="utf-8"
        )
        time.sleep(30.0)
        (ctx.result_dir / f"delayed_{ctx.submission_id}.txt").write_text(
            "written-after-timeout", encoding="utf-8"
        )
        return AnalyzerResult(status="found", summary="delayed write completed")


class CrashingAnalyzer(BaseAnalyzer):
    """Always raises RuntimeError inside the isolated child process."""

    name: ClassVar[str] = "crashing_concurrency"
    label: ClassVar[str] = "Crashing Concurrency"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 25.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        raise RuntimeError("boom inside child")


class IsoFileSizeAnalyzer(FileSizeAnalyzer):
    """FileSizeAnalyzer with a Windows-spawn-safe timeout for concurrent tests."""

    timeout: ClassVar[float] = 15.0


class BrokenSkipReasonAnalyzer(BaseAnalyzer):
    """Plugin whose skip_reason() raises RuntimeError."""

    name: ClassVar[str] = "broken_skip_reason"
    label: ClassVar[str] = "Broken Skip Reason"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 25.0

    def skip_reason(self, ctx: AnalyzerContext) -> str | None:
        raise RuntimeError("skip_reason exploded")

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="found", summary="should never run")


class BrokenSupportsMimeAnalyzer(BaseAnalyzer):
    """Plugin whose supports_mime() raises ValueError."""

    name: ClassVar[str] = "broken_supports_mime"
    label: ClassVar[str] = "Broken Supports Mime"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 25.0

    @classmethod
    def supports_mime(cls, mime: str) -> bool:
        raise ValueError("supports_mime exploded")

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="found", summary="should never run")


class CleanupSignalAnalyzer(BaseAnalyzer):
    """Signals when timeout cleanup starts (SIGTERM on POSIX) and waits to exit."""

    name: ClassVar[str] = "cleanup_signal"
    label: ClassVar[str] = "Cleanup Signal"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/png"})
    timeout: ClassVar[float] = 5.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        pid_file = ctx.result_dir / f"pid_{ctx.submission_id}.txt"
        cleanup_file = ctx.result_dir / f"cleanup_entered_{ctx.submission_id}.txt"
        release_file = ctx.result_dir / f"release_cleanup_{ctx.submission_id}.txt"
        pid_file.write_text(str(os.getpid()), encoding="utf-8")

        def _on_sigterm(_signum: int, _frame: object) -> None:
            cleanup_file.write_text("cleanup-started", encoding="utf-8")
            deadline = time.monotonic() + 2.0
            while not release_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise SystemExit(143)

        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _on_sigterm)

        time.sleep(20.0)
        return AnalyzerResult(status="found", summary="unreachable")
