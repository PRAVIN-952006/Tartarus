"""LSB steganography analyzer for PNG and BMP images using zsteg."""

from __future__ import annotations

import re
from dataclasses import dataclass
from stat import S_ISREG

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_LINE_RE = re.compile(r"^\s*(?P<channel>.+?)\s+\.\.\s+(?P<rest>.+?)\s*$")
_KIND_RE = re.compile(r"^(?P<kind>[A-Za-z0-9_-]+):\s*(?P<preview>.*)$")
_FLAG_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]{1,24}\{[^}\r\n]{1,128}\}")
_PRINTABLE_RUN_RE = re.compile(r"[\x20-\x7e]+")

MIN_PRINTABLE_RUN = 21  # strictly more than 20 printable characters in a row
MAX_SUMMARY_PREVIEW = 120


@dataclass(frozen=True)
class ZstegHit:
    """Single parsed finding line from zsteg output."""

    channel: str
    bit_order: str | None
    kind: str
    preview: str
    has_flag: bool
    longest_printable: int

    @property
    def is_strong(self) -> bool:
        return self.has_flag or self.longest_printable >= MIN_PRINTABLE_RUN

    @property
    def sort_key(self) -> tuple[int, int, int, int, int]:
        return (
            1 if self.has_flag else 0,
            1 if self.longest_printable >= MIN_PRINTABLE_RUN else 0,
            self.longest_printable,
            1 if self.kind == "text" else 0,
            len(self.preview),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "channel": self.channel,
            "bit_order": self.bit_order,
            "kind": self.kind,
            "preview": self.preview,
            "has_flag": self.has_flag,
            "longest_printable": self.longest_printable,
        }


def _clean_preview(raw: str) -> str:
    """Strip surrounding quotes and collapse control whitespace in a zsteg preview."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    return text


def _extract_bit_order(channel: str) -> str | None:
    """Extract lsb/msb bit-order token from a zsteg channel spec when present."""
    for part in channel.split(","):
        token = part.strip().lower()
        if token in {"lsb", "msb"}:
            return token
    return None


def _longest_printable_run(text: str) -> int:
    """Return the length of the longest consecutive printable ASCII sequence."""
    matches = _PRINTABLE_RUN_RE.findall(text)
    return max((len(m) for m in matches), default=0)


def parse_zsteg_output(stdout: str) -> list[ZstegHit]:
    """Parse zsteg stdout lines into structured hits sorted strongest-first."""
    hits: list[ZstegHit] = []
    for raw_line in stdout.splitlines():
        line = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not line:
            continue
        match = _LINE_RE.match(line)
        if not match:
            continue

        channel = match.group("channel").strip()
        rest = match.group("rest").strip()

        kind_match = _KIND_RE.match(rest)
        if kind_match:
            kind = kind_match.group("kind").lower()
            preview = _clean_preview(kind_match.group("preview"))
        else:
            kind = "raw"
            preview = _clean_preview(rest)

        if not preview:
            continue

        has_flag = _FLAG_RE.search(preview) is not None
        longest_printable = _longest_printable_run(preview)
        hits.append(
            ZstegHit(
                channel=channel,
                bit_order=_extract_bit_order(channel),
                kind=kind,
                preview=preview,
                has_flag=has_flag,
                longest_printable=longest_printable,
            )
        )

    hits.sort(key=lambda h: h.sort_key, reverse=True)
    return hits


@register_analyzer
class ZstegAnalyzer(BaseAnalyzer):
    """Detect hidden LSB payloads in PNG and BMP images via zsteg."""

    name = "zsteg"
    label = "zsteg (PNG/BMP LSB)"
    supported_mimes = frozenset({"image/png", "image/bmp", "image/x-ms-bmp"})
    needs_password = False
    deep_only = False
    timeout = 30.0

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

        argv = ["zsteg", "-a", str(ctx.file_path)] if ctx.deep else ["zsteg", str(ctx.file_path)]

        try:
            proc = run_tool(argv, cwd=ctx.result_dir, timeout=self.timeout)
        except FileNotFoundError:
            return AnalyzerResult(
                status="error",
                summary="zsteg binary is not installed or not on PATH",
            )

        if proc.timed_out:
            return AnalyzerResult(
                status="timeout",
                summary=f"zsteg timed out after {self.timeout:.0f}s",
                output=proc.stdout,
            )

        if proc.returncode != 0:
            return AnalyzerResult(
                status="error",
                summary=f"zsteg exited with code {proc.returncode}",
                output=proc.stderr or proc.stdout,
            )

        hits = parse_zsteg_output(proc.stdout)
        strong_hits = [hit for hit in hits if hit.is_strong]
        formatted_lines = [f"{hit.channel} .. {hit.kind}: {hit.preview}" for hit in hits]
        output = "\n".join(formatted_lines) + ("\n" if formatted_lines else "")

        if strong_hits:
            top = strong_hits[0]
            snippet = top.preview[:MAX_SUMMARY_PREVIEW]
            return AnalyzerResult(
                status="found",
                summary=f"zsteg found {len(strong_hits)} strong hit(s); top [{top.channel}]: {snippet}",
                output=output,
                meta={
                    "deep": ctx.deep,
                    "total_hits": len(hits),
                    "strong_hits": len(strong_hits),
                    "truncated": proc.truncated,
                    "hits": [hit.to_dict() for hit in hits],
                },
            )

        return AnalyzerResult(
            status="nothing",
            summary="No strong LSB text or flag found by zsteg",
            output=output,
            meta={
                "deep": ctx.deep,
                "total_hits": len(hits),
                "strong_hits": 0,
                "truncated": proc.truncated,
                "hits": [hit.to_dict() for hit in hits],
            },
        )
