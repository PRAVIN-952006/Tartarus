"""Automatic discovery, validation, selection, and safe execution of analyzers."""

from __future__ import annotations

import logging
import math
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from inspect import isabstract, isclass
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
_MIME_PATTERN_RE = re.compile(r"^(\*|[a-z0-9][a-z0-9.+-]*)/(\*|[a-z0-9][a-z0-9.+-]*)$")
_INTERNAL_MODULES = frozenset({"base", "registry"})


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


def register_analyzer(cls: type[BaseAnalyzer]) -> type[BaseAnalyzer]:
    """Validate and mark a :class:`BaseAnalyzer` subclass for plugin discovery.

    Using ``@register_analyzer`` is optional because :meth:`AnalyzerRegistry.discover`
    automatically finds every concrete :class:`BaseAnalyzer` subclass in
    ``app/analyzers/``, but decorating a class gives immediate import-time
    validation and clearly signals plugin intent.
    """
    validate_analyzer_class(cls)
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

            module = import_module(f"{package_name}.{module_info.name}")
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


def run_analyzer(analyzer: BaseAnalyzer, ctx: AnalyzerContext) -> AnalyzerResult:
    """Skip or run one analyzer safely, isolating timeouts and unexpected crashes.

    Only exception types are logged so secrets such as ``ctx.password`` can never
    leak into application logs.
    """
    reason = analyzer.skip_reason(ctx)
    if reason is not None:
        return AnalyzerResult(status="skipped", summary=reason)

    try:
        result = analyzer.run(ctx)
    except (TimeoutError, subprocess.TimeoutExpired):
        logger.warning(
            "Analyzer %s timed out after %.1fs", analyzer.name, analyzer.timeout
        )
        return AnalyzerResult(
            status="timeout",
            summary=f"{analyzer.label} timed out after {analyzer.timeout:g}s",
        )
    except Exception as exc:  # noqa: BLE001 - a single broken plugin must not crash the worker
        logger.error("Analyzer %s failed with %s", analyzer.name, type(exc).__name__)
        return AnalyzerResult(
            status="error",
            summary=f"{analyzer.label} failed unexpectedly ({type(exc).__name__})",
        )

    if not isinstance(result, AnalyzerResult):
        logger.error(
            "Analyzer %s returned invalid type %s",
            analyzer.name,
            type(result).__name__,
        )
        return AnalyzerResult(
            status="error",
            summary=f"{analyzer.label} returned an invalid result object",
        )

    return result


@lru_cache(maxsize=1)
def get_default_registry() -> AnalyzerRegistry:
    """Return the cached default registry discovered from ``app.analyzers``."""
    return AnalyzerRegistry.discover("app.analyzers")


def discover_analyzers(package_name: str = "app.analyzers") -> tuple[BaseAnalyzer, ...]:
    """Convenience helper returning all discovered analyzers in *package_name*."""
    return AnalyzerRegistry.discover(package_name).all()
