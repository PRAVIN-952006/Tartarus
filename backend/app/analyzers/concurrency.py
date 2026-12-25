"""Bounded concurrency and resource management around ``run_analyzer``."""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import run_analyzer
from app.config import settings

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.05


def _validate_limit(max_concurrent: int | None) -> int:
    """Validate and resolve the concurrency limit as a positive integer."""
    limit = (
        settings.analyzer_max_workers
        if max_concurrent is None
        else max_concurrent
    )
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("max_concurrent must be a positive integer")
    return limit


class BoundedAnalyzerRunner:
    """Enforce a global concurrency limit around process-isolated ``run_analyzer``.

    A slot is acquired before spawning the analyzer subprocess and is released
    only after ``run_analyzer`` returns (meaning any child process has already
    finished or been terminated and reaped). Eligibility checks are delegated
    to ``run_analyzer`` so plugin ``skip_reason()`` / ``supports_mime()``
    failures are isolated consistently without duplicating runner logic.
    """

    def __init__(self, max_concurrent: int | None = None) -> None:
        limit = _validate_limit(max_concurrent)
        self._cond = threading.Condition()
        self._max_concurrent = limit
        self._active_count = 0
        self._waiting_count = 0
        self._peak_active = 0

    @property
    def max_concurrent(self) -> int:
        """Maximum number of simultaneously executing analyzer processes."""
        with self._cond:
            return self._max_concurrent

    @property
    def active_count(self) -> int:
        """Number of analyzer runs currently holding a concurrency slot."""
        with self._cond:
            return self._active_count

    @property
    def waiting_count(self) -> int:
        """Number of callers currently waiting for a concurrency slot."""
        with self._cond:
            return self._waiting_count

    @property
    def peak_active(self) -> int:
        """Highest observed ``active_count`` during this runner's lifetime."""
        with self._cond:
            return self._peak_active

    def reconfigure(self, max_concurrent: int | None = None) -> None:
        """Update the concurrency limit in place without dropping occupied slots.

        Existing active executions and waiting callers remain bound to the same
        condition and active slot counter, preventing a limit change while busy
        from allowing extra concurrent runs beyond ``max_concurrent``.
        """
        limit = _validate_limit(max_concurrent)
        with self._cond:
            self._max_concurrent = limit
            if self._active_count == 0 and self._waiting_count == 0:
                self._peak_active = 0
            self._cond.notify_all()

    def _acquire_slot(self, cancel_event: threading.Event | None) -> bool:
        """Acquire a concurrency permit, aborting early if ``cancel_event`` is set."""
        with self._cond:
            if cancel_event is not None and cancel_event.is_set():
                return False
            self._waiting_count += 1
            try:
                while self._active_count >= self._max_concurrent:
                    if cancel_event is not None and cancel_event.is_set():
                        return False
                    self._cond.wait(timeout=_POLL_SECONDS)
                if cancel_event is not None and cancel_event.is_set():
                    return False
                self._active_count += 1
                self._peak_active = max(self._peak_active, self._active_count)
                return True
            finally:
                self._waiting_count -= 1

    def run(
        self,
        analyzer: BaseAnalyzer,
        ctx: AnalyzerContext,
        *,
        cancel_event: threading.Event | None = None,
    ) -> AnalyzerResult:
        """Execute ``analyzer`` within the bounded concurrency limit."""
        if not self._acquire_slot(cancel_event):
            return AnalyzerResult(
                status="skipped",
                summary="Cancelled before execution",
            )

        try:
            return run_analyzer(analyzer, ctx, cancel_event=cancel_event)
        finally:
            with self._cond:
                self._active_count -= 1
                self._cond.notify_all()

    def run_all(
        self,
        analyzers: Sequence[BaseAnalyzer],
        ctx: AnalyzerContext,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, AnalyzerResult]:
        """Run ``analyzers`` for ``ctx`` and return results keyed by analyzer name."""
        results: dict[str, AnalyzerResult] = {}
        for analyzer in analyzers:
            try:
                results[analyzer.name] = self.run(
                    analyzer, ctx, cancel_event=cancel_event
                )
            except Exception as exc:  # noqa: BLE001 - isolate unexpected plugin failures
                error_type = type(exc).__name__
                logger.error(
                    "Analyzer %s failed unexpectedly with %s",
                    analyzer.name,
                    error_type,
                )
                results[analyzer.name] = AnalyzerResult(
                    status="error",
                    summary=f"{analyzer.label} failed unexpectedly ({error_type})"[:500],
                )
        return results


_runner_lock = threading.Lock()
_default_runner: BoundedAnalyzerRunner | None = None


def get_default_runner() -> BoundedAnalyzerRunner:
    """Return the shared process-wide ``BoundedAnalyzerRunner``."""
    global _default_runner
    with _runner_lock:
        if _default_runner is None:
            _default_runner = BoundedAnalyzerRunner(
                max_concurrent=settings.analyzer_max_workers
            )
        return _default_runner


def configure_max_concurrent_analyzers(
    max_concurrent: int | None = None,
) -> BoundedAnalyzerRunner:
    """Configure the shared ``BoundedAnalyzerRunner`` limit in place."""
    with _runner_lock:
        global _default_runner
        if _default_runner is None:
            _default_runner = BoundedAnalyzerRunner(max_concurrent=max_concurrent)
        else:
            _default_runner.reconfigure(max_concurrent=max_concurrent)
        return _default_runner


def run_analyzer_bounded(
    analyzer: BaseAnalyzer,
    ctx: AnalyzerContext,
    *,
    runner: BoundedAnalyzerRunner | None = None,
    cancel_event: threading.Event | None = None,
) -> AnalyzerResult:
    """Execute one analyzer using the shared or supplied ``BoundedAnalyzerRunner``."""
    target = runner if runner is not None else get_default_runner()
    return target.run(analyzer, ctx, cancel_event=cancel_event)


def run_analyzers_bounded(
    analyzers: Sequence[BaseAnalyzer],
    ctx: AnalyzerContext,
    *,
    runner: BoundedAnalyzerRunner | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, AnalyzerResult]:
    """Execute a sequence of analyzers using the shared or supplied runner."""
    target = runner if runner is not None else get_default_runner()
    return target.run_all(analyzers, ctx, cancel_event=cancel_event)
