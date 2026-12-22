"""Shared plugin contract for Tartarus analyzers.

Every forensic or steganography tool in Tartarus subclasses :class:`BaseAnalyzer`
and returns an :class:`AnalyzerResult`. Keeping this contract small and explicit
ensures adding a new tool only requires dropping a single file into
``backend/app/analyzers/``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.tool_result import ToolResult, ToolStatus

AnalyzerStatus = Literal["found", "nothing", "error", "timeout", "skipped"]

_ANALYZER_TO_TOOL_STATUS: dict[AnalyzerStatus, ToolStatus] = {
    "found": "ok",
    "nothing": "ok",
    "error": "error",
    "timeout": "error",
    "skipped": "skipped",
}


def normalize_mime(mime: str) -> str:
    """Lowercase a MIME type and drop optional parameters like ``; charset=...``."""
    return mime.split(";", 1)[0].strip().lower()


@dataclass(frozen=True, slots=True)
class AnalyzerContext:
    """Immutable inputs passed to every analyzer run.

    ``password`` is excluded from ``repr`` so passphrases are never accidentally
    written to logs or tracebacks.
    """

    file_path: Path
    result_dir: Path
    mime: str
    deep: bool = False
    password: str | None = field(default=None, repr=False)
    submission_id: str = ""

    @property
    def normalized_mime(self) -> str:
        """Return the canonical lowercase MIME type without parameters."""
        return normalize_mime(self.mime)


class AnalyzerResult(BaseModel):
    """Standardized output returned by every analyzer plugin."""

    model_config = ConfigDict(extra="forbid")

    status: AnalyzerStatus
    summary: str = Field(min_length=1, max_length=500)
    output: str = ""
    files: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)

    @field_validator("summary")
    @classmethod
    def summary_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("summary must not be blank")
        return cleaned

    @field_validator("files")
    @classmethod
    def validate_files(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw_path in value:
            path = raw_path.strip()
            if not path:
                raise ValueError("files must not contain blank paths")
            posix = PurePosixPath(path.replace("\\", "/"))
            normalized = posix.as_posix()
            if (
                PureWindowsPath(path).drive
                or PureWindowsPath(normalized).drive
                or posix.is_absolute()
                or not posix.parts
                or ".." in posix.parts
            ):
                raise ValueError(
                    "files must be relative paths inside the submission result_dir"
                )
            cleaned.append(normalized)
        return cleaned

    def to_tool_result(
        self,
        *,
        submission_id: str,
        tool: str,
        duration_ms: int,
    ) -> ToolResult:
        """Convert this plugin output into the MongoDB ``ToolResult`` model."""
        return ToolResult(
            submission_id=submission_id,
            tool=tool,
            status=_ANALYZER_TO_TOOL_STATUS[self.status],
            summary=self.summary,
            output={
                "analyzer_status": self.status,
                "text": self.output,
                "meta": dict(self.meta),
            },
            files=list(self.files),
            duration_ms=duration_ms,
        )


class BaseAnalyzer(ABC):
    """Abstract base class implemented by all Tartarus analyzer plugins.

    Subclasses must declare ``name``, ``label``, and ``supported_mimes``, and
    implement :meth:`run`. Optional flags control whether the plugin requires
    deep analysis mode, a passphrase, or a custom timeout.
    """

    name: ClassVar[str]
    label: ClassVar[str]
    supported_mimes: ClassVar[frozenset[str]] = frozenset()
    needs_password: ClassVar[bool] = False
    deep_only: ClassVar[bool] = False
    timeout: ClassVar[float] = 30.0

    @classmethod
    def supports_mime(cls, mime: str) -> bool:
        """Return whether this analyzer supports *mime*.

        Supports exact MIME matches (``"image/png"``), top-level wildcards
        (``"image/*"``), and catch-all wildcards (``"*/*"``).
        """
        normalized = normalize_mime(mime)
        if not normalized or "/" not in normalized:
            return False
        mime_type, _ = normalized.split("/", 1)
        accepted = {normalize_mime(item) for item in cls.supported_mimes}
        return bool({normalized, f"{mime_type}/*", "*/*"} & accepted)

    def skip_reason(self, ctx: AnalyzerContext) -> str | None:
        """Return a human-readable skip reason, or ``None`` if eligible to run."""
        if not self.supports_mime(ctx.mime):
            return f"Unsupported MIME type: {ctx.normalized_mime or ctx.mime}"
        if self.deep_only and not ctx.deep:
            return "Requires deep analysis mode"
        if self.needs_password and not ctx.password:
            return "Requires a passphrase"
        return None

    @abstractmethod
    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        """Run analysis on ``ctx.file_path`` and return an :class:`AnalyzerResult`."""
        raise NotImplementedError
