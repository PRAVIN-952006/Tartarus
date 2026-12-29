"""Extract hidden payloads from JPEG images using outguess."""

from __future__ import annotations

import codecs
import errno
import os
import shutil
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISLNK, S_ISREG

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool

# Calibrated against OutGuess 0.4 rc=0 false extractions on random/wrong-key inputs
# (~38.3% uniform ASCII density; observed max 39.6%) vs genuine text (95-100%).
PRINTABLE_THRESHOLD = 0.85
MAX_EXTRACTED_BYTES = 16 * 1024 * 1024
_MIN_TEXT_BYTES = 4
_MIN_NON_WHITESPACE_CHARS = 3
_MIN_PRINTABLE_RUN = 3
_MAX_PREVIEW_CHARS = 2000

_JPEG_MARKER_BYTES = frozenset(range(0xE0, 0xF0)) | {0xDB, 0xC0, 0xC2, 0xC4, 0xDD, 0xFE}

# OutGuess reports capacity/length overflow on clean images or wrong keys cleanly via stderr.
_NO_PAYLOAD_MARKERS = (
    "extracted datalen is too long",
    "extracted data length",
)


@dataclass(frozen=True, slots=True)
class BinarySignature:
    """Detected binary file format and extension for an extracted payload."""

    name: str
    mime: str
    extension: str


@dataclass(frozen=True, slots=True)
class _SignatureRule:
    """Declarative binary signature matcher with structural sanity validation."""

    signature: BinarySignature
    prefixes: tuple[bytes, ...]
    min_length: int
    validator: Callable[[bytes], bool] | None = None


def _valid_pdf_version(data: bytes) -> bool:
    return 0x30 <= data[5] <= 0x39 and data[6] == 0x2E and 0x30 <= data[7] <= 0x39


_SIGNATURE_RULES: tuple[_SignatureRule, ...] = (
    _SignatureRule(
        BinarySignature("PNG", "image/png", ".png"),
        (b"\x89PNG\r\n\x1a\n",),
        min_length=12,
    ),
    _SignatureRule(
        BinarySignature("JPEG", "image/jpeg", ".jpg"),
        (b"\xff\xd8\xff",),
        min_length=12,
        validator=lambda d: d[3] in _JPEG_MARKER_BYTES,
    ),
    _SignatureRule(
        BinarySignature("GIF", "image/gif", ".gif"),
        (b"GIF87a", b"GIF89a"),
        min_length=13,
    ),
    _SignatureRule(
        BinarySignature("PDF", "application/pdf", ".pdf"),
        (b"%PDF-",),
        min_length=8,
        validator=_valid_pdf_version,
    ),
    _SignatureRule(
        BinarySignature("ZIP", "application/zip", ".zip"),
        (b"PK\x03\x04", b"PK\x05\x06"),
        min_length=22,
    ),
    # GZIP requires CM=8 (deflate), reserved FLG bits (0xE0) unset, and 10+8 byte frame min.
    _SignatureRule(
        BinarySignature("GZIP", "application/gzip", ".gz"),
        (b"\x1f\x8b\x08",),
        min_length=18,
        validator=lambda d: (d[3] & 0xE0) == 0,
    ),
    _SignatureRule(
        BinarySignature("7z", "application/x-7z-compressed", ".7z"),
        (b"7z\xbc\xaf\x27\x1c",),
        min_length=12,
    ),
    _SignatureRule(
        BinarySignature("RAR", "application/vnd.rar", ".rar"),
        (b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00"),
        min_length=12,
    ),
    # ELF requires valid EI_CLASS (1=32-bit, 2=64-bit) and EI_DATA (1=LE, 2=BE).
    _SignatureRule(
        BinarySignature("ELF", "application/x-elf", ".elf"),
        (b"\x7fELF",),
        min_length=16,
        validator=lambda d: d[4] in (1, 2) and d[5] in (1, 2),
    ),
)


@dataclass(frozen=True, slots=True)
class ExtractionAssessment:
    """Outcome of inspecting raw extracted bytes for real payload vs garbage."""

    meaningful: bool
    reason: str
    kind: str  # "binary" | "text" | "empty" | "garbage"
    size_bytes: int
    printable_ratio: float
    signature: BinarySignature | None = None


def detect_binary_signature(data: bytes) -> BinarySignature | None:
    """Return a validated binary file signature if *data* matches a known format."""
    length = len(data)
    for rule in _SIGNATURE_RULES:
        if (
            length >= rule.min_length
            and data.startswith(rule.prefixes)
            and (rule.validator is None or rule.validator(data))
        ):
            return rule.signature
    return None


def _is_printable_ascii_byte(byte: int) -> bool:
    """Return True for printable ASCII characters plus common whitespace."""
    return 0x20 <= byte <= 0x7E or byte in (0x09, 0x0A, 0x0D)


def _is_printable_char(char: str) -> bool:
    """Return True for printable Unicode text plus tab/newline/carriage-return."""
    return char in ("\t", "\n", "\r") or (ord(char) >= 0x20 and char.isprintable())


def _count_printable_units[T](
    units: Iterable[T],
    total: int,
    is_printable: Callable[[T], bool],
    is_whitespace: Callable[[T], bool],
) -> tuple[float, int, int, int]:
    """Return (printable_ratio, total_units, non_ws_printable, max_printable_run)."""
    printable_count = 0
    non_ws = 0
    run = 0
    max_run = 0
    for unit in units:
        if is_printable(unit):
            printable_count += 1
            if not is_whitespace(unit):
                non_ws += 1
            run += 1
            max_run = max(max_run, run)
        else:
            run = 0
    ratio = printable_count / total if total else 0.0
    return ratio, total, non_ws, max_run


def _strip_trailing_nul(data: bytes) -> bytes:
    """Ignore a single C-style trailing NUL terminator without masking embedded NULs."""
    return data[:-1] if data.endswith(b"\x00") else data


def _measure_printable_text(data: bytes) -> tuple[float, int, int, int]:
    """Measure printable proportion over decoded UTF-8 chars or raw bytes."""
    if b"\x00" not in data:
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            decoded = ""
        if decoded:
            return _count_printable_units(
                decoded,
                len(decoded),
                _is_printable_char,
                str.isspace,
            )

    return _count_printable_units(
        data,
        len(data),
        _is_printable_ascii_byte,
        lambda b: b in (0x20, 0x09, 0x0A, 0x0D),
    )


def assess_extracted_bytes(data: bytes) -> ExtractionAssessment:
    """Distinguish valid payloads (binary signatures or printable text) from garbage."""
    size_bytes = len(data)
    if size_bytes == 0:
        return ExtractionAssessment(
            meaningful=False,
            reason="Empty output",
            kind="empty",
            size_bytes=0,
            printable_ratio=0.0,
        )

    signature = detect_binary_signature(data)
    text_data = _strip_trailing_nul(data)
    ratio, _units, non_ws, max_run = _measure_printable_text(text_data)

    if signature is not None:
        return ExtractionAssessment(
            meaningful=True,
            reason=f"Recognized {signature.name} signature",
            kind="binary",
            size_bytes=size_bytes,
            printable_ratio=round(ratio, 4),
            signature=signature,
        )

    if (
        b"\x00" not in text_data
        and len(text_data) >= _MIN_TEXT_BYTES
        and non_ws >= _MIN_NON_WHITESPACE_CHARS
        and max_run >= _MIN_PRINTABLE_RUN
        and ratio >= PRINTABLE_THRESHOLD
    ):
        return ExtractionAssessment(
            meaningful=True,
            reason=f"Printable text ({ratio:.0%} printable)",
            kind="text",
            size_bytes=size_bytes,
            printable_ratio=round(ratio, 4),
        )

    return ExtractionAssessment(
        meaningful=False,
        reason=f"Unrecognized binary or random noise ({ratio:.0%} printable)",
        kind="garbage",
        size_bytes=size_bytes,
        printable_ratio=round(ratio, 4),
    )


def _redact(text: str, secret: str | None) -> str:
    """Strip any occurrence of *secret* from *text* before exposing it."""
    if secret and text:
        return text.replace(secret, "[REDACTED]")
    return text


def _is_no_payload_stderr(stderr: str) -> bool:
    """Return True when OutGuess exited non-zero only because no payload decoded."""
    lowered = stderr.lower()
    return any(marker in lowered for marker in _NO_PAYLOAD_MARKERS)


def _format_text_preview(data: bytes, secret: str | None) -> str | None:
    """Decode a bounded UTF-8 text prefix, redacting secrets before truncation."""
    secret_bytes = secret.encode("utf-8") if secret else b""
    max_slice = (_MAX_PREVIEW_CHARS * 4) + len(secret_bytes)
    content_len = len(data) - 1 if data.endswith(b"\x00") else len(data)

    truncated = content_len > max_slice
    raw_bytes = data[: min(content_len, max_slice)]
    if b"\x00" in raw_bytes:
        return None

    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        text = decoder.decode(raw_bytes, final=not truncated)
    except UnicodeDecodeError:
        return None

    text = _redact(text, secret)
    if len(text) > _MAX_PREVIEW_CHARS or truncated:
        return f"{text[:_MAX_PREVIEW_CHARS]}\n... (truncated)"
    return text


def _oversized_result(size_bytes: int, max_bytes: int) -> AnalyzerResult:
    """Build a consistent error result when extracted output exceeds *max_bytes*."""
    return AnalyzerResult(
        status="error",
        summary=(
            f"OutGuess extracted output exceeded the {max_bytes:,}-byte limit "
            f"({size_bytes:,} bytes)"
        ),
        meta={
            "reason": "output_too_large",
            "size_bytes": size_bytes,
            "max_bytes": max_bytes,
        },
    )


def _validate_and_read_extracted(
    path: Path,
    max_bytes: int,
) -> tuple[bytes | None, AnalyzerResult | None]:
    """Validate via lstat() and read a regular non-symlink file within *max_bytes*."""
    try:
        out_stat = path.lstat()
    except FileNotFoundError:
        return None, AnalyzerResult(
            status="error",
            summary="OutGuess reported success but produced no output file",
        )
    except OSError:
        return None, AnalyzerResult(
            status="error",
            summary="Unable to inspect extracted outguess output",
        )

    if S_ISLNK(out_stat.st_mode) or not S_ISREG(out_stat.st_mode):
        return None, AnalyzerResult(
            status="error",
            summary="OutGuess produced a symlink or non-regular output file",
        )

    if out_stat.st_size > max_bytes:
        return None, _oversized_result(out_stat.st_size, max_bytes)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, AnalyzerResult(
                status="error",
                summary="OutGuess produced a symlink or non-regular output file",
            )
        return None, AnalyzerResult(
            status="error",
            summary="Unable to open extracted outguess output",
        )

    try:
        with os.fdopen(fd, "rb") as handle:
            fd_stat = os.fstat(handle.fileno())
            if not S_ISREG(fd_stat.st_mode):
                return None, AnalyzerResult(
                    status="error",
                    summary="OutGuess produced a symlink or non-regular output file",
                )
            if fd_stat.st_size > max_bytes:
                return None, _oversized_result(fd_stat.st_size, max_bytes)

            extracted = handle.read(max_bytes + 1)
    except OSError:
        return None, AnalyzerResult(
            status="error",
            summary="Unable to read extracted outguess output",
        )

    if len(extracted) > max_bytes:
        return None, _oversized_result(len(extracted), max_bytes)

    return extracted, None


def _build_argv(input_path: str, output_path: str, password: str | None) -> list[str]:
    """Build the OutGuess CLI argument list without invoking a shell."""
    if password:
        return ["outguess", "-k", password, "-r", input_path, output_path]
    return ["outguess", "-r", input_path, output_path]


@register_analyzer
class OutGuessAnalyzer(BaseAnalyzer):
    """Analyzer plugin that extracts hidden outguess payloads from JPEG images."""

    name = "outguess"
    label = "OutGuess"
    supported_mimes = frozenset({"image/jpeg"})
    needs_password = False
    timeout = 30.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            info = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded JPEG file",
            )

        if not S_ISREG(info.st_mode):
            return AnalyzerResult(
                status="error",
                summary="Uploaded path is not a regular file",
            )

        ctx.result_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(
            prefix="outguess-",
            dir=ctx.result_dir,
        ) as tmp_dir:
            tmp_root = Path(tmp_dir)
            # OutGuess 0.4 selects its JPEG decoder strictly by filename suffix (.jpg/.JPG),
            # failing with "Unknown data type" on worker <sha256>.bin or .jpeg inputs.
            staged_input = tmp_root / "input.jpg"
            try:
                shutil.copyfile(ctx.file_path, staged_input)
            except OSError:
                return AnalyzerResult(
                    status="error",
                    summary="Unable to stage uploaded JPEG file for outguess",
                )

            tmp_out = tmp_root / "extracted"
            argv = _build_argv(
                str(staged_input.resolve()),
                str(tmp_out.resolve()),
                ctx.password,
            )

            try:
                proc = run_tool(argv, cwd=ctx.result_dir, timeout=self.timeout)
            except FileNotFoundError:
                return AnalyzerResult(
                    status="error",
                    summary="outguess binary is not installed",
                )
            except OSError:
                return AnalyzerResult(
                    status="error",
                    summary="Failed to execute outguess",
                )

            if proc.timed_out:
                return AnalyzerResult(
                    status="timeout",
                    summary=f"OutGuess timed out after {self.timeout:.0f}s",
                )

            if proc.returncode != 0:
                if _is_no_payload_stderr(proc.stderr):
                    return AnalyzerResult(
                        status="nothing",
                        summary="No outguess payload found",
                        output=_redact(proc.stderr, ctx.password),
                        meta={"reason": "no_payload"},
                    )
                return AnalyzerResult(
                    status="error",
                    summary=f"OutGuess exited with code {proc.returncode}",
                    output=_redact(proc.stderr or proc.stdout, ctx.password),
                )

            extracted, read_error = _validate_and_read_extracted(
                tmp_out,
                max_bytes=MAX_EXTRACTED_BYTES,
            )
            if read_error is not None:
                return read_error
            assert extracted is not None

            assessment = assess_extracted_bytes(extracted)
            if not assessment.meaningful:
                return AnalyzerResult(
                    status="nothing",
                    summary=(
                        "No meaningful outguess payload found "
                        f"({assessment.reason.lower()})"
                    ),
                    meta={
                        "reason": assessment.kind,
                        "size_bytes": assessment.size_bytes,
                        "printable_ratio": assessment.printable_ratio,
                        "printable_threshold": PRINTABLE_THRESHOLD,
                    },
                )

            ext = (
                assessment.signature.extension
                if assessment.signature is not None
                else ".txt"
            )
            filename = f"payload{ext}"
            out_dir = ctx.result_dir / self.name
            out_dir.mkdir(parents=True, exist_ok=True)
            final_path = out_dir / filename
            shutil.move(str(tmp_out), str(final_path))

        rel_path = f"{self.name}/{filename}"
        if assessment.signature is not None:
            sig = assessment.signature
            return AnalyzerResult(
                status="found",
                summary=(
                    f"Extracted {sig.name} payload via outguess "
                    f"({assessment.size_bytes} bytes)"
                ),
                output=(
                    f"Extracted binary payload successfully.\n\n"
                    f"File: {rel_path}\n"
                    f"Format: {sig.name} ({sig.mime})\n"
                    f"Size: {assessment.size_bytes} bytes\n"
                ),
                files=[rel_path],
                meta={
                    "kind": "binary",
                    "signature": sig.name,
                    "detected_mime": sig.mime,
                    "size_bytes": assessment.size_bytes,
                    "printable_ratio": assessment.printable_ratio,
                },
            )

        preview = _format_text_preview(extracted, ctx.password)
        output_lines = [
            "Extracted text payload successfully.",
            "",
            f"File: {rel_path}",
            f"Size: {assessment.size_bytes} bytes",
            f"Printable ratio: {assessment.printable_ratio:.1%}",
            "",
        ]
        if preview is not None:
            output_lines.append("Preview:")
            output_lines.append(preview)

        return AnalyzerResult(
            status="found",
            summary=f"Extracted outguess text payload ({assessment.size_bytes} bytes)",
            output="\n".join(output_lines) + "\n",
            files=[rel_path],
            meta={
                "kind": "text",
                "size_bytes": assessment.size_bytes,
                "printable_ratio": assessment.printable_ratio,
                "printable_threshold": PRINTABLE_THRESHOLD,
            },
        )
