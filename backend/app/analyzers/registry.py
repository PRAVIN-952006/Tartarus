"""Automatic discovery, validation, selection, and safe execution of analyzers."""

from __future__ import annotations

import json
import logging
import math
import multiprocessing
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from inspect import isabstract, isclass
from pathlib import Path
from pkgutil import iter_modules

from app.analyzers.base import (
    AnalyzerContext,
    AnalyzerResult,
    BaseAnalyzer,
    normalize_mime,
)

logger = logging.getLogger(__name__)

# Matches ToolResult.tool so every registered analyzer name is storage-safe.
_ANALYZER_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
# Matches exact MIME types (image/png), top-level wildcards (image/*), or catch-all (*/*).
_MIME_PATTERN_RE = re.compile(
    r"^(\*/\*|[a-z0-9][a-z0-9.+-]*/(\*|[a-z0-9][a-z0-9.+-]*))$"
)
_INTERNAL_MODULES = frozenset({"base", "registry"})
_MAX_SUMMARY_LENGTH = 500
_TERMINATE_GRACE_SECONDS = 1.5


class _AnalyzerTerminated(BaseException):
    """Raised inside an isolated analyzer child on SIGTERM so cleanup runs."""


def _handle_sigterm(_signum: int, _frame: object) -> None:
    raise _AnalyzerTerminated()


def _bounded_summary(label: str, suffix: str) -> str:
    """Build a summary guaranteed to stay within AnalyzerResult's 500-char limit."""
    clean_label = label.strip() or "Analyzer"
    max_label_len = _MAX_SUMMARY_LENGTH - len(suffix)
    if max_label_len <= 0:
        return suffix[:_MAX_SUMMARY_LENGTH]
    if len(clean_label) > max_label_len:
        if max_label_len > 3:
            clean_label = clean_label[: max_label_len - 3].rstrip() + "..."
        else:
            clean_label = clean_label[:max_label_len]
    return f"{clean_label}{suffix}"


@dataclass(frozen=True, slots=True)
class PlannedAnalyzer:
    """One analyzer in a submission plan, paired with an optional skip result."""

    analyzer: BaseAnalyzer
    skipped: AnalyzerResult | None = None

    @property
    def should_run(self) -> bool:
        """Return ``True`` when the analyzer is eligible to execute."""
        return self.skipped is None


def validate_analyzer_class(cls: type[BaseAnalyzer]) -> None:
    """Validate that *cls* satisfies the plugin contract.

    Raises ``TypeError`` or ``ValueError`` with an actionable message so broken
    plugins fail immediately at startup rather than silently disappearing.
    """
    if not isclass(cls) or not issubclass(cls, BaseAnalyzer):
        raise TypeError("Analyzer plugin must be a subclass of BaseAnalyzer")
    if isabstract(cls):
        raise TypeError(f"{cls.__name__} is abstract and cannot be registered")

    name = getattr(cls, "name", None)
    if (
        not isinstance(name, str)
        or name in {".", ".."}
        or not _ANALYZER_NAME_RE.fullmatch(name)
    ):
        raise ValueError(
            f"{cls.__name__}: invalid analyzer name {name!r}; "
            "must match ^[a-z0-9_.-]{1,64}$ and not be '.' or '..'"
        )

    label = getattr(cls, "label", None)
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{cls.__name__}: label must be a non-empty string")

    supported_mimes = getattr(cls, "supported_mimes", None)
    if (
        not supported_mimes
        or isinstance(supported_mimes, (str, bytes))
        or not all(isinstance(item, str) for item in supported_mimes)
    ):
        raise ValueError(
            f"{cls.__name__}: supported_mimes must be a non-empty collection of MIME strings"
        )
    for raw_mime in supported_mimes:
        normalized = normalize_mime(raw_mime)
        if not _MIME_PATTERN_RE.fullmatch(normalized):
            raise ValueError(
                f"{cls.__name__}: invalid MIME pattern {raw_mime!r} in supported_mimes"
            )

    for flag in ("needs_password", "deep_only"):
        if not isinstance(getattr(cls, flag, None), bool):
            raise TypeError(f"{cls.__name__}: {flag} must be a bool")

    timeout = getattr(cls, "timeout", None)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(f"{cls.__name__}: timeout must be a finite positive number")


class _AnalyzerMetadataValueError(ValueError):
    """Invalid analyzer metadata detected during import."""


class _AnalyzerMetadataTypeError(TypeError):
    """Invalid analyzer metadata type detected during import."""


def register_analyzer(cls: type[BaseAnalyzer]) -> type[BaseAnalyzer]:
    """Validate and mark a :class:`BaseAnalyzer` subclass for plugin discovery.

    Using ``@register_analyzer`` is optional because :meth:`AnalyzerRegistry.discover`
    automatically finds every concrete :class:`BaseAnalyzer` subclass in
    ``app/analyzers/``, but decorating a class gives immediate import-time
    validation and clearly signals plugin intent.
    """
    try:
        validate_analyzer_class(cls)
    except ValueError as exc:
        raise _AnalyzerMetadataValueError(str(exc)) from exc
    except TypeError as exc:
        raise _AnalyzerMetadataTypeError(str(exc)) from exc

    cls._tartarus_registered = True  # type: ignore[attr-defined]
    return cls


class AnalyzerRegistry:
    """In-memory registry of validated analyzer plugin instances."""

    def __init__(self) -> None:
        self._analyzers: dict[str, BaseAnalyzer] = {}

    def register(self, analyzer_cls: type[BaseAnalyzer]) -> BaseAnalyzer:
        """Validate, instantiate, and register *analyzer_cls*."""
        validate_analyzer_class(analyzer_cls)
        if analyzer_cls.name in self._analyzers:
            existing = self._analyzers[analyzer_cls.name]
            if type(existing) is analyzer_cls:
                return existing
            raise ValueError(f"Duplicate analyzer name: {analyzer_cls.name}")
        instance = analyzer_cls()
        self._analyzers[analyzer_cls.name] = instance
        return instance

    @classmethod
    def discover(cls, package_name: str = "app.analyzers") -> AnalyzerRegistry:
        """Import every plugin module in *package_name* and register its analyzers."""
        package = import_module(package_name)
        package_path = getattr(package, "__path__", None)
        if package_path is None:
            raise ValueError(f"{package_name!r} is not a package")

        registry = cls()
        discovered_classes: list[type[BaseAnalyzer]] = []

        for module_info in sorted(iter_modules(package_path), key=lambda m: m.name):
            if (
                module_info.ispkg
                or module_info.name.startswith("_")
                or module_info.name in _INTERNAL_MODULES
            ):
                continue

            module_name = f"{package_name}.{module_info.name}"

            try:
                module = import_module(module_name)
            except (_AnalyzerMetadataValueError, _AnalyzerMetadataTypeError):
                raise
            except Exception as exc:  # noqa: BLE001 - isolate broken plugins
                logger.warning(
                    "Skipping analyzer module %s: %s",
                    module_name,
                    type(exc).__name__,
                )
                continue
            # Deduplicate aliases inside the same module with a set.
            module_classes = {
                candidate
                for candidate in vars(module).values()
                if isclass(candidate)
                and candidate is not BaseAnalyzer
                and issubclass(candidate, BaseAnalyzer)
                and not isabstract(candidate)
                and candidate.__module__ == module.__name__
            }
            discovered_classes.extend(
                sorted(module_classes, key=lambda item: item.__name__)
            )

        for analyzer_cls in sorted(
            discovered_classes,
            key=lambda item: (str(getattr(item, "name", "")), item.__name__),
        ):
            registry.register(analyzer_cls)

        return registry

    def all(self) -> tuple[BaseAnalyzer, ...]:
        """Return all registered analyzers sorted deterministically by name."""
        return tuple(self._analyzers[name] for name in sorted(self._analyzers))

    def get(self, name: str) -> BaseAnalyzer:
        """Look up a single analyzer by its unique ``name``."""
        try:
            return self._analyzers[name]
        except KeyError as exc:
            raise KeyError(f"Unknown analyzer: {name!r}") from exc

    def __len__(self) -> int:
        return len(self._analyzers)

    def __contains__(self, name: object) -> bool:
        return name in self._analyzers

    def select(self, ctx: AnalyzerContext) -> tuple[BaseAnalyzer, ...]:
        """Return only the analyzers eligible to run for *ctx*."""
        return tuple(
            analyzer
            for analyzer in self.all()
            if analyzer.skip_reason(ctx) is None
        )

    def plan(self, ctx: AnalyzerContext) -> tuple[PlannedAnalyzer, ...]:
        """Build a complete execution plan, pairing ineligible plugins with skip results."""
        planned: list[PlannedAnalyzer] = []
        for analyzer in self.all():
            reason = analyzer.skip_reason(ctx)
            skipped = (
                AnalyzerResult(status="skipped", summary=reason)
                if reason is not None
                else None
            )
            planned.append(PlannedAnalyzer(analyzer=analyzer, skipped=skipped))
        return tuple(planned)


def _process_group_alive(pgid: int) -> bool:
    """Return True if any process in the POSIX process group still exists."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_group_exit(
    process: multiprocessing.Process, pgid: int, timeout: float
) -> bool:
    """Wait until both the child process and every descendant in its group exit."""
    deadline = time.monotonic() + timeout
    remaining = deadline - time.monotonic()
    if remaining > 0 and process.is_alive():
        process.join(timeout=remaining)
    while True:
        if not process.is_alive() and not _process_group_alive(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        step = min(0.05, max(0.0, deadline - time.monotonic()))
        if process.is_alive():
            process.join(timeout=step)
        else:
            time.sleep(step)


def _terminate_process_group(process: multiprocessing.Process) -> None:
    """Gracefully terminate, then force-kill, the child's entire process group."""
    pid = process.pid
    if pid is None:
        return

    if os.name == "posix":
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            if process.is_alive():
                process.terminate()

        if _wait_for_group_exit(process, pid, _TERMINATE_GRACE_SECONDS):
            return

        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        if process.is_alive():
            process.kill()
        _wait_for_group_exit(process, pid, 2.0)
    else:
        process.terminate()
        process.join(timeout=_TERMINATE_GRACE_SECONDS)
        if process.is_alive():
            process.kill()
            process.join(timeout=2.0)


def _isolated_analyzer_child(
    analyzer: BaseAnalyzer, ctx: AnalyzerContext, destination: str
) -> None:
    """Execute one analyzer inside an isolated process group and write JSON."""
    if os.name == "posix":
        os.setsid()
        signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        result = analyzer.run(ctx)
    except _AnalyzerTerminated:
        sys.exit(128 + signal.SIGTERM)
    except (TimeoutError, subprocess.TimeoutExpired):
        payload: dict[str, object] = {"kind": "timeout"}
    except Exception as exc:  # noqa: BLE001 - isolate arbitrary plugin failures
        payload = {"kind": "error", "error_type": type(exc).__name__}
    else:
        if isinstance(result, AnalyzerResult):
            payload = {"kind": "ok", "result": result.model_dump(mode="json")}
        else:
            payload = {"kind": "invalid", "result_type": type(result).__name__}

    Path(destination).write_text(
        json.dumps(payload, ensure_ascii=False, default=str),
        encoding="utf-8",
    )


def run_analyzer(analyzer: BaseAnalyzer, ctx: AnalyzerContext) -> AnalyzerResult:
    """Skip or run one analyzer safely in an isolated subprocess with timeout enforcement.

    Each eligible analyzer runs in its own spawned process group so even a
    pure-Python infinite loop is terminated cleanly via SIGTERM -> SIGKILL
    without leaving background execution running. Only exception types are
    logged so secrets such as ``ctx.password`` never leak into logs.
    """
    reason = analyzer.skip_reason(ctx)
    if reason is not None:
        return AnalyzerResult(status="skipped", summary=reason)

    with tempfile.TemporaryDirectory(prefix="tartarus-analyzer-") as tmp_dir:
        destination = Path(tmp_dir) / "result.json"
        mp_ctx = multiprocessing.get_context("spawn")
        process = mp_ctx.Process(
            target=_isolated_analyzer_child,
            args=(analyzer, ctx, str(destination)),
        )
        try:
            process.start()
            process.join(analyzer.timeout)
            if process.is_alive():
                _terminate_process_group(process)
                logger.warning(
                    "Analyzer %s timed out after %.1fs",
                    analyzer.name,
                    analyzer.timeout,
                )
                return AnalyzerResult(
                    status="timeout",
                    summary=_bounded_summary(
                        analyzer.label, f" timed out after {analyzer.timeout:g}s"
                    ),
                )

            if process.exitcode != 0 or not destination.is_file():
                logger.error(
                    "Analyzer %s crashed with exit code %s",
                    analyzer.name,
                    process.exitcode,
                )
                return AnalyzerResult(
                    status="error",
                    summary=_bounded_summary(
                        analyzer.label,
                        f" crashed unexpectedly (exit code {process.exitcode})",
                    ),
                )

            payload = json.loads(destination.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - process boundary guard
            if process.pid is not None and process.is_alive():
                _terminate_process_group(process)
            logger.error(
                "Analyzer %s failed with %s", analyzer.name, type(exc).__name__
            )
            return AnalyzerResult(
                status="error",
                summary=_bounded_summary(
                    analyzer.label, f" failed unexpectedly ({type(exc).__name__})"
                ),
            )
        finally:
            if process.pid is not None and not process.is_alive():
                process.close()

    kind = payload.get("kind")
    if kind == "ok":
        return AnalyzerResult.model_validate(payload["result"])
    if kind == "timeout":
        logger.warning(
            "Analyzer %s timed out after %.1fs", analyzer.name, analyzer.timeout
        )
        return AnalyzerResult(
            status="timeout",
            summary=_bounded_summary(
                analyzer.label, f" timed out after {analyzer.timeout:g}s"
            ),
        )
    if kind == "invalid":
        result_type = str(payload.get("result_type", "unknown"))
        logger.error(
            "Analyzer %s returned invalid type %s", analyzer.name, result_type
        )
        return AnalyzerResult(
            status="error",
            summary=_bounded_summary(
                analyzer.label, " returned an invalid result object"
            ),
        )

    error_type = str(payload.get("error_type", "Exception"))
    logger.error("Analyzer %s failed with %s", analyzer.name, error_type)
    return AnalyzerResult(
        status="error",
        summary=_bounded_summary(
            analyzer.label, f" failed unexpectedly ({error_type})"
        ),
    )


@lru_cache(maxsize=1)
def get_default_registry() -> AnalyzerRegistry:
    """Return the cached default registry discovered from ``app.analyzers``."""
    return AnalyzerRegistry.discover("app.analyzers")


def discover_analyzers(package_name: str = "app.analyzers") -> tuple[BaseAnalyzer, ...]:
    """Convenience helper returning all discovered analyzers in *package_name*."""
    return AnalyzerRegistry.discover(package_name).all()
