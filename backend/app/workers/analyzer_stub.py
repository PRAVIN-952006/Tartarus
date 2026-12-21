"""Minimal fallback analyzer contract used only until #159 is merged."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import Any, ClassVar, Literal

AnalyzerStatus = Literal["found", "nothing", "error", "timeout", "skipped"]


@dataclass(frozen=True, slots=True)
class StubAnalyzerContext:
    """Minimal context matching the planned analyzer plugin interface."""

    file_path: Path
    result_dir: Path
    mime: str
    deep: bool = False
    password: str | None = field(default=None, repr=False)
    submission_id: str = ""


@dataclass(slots=True)
class StubAnalyzerResult:
    """Minimal result matching the planned analyzer plugin interface."""

    status: AnalyzerStatus
    summary: str
    output: str = ""
    files: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


class StubFileInfoAnalyzer:
    """Fallback analyzer that reports file size until #159 plugins land."""

    name: ClassVar[str] = "file_info"
    label: ClassVar[str] = "File Info"
    supported_mimes: ClassVar[frozenset[str]] = frozenset({"image/*"})
    needs_password: ClassVar[bool] = False
    deep_only: ClassVar[bool] = False
    timeout: ClassVar[float] = 5.0

    def skip_reason(self, ctx: StubAnalyzerContext) -> str | None:
        if not ctx.mime.lower().startswith("image/"):
            return f"Unsupported MIME type: {ctx.mime}"
        return None

    def run(self, ctx: StubAnalyzerContext) -> StubAnalyzerResult:
        try:
            info = ctx.file_path.stat()
            if not S_ISREG(info.st_mode):
                return StubAnalyzerResult(
                    status="error",
                    summary="Uploaded path is not a regular file",
                )
            size = info.st_size
        except OSError:
            return StubAnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded file",
            )
        return StubAnalyzerResult(
            status="nothing",
            summary=f"File size: {size} bytes",
            output=f"Size: {size} bytes\n",
            meta={"size_bytes": size},
        )


def load_stub_analyzers() -> tuple[type[StubAnalyzerContext], tuple[Any, ...]]:
    """Return the fallback context class and built-in stub analyzer."""
    return StubAnalyzerContext, (StubFileInfoAnalyzer(),)
