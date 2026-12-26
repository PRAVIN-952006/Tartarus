"""PNG chunk, CRC-32, and trailing-data inspector using pngcheck and Python parsing."""

from __future__ import annotations

import io
import os
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Any, BinaryIO

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Critical and registered public chunks from the W3C PNG specification (+ APNG).
STANDARD_PNG_CHUNKS = frozenset(
    {
        "IHDR",
        "PLTE",
        "IDAT",
        "IEND",
        "cHRM",
        "gAMA",
        "iCCP",
        "sBIT",
        "sRGB",
        "cICP",
        "mDCV",
        "cLLI",
        "bKGD",
        "hIST",
        "tRNS",
        "pHYs",
        "sPLT",
        "tIME",
        "iTXt",
        "tEXt",
        "zTXt",
        "eXIf",
        "acTL",
        "fcTL",
        "fdAT",
    }
)

TEXT_CHUNK_TYPES = frozenset({"tEXt", "zTXt", "iTXt"})
_MAX_TEXT_DECOMPRESS_BYTES = 2 * 1024 * 1024
_MAX_TEXT_CHUNK_BYTES = 2 * 1024 * 1024
_MAX_TEXT_PREVIEW_CHARS = 500
_MIN_KEYWORD_BYTES = 1
_MAX_KEYWORD_BYTES = 79
_MAX_TRAILER_PREVIEW_BYTES = 32
_CRC_READ_BLOCK_BYTES = 64 * 1024
_MAX_STORED_CHUNKS = 512
_MAX_STORED_TEXT_CHUNKS = 200
_MAX_STORED_ANOMALIES = 100

_PNGCHECK_CHUNK_RE = re.compile(
    r"^\s*chunk\s+(?P<type>.{4})\s+at\s+offset\s+(?P<offset>0x[0-9a-fA-F]+),\s+length\s+(?P<length>\d+)",
)
_PNGCHECK_AFTER_IEND_RE = re.compile(
    r"(?:After IEND:\s*(?P<bytes>\d+)\s*bytes|additional data after IEND)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DecompressedText:
    """Outcome of bounded zlib decompression for zTXt/iTXt payloads."""

    text: str
    truncated_by_limit: bool
    incomplete_stream: bool


@dataclass(frozen=True)
class ParsedPng:
    """Structured result of streaming Python PNG chunk inspection."""

    chunks: list[dict[str, Any]]
    chunk_count: int
    chunks_truncated_in_meta: bool
    text_chunks: list[dict[str, Any]]
    text_chunk_count: int
    non_standard_chunks: list[str]
    non_standard_count: int
    bad_crc_chunks: list[str]
    bad_crc_count: int
    ihdr_crc_mismatch: bool
    ihdr_count: int
    duplicate_ihdr: bool
    missing_ihdr: bool
    missing_idat: bool
    ihdr_not_first: bool
    invalid_ihdr_length: bool
    invalid_iend_length: bool
    dimensions: dict[str, int] | None
    trailing_bytes: int
    trailing_offset: int | None
    trailing_preview: str | None
    missing_iend: bool
    truncated: bool


def _decompress_bounded(raw: bytes, *, encoding: str) -> DecompressedText:
    """Decompress a zlib stream with a size bound and explicit EOF verification."""
    if len(raw) == 0:
        return DecompressedText(
            text="",
            truncated_by_limit=False,
            incomplete_stream=True,
        )

    decompressor = zlib.decompressobj()
    out = decompressor.decompress(raw, _MAX_TEXT_DECOMPRESS_BYTES)
    truncated_by_limit = bool(decompressor.unconsumed_tail)
    if not truncated_by_limit:
        out += decompressor.flush()
    incomplete_stream = (not truncated_by_limit) and (not decompressor.eof)

    text = out.decode(encoding, errors="replace")
    if truncated_by_limit:
        text = f"{text[:_MAX_TEXT_PREVIEW_CHARS]}... [truncated at preview limit]"
    elif incomplete_stream:
        text = f"{text[:_MAX_TEXT_PREVIEW_CHARS]} [incomplete compressed stream]"
    else:
        text = text[:_MAX_TEXT_PREVIEW_CHARS]

    return DecompressedText(
        text=text,
        truncated_by_limit=truncated_by_limit,
        incomplete_stream=incomplete_stream,
    )


def _parse_keyword(keyword_raw: bytes) -> tuple[str, bool, int]:
    """Validate PNG 1-79 byte keyword length before decoding and cap stored text."""
    kw_len = len(keyword_raw)
    invalid_keyword = not (_MIN_KEYWORD_BYTES <= kw_len <= _MAX_KEYWORD_BYTES)
    # Slice before decoding so a huge malformed keyword never allocates or enters metadata.
    keyword = keyword_raw[:_MAX_KEYWORD_BYTES].decode("latin-1", errors="replace")
    return keyword, invalid_keyword, kw_len


def _decode_text_chunk(chunk_type: str, chunk_data: bytes, index: int) -> dict[str, Any] | None:
    """Decode PNG tEXt/zTXt (Latin-1) and iTXt (UTF-8) payloads into keyword and text."""
    if chunk_type == "tEXt":
        keyword_raw, sep, value_raw = chunk_data.partition(b"\x00")
        if not sep:
            return None
        keyword, invalid_keyword, kw_len = _parse_keyword(keyword_raw)
        text = value_raw[:_MAX_TEXT_PREVIEW_CHARS].decode("latin-1", errors="replace")
        return {
            "index": index,
            "type": chunk_type,
            "keyword": keyword,
            "keyword_length": kw_len,
            "invalid_keyword": invalid_keyword,
            "text": text,
            "compressed": False,
            "truncated": False,
            "incomplete_stream": False,
        }

    if chunk_type == "zTXt":
        keyword_raw, sep, rest = chunk_data.partition(b"\x00")
        if not sep or len(rest) < 1:
            return None
        keyword, invalid_keyword, kw_len = _parse_keyword(keyword_raw)
        comp_method = rest[0]
        truncated_by_limit = False
        incomplete_stream = False
        if comp_method != 0:
            text = f"[unsupported compression method {comp_method}]"
        else:
            try:
                decompressed = _decompress_bounded(rest[1:], encoding="latin-1")
                text = decompressed.text
                truncated_by_limit = decompressed.truncated_by_limit
                incomplete_stream = decompressed.incomplete_stream
            except zlib.error:
                text = "[corrupt compressed zTXt payload]"
                incomplete_stream = True
        return {
            "index": index,
            "type": chunk_type,
            "keyword": keyword,
            "keyword_length": kw_len,
            "invalid_keyword": invalid_keyword,
            "text": text,
            "compressed": True,
            "truncated": truncated_by_limit,
            "incomplete_stream": incomplete_stream,
        }

    if chunk_type == "iTXt":
        keyword_raw, sep, rest = chunk_data.partition(b"\x00")
        if not sep or len(rest) < 2:
            return None
        keyword, invalid_keyword, kw_len = _parse_keyword(keyword_raw)
        comp_flag = rest[0]
        comp_method = rest[1]
        after_flags = rest[2:]
        _, sep1, after_lang = after_flags.partition(b"\x00")
        if not sep1:
            return None
        _, sep2, text_raw = after_lang.partition(b"\x00")
        if not sep2:
            return None
        truncated_by_limit = False
        incomplete_stream = False
        if comp_flag == 1:
            if comp_method != 0:
                text = f"[unsupported compression method {comp_method}]"
            else:
                try:
                    decompressed = _decompress_bounded(text_raw, encoding="utf-8")
                    text = decompressed.text
                    truncated_by_limit = decompressed.truncated_by_limit
                    incomplete_stream = decompressed.incomplete_stream
                except zlib.error:
                    text = "[corrupt compressed iTXt payload]"
                    incomplete_stream = True
        else:
            text = text_raw[:_MAX_TEXT_PREVIEW_CHARS * 4].decode("utf-8", errors="replace")[
                :_MAX_TEXT_PREVIEW_CHARS
            ]
        return {
            "index": index,
            "type": chunk_type,
            "keyword": keyword,
            "keyword_length": kw_len,
            "invalid_keyword": invalid_keyword,
            "text": text,
            "compressed": comp_flag == 1,
            "truncated": truncated_by_limit,
            "incomplete_stream": incomplete_stream,
        }

    return None


def _format_trailer_preview(trailing: bytes) -> str:
    """Format a compact hex + ASCII preview of bytes found after IEND."""
    sample = trailing[:_MAX_TRAILER_PREVIEW_BYTES]
    hex_part = sample.hex(" ")
    ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in sample)
    return f"{hex_part} | {ascii_part}"


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read *size* bytes or fewer if EOF is reached early."""
    if size <= 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            break
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _crc_and_capture(
    stream: BinaryIO,
    raw_type: bytes,
    length: int,
    *,
    capture_limit: int,
) -> tuple[int, bytes | None, bool]:
    """Stream chunk payload in 64 KiB blocks to compute CRC-32 with O(1) memory."""
    crc = zlib.crc32(raw_type)
    captured: bytearray | None = bytearray() if length <= capture_limit else None
    remaining = length
    while remaining > 0:
        block = stream.read(min(_CRC_READ_BLOCK_BYTES, remaining))
        if not block:
            return 0, None, True
        crc = zlib.crc32(block, crc)
        if captured is not None:
            captured.extend(block)
        remaining -= len(block)
    return crc & 0xFFFFFFFF, bytes(captured) if captured is not None else None, False


def _parse_png_stream(stream: BinaryIO, total_len: int) -> ParsedPng:
    """Stream every chunk in a PNG binary stream with bounded metadata storage."""
    sig = _read_exact(stream, len(PNG_SIGNATURE))
    if sig != PNG_SIGNATURE:
        raise ValueError("File does not have a valid PNG signature")

    chunks: list[dict[str, Any]] = []
    chunk_count = 0
    chunks_truncated_in_meta = False
    text_chunks: list[dict[str, Any]] = []
    text_chunk_count = 0
    non_standard_chunks: list[str] = []
    non_standard_count = 0
    bad_crc_chunks: list[str] = []
    bad_crc_count = 0

    ihdr_count = 0
    has_idat = False
    ihdr_not_first = False
    invalid_ihdr_length = False
    invalid_iend_length = False
    ihdr_crc_mismatch = False
    dimensions: dict[str, int] | None = None
    trailing_bytes = 0
    trailing_offset: int | None = None
    trailing_preview: str | None = None
    found_iend = False
    truncated = False

    offset = len(PNG_SIGNATURE)
    while offset < total_len:
        header = _read_exact(stream, 8)
        if len(header) < 8:
            truncated = True
            break

        length = struct.unpack(">I", header[:4])[0]
        if offset + 12 + length > total_len:
            truncated = True
            break

        raw_type = header[4:8]
        chunk_type = raw_type.decode("latin-1", errors="replace")

        capture_limit = 0
        if chunk_type == "IHDR":
            capture_limit = 64
        elif chunk_type in TEXT_CHUNK_TYPES and len(text_chunks) < _MAX_STORED_TEXT_CHUNKS:
            capture_limit = _MAX_TEXT_CHUNK_BYTES

        expected_crc, chunk_data, eof_in_payload = _crc_and_capture(
            stream,
            raw_type,
            length,
            capture_limit=capture_limit,
        )
        if eof_in_payload:
            truncated = True
            break

        crc_bytes = _read_exact(stream, 4)
        if len(crc_bytes) < 4:
            truncated = True
            break
        stored_crc = struct.unpack(">I", crc_bytes)[0]
        crc_valid = stored_crc == expected_crc
        standard = chunk_type in STANDARD_PNG_CHUNKS
        index = chunk_count
        chunk_count += 1

        if chunk_type == "IHDR":
            ihdr_count += 1
            if ihdr_count == 1:
                if index != 0:
                    ihdr_not_first = True
                if length != 13:
                    invalid_ihdr_length = True
                elif chunk_data is not None and len(chunk_data) >= 8:
                    width, height = struct.unpack(">II", chunk_data[:8])
                    dimensions = {"width": width, "height": height}
                if not crc_valid:
                    ihdr_crc_mismatch = True
        elif chunk_type == "IDAT":
            has_idat = True
        elif chunk_type == "IEND" and length != 0:
            invalid_iend_length = True

        if not crc_valid:
            bad_crc_count += 1
            if len(bad_crc_chunks) < _MAX_STORED_ANOMALIES:
                bad_crc_chunks.append(chunk_type)
        if not standard:
            non_standard_count += 1
            if len(non_standard_chunks) < _MAX_STORED_ANOMALIES:
                non_standard_chunks.append(chunk_type)

        if len(chunks) < _MAX_STORED_CHUNKS:
            chunks.append(
                {
                    "index": index,
                    "offset": offset,
                    "offset_hex": f"0x{offset:08x}",
                    "type": chunk_type,
                    "length": length,
                    "stored_crc": f"0x{stored_crc:08x}",
                    "expected_crc": f"0x{expected_crc:08x}",
                    "crc_valid": crc_valid,
                    "standard": standard,
                }
            )
        else:
            chunks_truncated_in_meta = True

        if chunk_type in TEXT_CHUNK_TYPES:
            text_chunk_count += 1
            if chunk_data is not None and len(text_chunks) < _MAX_STORED_TEXT_CHUNKS:
                decoded = _decode_text_chunk(chunk_type, chunk_data, index)
                if decoded is not None:
                    text_chunks.append(decoded)
            elif chunk_data is None and len(text_chunks) < _MAX_STORED_TEXT_CHUNKS:
                text_chunks.append(
                    {
                        "index": index,
                        "type": chunk_type,
                        "keyword": "",
                        "text": f"[text chunk skipped: {length} bytes exceeds limit]",
                        "compressed": chunk_type in {"zTXt", "iTXt"},
                        "truncated": True,
                        "incomplete_stream": False,
                    }
                )

        offset += 12 + length
        if chunk_type == "IEND":
            found_iend = True
            trailing_bytes = total_len - offset
            if trailing_bytes > 0:
                trailing_offset = offset
                sample = _read_exact(stream, _MAX_TRAILER_PREVIEW_BYTES)
                trailing_preview = _format_trailer_preview(sample)
            break

    return ParsedPng(
        chunks=chunks,
        chunk_count=chunk_count,
        chunks_truncated_in_meta=chunks_truncated_in_meta,
        text_chunks=text_chunks,
        text_chunk_count=text_chunk_count,
        non_standard_chunks=non_standard_chunks,
        non_standard_count=non_standard_count,
        bad_crc_chunks=bad_crc_chunks,
        bad_crc_count=bad_crc_count,
        ihdr_crc_mismatch=ihdr_crc_mismatch,
        ihdr_count=ihdr_count,
        duplicate_ihdr=ihdr_count > 1,
        missing_ihdr=ihdr_count == 0,
        missing_idat=not has_idat,
        ihdr_not_first=ihdr_not_first,
        invalid_ihdr_length=invalid_ihdr_length,
        invalid_iend_length=invalid_iend_length,
        dimensions=dimensions,
        trailing_bytes=trailing_bytes,
        trailing_offset=trailing_offset,
        trailing_preview=trailing_preview,
        missing_iend=not found_iend,
        truncated=truncated,
    )


def parse_png_chunks(data: bytes) -> ParsedPng:
    """Parse every PNG chunk in *data*, checking CRC-32 values and trailing bytes."""
    return _parse_png_stream(io.BytesIO(data), total_len=len(data))


def parse_png_file(path: Path) -> ParsedPng:
    """Stream-parse a PNG file from disk without buffering large payloads in memory."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        total_len = fh.tell()
        fh.seek(0, os.SEEK_SET)
        return _parse_png_stream(fh, total_len=total_len)


def parse_pngcheck_output(
    stdout: str,
    stderr: str,
    returncode: int | None,
    *,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Extract bounded chunk listings, error notices, and trailer clues from pngcheck -v."""
    combined = "\n".join(part for part in (stdout, stderr) if part).splitlines()
    chunks: list[dict[str, Any]] = []
    chunk_count = 0
    errors: list[str] = []
    after_iend_bytes: int | None = None
    summary_line: str | None = None

    for raw_line in combined:
        line = raw_line.strip()
        if not line:
            continue

        chunk_match = _PNGCHECK_CHUNK_RE.match(raw_line)
        if chunk_match:
            chunk_count += 1
            if len(chunks) < _MAX_STORED_CHUNKS:
                chunks.append(
                    {
                        "type": chunk_match.group("type"),
                        "offset": chunk_match.group("offset"),
                        "length": int(chunk_match.group("length")),
                    }
                )
            continue

        trailer_match = _PNGCHECK_AFTER_IEND_RE.search(line)
        if trailer_match:
            byte_str = trailer_match.group("bytes")
            if byte_str is not None:
                after_iend_bytes = int(byte_str)
            if len(errors) < _MAX_STORED_ANOMALIES:
                errors.append(line)
            continue

        if line.startswith("File: "):
            continue

        if "No errors detected" in line:
            summary_line = line
            continue

        line_lower = line.lower()
        if (
            "ERROR" in line
            or any(
                token in line_lower
                for token in (
                    "crc error",
                    "errors detected",
                    "error:",
                    "illegal",
                    "invalid",
                    "unrecognized",
                )
            )
        ):
            if len(errors) < _MAX_STORED_ANOMALIES:
                errors.append(line)
            continue

    return {
        "available": True,
        "returncode": returncode,
        "timed_out": timed_out,
        "chunk_count": chunk_count,
        "chunks": chunks,
        "errors": errors,
        "after_iend_bytes": after_iend_bytes,
        "summary_line": summary_line,
    }


def _build_findings(parsed: ParsedPng, pngcheck_info: dict[str, Any]) -> list[str]:
    """Build concise, human-readable finding labels ordered by severity."""
    findings: list[str] = []
    if parsed.ihdr_crc_mismatch:
        ihdr = next((c for c in parsed.chunks if c["type"] == "IHDR"), None)
        if ihdr is not None:
            findings.append(
                f"IHDR CRC mismatch (stored {ihdr['stored_crc']}, expected {ihdr['expected_crc']})"
            )
        else:
            findings.append("IHDR CRC mismatch")

    if parsed.missing_ihdr:
        findings.append("missing mandatory IHDR chunk")
    else:
        if parsed.duplicate_ihdr:
            findings.append(f"duplicate IHDR chunk ({parsed.ihdr_count} occurrences)")
        if parsed.ihdr_not_first:
            findings.append("IHDR chunk must appear first")
    if parsed.invalid_ihdr_length:
        findings.append("invalid IHDR chunk length")
    if parsed.dimensions is not None and (
        parsed.dimensions["width"] == 0 or parsed.dimensions["height"] == 0
    ):
        findings.append("invalid zero dimension in IHDR")
    if parsed.invalid_iend_length:
        findings.append("non-empty IEND chunk")
    if parsed.missing_idat:
        findings.append("missing mandatory IDAT chunk")

    other_bad = [c for c in parsed.bad_crc_chunks if c != "IHDR"]
    if other_bad:
        findings.append(f"CRC mismatch in {', '.join(other_bad[:10])}")

    if parsed.non_standard_count > 0:
        unique_nonstd = list(dict.fromkeys(parsed.non_standard_chunks))
        findings.append(
            f"{parsed.non_standard_count} non-standard chunk(s): {', '.join(unique_nonstd[:10])}"
        )

    if parsed.trailing_bytes > 0:
        findings.append(f"{parsed.trailing_bytes} trailing bytes after IEND")
    elif pngcheck_info.get("after_iend_bytes"):
        findings.append(
            f"{pngcheck_info['after_iend_bytes']} trailing bytes after IEND (pngcheck)"
        )

    if parsed.truncated:
        findings.append("truncated PNG chunk structure")
    elif parsed.missing_iend:
        findings.append("missing IEND chunk")

    incomplete_text = [tc for tc in parsed.text_chunks if tc.get("incomplete_stream")]
    if incomplete_text:
        labels = [f"{item['type']}({item['keyword'] or 'empty'})" for item in incomplete_text]
        findings.append(f"incomplete compressed stream in {', '.join(labels[:4])}")

    truncated_text = [tc for tc in parsed.text_chunks if tc.get("truncated")]
    if truncated_text:
        labels = [f"{item['type']}({item['keyword'] or 'empty'})" for item in truncated_text]
        findings.append(f"compressed text exceeded preview limit in {', '.join(labels[:4])}")

    invalid_kw_text = [tc for tc in parsed.text_chunks if tc.get("invalid_keyword")]
    if invalid_kw_text:
        labels = [f"{item['type']}({item['keyword_length']}B)" for item in invalid_kw_text]
        findings.append(
            f"invalid text keyword length (1-79 bytes required) in {', '.join(labels[:4])}"
        )

    if parsed.text_chunk_count > 0:
        labels = [f"{item['type']}({item['keyword'] or 'empty'})" for item in parsed.text_chunks]
        findings.append(f"{parsed.text_chunk_count} text chunk(s): {', '.join(labels[:4])}")

    if pngcheck_info.get("errors") and not findings:
        findings.append(f"pngcheck reported: {pngcheck_info['errors'][0]}")

    return findings


def _format_output(
    filename: str,
    parsed: ParsedPng,
    findings: list[str],
    pngcheck_info: dict[str, Any],
) -> str:
    """Format a readable inspection report with bounded chunk table and findings."""
    lines: list[str] = [f"File: {filename}"]
    if parsed.dimensions is not None:
        lines.append(
            f"Dimensions (IHDR): {parsed.dimensions['width']} x {parsed.dimensions['height']}"
        )
    lines.append(f"Chunks parsed: {parsed.chunk_count}")

    if findings:
        lines.append("")
        lines.append("Findings:")
        for item in findings:
            lines.append(f"  - {item}")
    else:
        lines.append("Findings: None (all chunks standard, CRCs valid, no trailing data)")

    if parsed.text_chunks:
        lines.append("")
        lines.append("Text Chunks:")
        for tc in parsed.text_chunks:
            lines.append(
                f"  - [{tc['index']}] {tc['type']} {tc['keyword']!r}: {tc['text']}"
            )

    if parsed.trailing_bytes > 0 and parsed.trailing_offset is not None:
        lines.append("")
        lines.append(
            f"Trailing Data After IEND: {parsed.trailing_bytes} bytes at offset 0x{parsed.trailing_offset:08x}"
        )
        if parsed.trailing_preview:
            lines.append(f"  Preview: {parsed.trailing_preview}")

    lines.append("")
    lines.append("Chunk Table:")
    lines.append("  #   Offset      Type  Length    Stored CRC   Expected CRC  CRC   Std")
    for c in parsed.chunks:
        crc_flag = "OK" if c["crc_valid"] else "BAD"
        std_flag = "yes" if c["standard"] else "NO"
        lines.append(
            f"  {c['index']:<3d} {c['offset_hex']}  {c['type']:<4s}  {c['length']:>6d}  "
            f"{c['stored_crc']}  {c['expected_crc']}  {crc_flag:<3s}   {std_flag}"
        )
    if parsed.chunks_truncated_in_meta:
        lines.append(
            f"  ... showing first {len(parsed.chunks)} of {parsed.chunk_count} chunks"
        )

    lines.append("")
    if not pngcheck_info.get("available"):
        lines.append("pngcheck: unavailable on host (Python parser completed inspection)")
    elif pngcheck_info.get("timed_out"):
        lines.append("pngcheck: timed out (Python parser results reported)")
    elif pngcheck_info.get("errors"):
        lines.append("pngcheck diagnostics:")
        for err in pngcheck_info["errors"]:
            lines.append(f"  - {err}")
    else:
        summary_line = pngcheck_info.get("summary_line")
        if summary_line:
            lines.append(f"pngcheck: {summary_line}")
        else:
            lines.append(f"pngcheck: exit code {pngcheck_info.get('returncode')}")

    return "\n".join(lines) + "\n"


@register_analyzer
class PngChunksAnalyzer(BaseAnalyzer):
    """Inspect PNG chunks, CRC-32 checksums, text payloads, and post-IEND data."""

    name = "png_chunks"
    label = "PNG Chunks & CRC"
    supported_mimes = frozenset({"image/png"})
    needs_password = False
    deep_only = False
    timeout = 15.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            info = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded PNG file",
            )

        if not S_ISREG(info.st_mode):
            return AnalyzerResult(
                status="error",
                summary="Uploaded path is not a regular file",
            )

        try:
            parsed = parse_png_file(ctx.file_path)
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to read uploaded PNG bytes",
            )
        except ValueError as exc:
            return AnalyzerResult(
                status="error",
                summary=str(exc),
            )

        try:
            cli_result = run_tool(
                ["pngcheck", "-v", str(ctx.file_path)],
                timeout=self.timeout,
            )
            pngcheck_info = parse_pngcheck_output(
                cli_result.stdout,
                cli_result.stderr,
                cli_result.returncode,
                timed_out=cli_result.timed_out,
            )
        except OSError as exc:
            pngcheck_info = {
                "available": False,
                "error": type(exc).__name__,
                "returncode": None,
                "timed_out": False,
                "chunk_count": 0,
                "chunks": [],
                "errors": [],
                "after_iend_bytes": None,
                "summary_line": None,
            }

        findings = _build_findings(parsed, pngcheck_info)
        status = "found" if findings else "nothing"

        if findings:
            summary_body = "; ".join(findings)
            summary = f"Detected: {summary_body}"
            if len(summary) > 500:
                summary = summary[:497].rstrip() + "..."
        else:
            summary = (
                f"Valid PNG: {parsed.chunk_count} standard chunks, all CRCs valid"
            )

        output = _format_output(ctx.file_path.name, parsed, findings, pngcheck_info)
        meta: dict[str, Any] = {
            "chunk_count": parsed.chunk_count,
            "chunks_truncated_in_meta": parsed.chunks_truncated_in_meta,
            "chunks": parsed.chunks,
            "dimensions": parsed.dimensions,
            "ihdr_crc_mismatch": parsed.ihdr_crc_mismatch,
            "ihdr_count": parsed.ihdr_count,
            "duplicate_ihdr": parsed.duplicate_ihdr,
            "missing_ihdr": parsed.missing_ihdr,
            "missing_idat": parsed.missing_idat,
            "ihdr_not_first": parsed.ihdr_not_first,
            "invalid_ihdr_length": parsed.invalid_ihdr_length,
            "invalid_iend_length": parsed.invalid_iend_length,
            "bad_crc_count": parsed.bad_crc_count,
            "bad_crc_chunks": parsed.bad_crc_chunks,
            "non_standard_count": parsed.non_standard_count,
            "non_standard_chunks": parsed.non_standard_chunks,
            "text_chunk_count": parsed.text_chunk_count,
            "text_chunks": parsed.text_chunks,
            "trailing_bytes": parsed.trailing_bytes,
            "trailing_offset": parsed.trailing_offset,
            "trailing_preview": parsed.trailing_preview,
            "missing_iend": parsed.missing_iend,
            "truncated": parsed.truncated,
            "pngcheck": pngcheck_info,
        }

        return AnalyzerResult(
            status=status,
            summary=summary,
            output=output,
            meta=meta,
        )
