"""Extract hidden payloads from JPEG and BMP files using steghide."""

from __future__ import annotations

import codecs
import shutil
import tempfile
from pathlib import Path
from stat import S_ISREG

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool

_MAX_PREVIEW_CHARS = 2000
_HARD_ERROR_MARKERS = (
    "could not open",
    "file format",
    "not supported",
    "corrupt",
    "permission denied",
)


def _candidate_passphrases(password: str | None) -> list[str]:
    """Return passphrases to try in order without mutating the user's input."""
    if password:
        return [password, ""]
    return [""]


def _is_hard_error(stderr: str) -> bool:
    """Distinguish broken/unreadable inputs from wrong passphrases."""
    lowered = stderr.lower()
    if "passphrase" in lowered or "embedded data" in lowered:
        return False
    return any(marker in lowered for marker in _HARD_ERROR_MARKERS)


def _read_preview(path: Path, secret: str | None) -> tuple[str | None, bool]:
    """Read a bounded UTF-8 prefix, redact any passphrase, and cap preview length."""
    secret_bytes = secret.encode("utf-8") if secret else b""
    max_read = (_MAX_PREVIEW_CHARS * 4) + len(secret_bytes)

    with path.open("rb") as handle:
        raw_bytes = handle.read(max_read + 1)

    file_truncated = len(raw_bytes) > max_read
    raw_bytes = raw_bytes[:max_read]

    if b"\x00" in raw_bytes:
        return None, False

    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        # Leave final=False when truncated so a split trailing UTF-8 char isn't treated as binary.
        text = decoder.decode(raw_bytes, final=not file_truncated)
    except UnicodeDecodeError:
        return None, False

    # Redact before truncating so a passphrase split at the boundary cannot leak.
    if secret:
        text = text.replace(secret, "[REDACTED]")

    if len(text) > _MAX_PREVIEW_CHARS or file_truncated:
        return f"{text[:_MAX_PREVIEW_CHARS]}\n... (truncated)", True
    return text, True


def _format_output(rel_path: str, size_bytes: int, preview: str | None) -> str:
    """Build the human-readable output text for a successful extraction."""
    lines = [
        "Extracted payload successfully.",
        "",
        f"File: {rel_path}",
        f"Size: {size_bytes} bytes",
        "",
    ]
    if preview is None:
        lines.append("Text preview unavailable (binary payload).")
    else:
        lines.append("Preview:")
        lines.append(preview)
    return "\n".join(lines) + "\n"


@register_analyzer
class SteghideAnalyzer(BaseAnalyzer):
    """Analyzer plugin that extracts steghide payloads from JPEG and BMP files."""

    name = "steghide"
    label = "Steghide"
    supported_mimes = frozenset({"image/jpeg", "image/bmp"})
    # Try an empty passphrase even when the user doesn't provide one.
    needs_password = False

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

        input_path = str(ctx.file_path.resolve())
        ctx.result_dir.mkdir(parents=True, exist_ok=True)

        for passphrase in _candidate_passphrases(ctx.password):
            try:
                info_proc = run_tool(
                    ["steghide", "info", input_path, "-p", passphrase],
                    cwd=ctx.result_dir,
                    timeout=self.timeout,
                )
            except FileNotFoundError:
                return AnalyzerResult(
                    status="error",
                    summary="steghide is not installed",
                )
            except OSError:
                return AnalyzerResult(
                    status="error",
                    summary="Failed to run steghide",
                )

            if info_proc.timed_out:
                return AnalyzerResult(
                    status="timeout",
                    summary="Steghide timed out",
                )

            if info_proc.returncode != 0:
                if _is_hard_error(info_proc.stderr):
                    return AnalyzerResult(
                        status="error",
                        summary="Steghide could not read the uploaded file",
                    )
                continue

            with tempfile.TemporaryDirectory(
                prefix="steghide-",
                dir=ctx.result_dir,
            ) as tmp_dir:
                tmp_out = Path(tmp_dir) / "out"
                try:
                    extract_proc = run_tool(
                        [
                            "steghide",
                            "extract",
                            "-sf",
                            input_path,
                            "-p",
                            passphrase,
                            "-xf",
                            str(tmp_out.resolve()),
                            "-f",
                        ],
                        cwd=ctx.result_dir,
                        timeout=self.timeout,
                    )
                except FileNotFoundError:
                    return AnalyzerResult(
                        status="error",
                        summary="steghide is not installed",
                    )
                except OSError:
                    return AnalyzerResult(
                        status="error",
                        summary="Failed to run steghide",
                    )

                if extract_proc.timed_out:
                    return AnalyzerResult(
                        status="timeout",
                        summary="Steghide timed out",
                    )

                if extract_proc.returncode != 0:
                    if _is_hard_error(extract_proc.stderr):
                        return AnalyzerResult(
                            status="error",
                            summary="Steghide could not extract from the uploaded file",
                        )
                    continue

                if not tmp_out.is_file():
                    return AnalyzerResult(
                        status="error",
                        summary="Steghide reported success but produced no output file",
                    )

                out_dir = ctx.result_dir / self.name
                out_dir.mkdir(parents=True, exist_ok=True)
                final_path = out_dir / "payload"
                shutil.move(str(tmp_out), str(final_path))

            try:
                size_bytes = final_path.stat().st_size
                preview, preview_available = _read_preview(final_path, ctx.password)
            except OSError:
                return AnalyzerResult(
                    status="error",
                    summary="Unable to read extracted payload",
                )

            rel_path = f"{self.name}/payload"
            return AnalyzerResult(
                status="found",
                summary=f"Extracted steghide payload ({size_bytes} bytes)",
                output=_format_output(rel_path, size_bytes, preview),
                files=[rel_path],
                meta={
                    "size_bytes": size_bytes,
                    "preview_available": preview_available,
                },
            )

        return AnalyzerResult(
            status="nothing",
            summary="No steghide payload found",
        )
