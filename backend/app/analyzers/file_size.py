"""Example analyzer plugin that reports the uploaded file's size."""

from __future__ import annotations

from stat import S_ISREG

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer


def _format_size(num_bytes: int) -> str:
    """Format a byte count into a compact human-readable string."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


@register_analyzer
class FileSizeAnalyzer(BaseAnalyzer):
    """Minimal reference analyzer that inspects file size via ``stat``."""

    name = "file_size"
    label = "File Size"
    supported_mimes = frozenset({"image/*"})
    needs_password = False
    deep_only = False
    timeout = 5.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            info = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded file",
            )

        if not S_ISREG(info.st_mode):
            return AnalyzerResult(
                status="error",
                summary="Uploaded path is not a regular file",
            )

        size_bytes = info.st_size
        human_size = _format_size(size_bytes)
        return AnalyzerResult(
            status="nothing",
            summary=f"File size: {human_size} ({size_bytes} bytes)",
            output=f"Filename: {ctx.file_path.name}\nSize: {human_size} ({size_bytes} bytes)\n",
            meta={
                "size_bytes": size_bytes,
                "human_size": human_size,
            },
        )
