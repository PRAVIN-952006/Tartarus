"""Scan signatures and safely recover carved files without executing their contents.

Binwalk is used in scan-only mode. Foremost is first run in audit-only mode to
bound the number of raw slices it may write, then with a per-file OS limit.
Archives (ZIP, TAR, gzip, bzip2, xz) are never extracted by external tools or
by extractall(); all members and streams share unified byte, entry, depth and
time budgets.
"""

from __future__ import annotations

import bz2
import hashlib
import io
import lzma
import os
import re
import stat
import struct
import tarfile
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool

_MAX_INPUT = 20 * 1024 * 1024
_MAX_TOTAL = 32 * 1024 * 1024
_MAX_FILE = 16 * 1024 * 1024
_MAX_FILES = 100
_MAX_DEPTH = 3
_MAX_CANDIDATES = 100
_AUDIT_LIMIT = 256 * 1024
_MAX_CENTRAL_DIRECTORY = 256 * 1024
_LZMA_MEMLIMIT = 32 * 1024 * 1024
_CHUNK = 64 * 1024
_SIGNATURE = re.compile(r"^\s*(\d+)\s+0x([0-9a-fA-F]+)\s+(.+?)\s*$")
_AUDIT_ROW = re.compile(
    r"^\s*\d+:\s+(\S+)\s+\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB)\s+(\d+)\b",
    re.IGNORECASE,
)
_AUDIT_PREFIX = re.compile(r"^\s*\d+:")
_AUDIT_TOTAL = re.compile(r"^\s*(\d+) FILES? EXTRACTED\s*$", re.IGNORECASE)
_SUFFIX = re.compile(r"\.[a-zA-Z0-9]{1,10}$")
_TAR_WORD = re.compile(r"\btar\b", re.IGNORECASE)
_XZ_WORD = re.compile(r"\bxz\b", re.IGNORECASE)
_ZIP_END = b"PK\x05\x06"
_ZIP_START = b"PK\x03\x04"
_ZIP_CENTRAL = b"PK\x01\x02"
_GZIP_MAGIC = b"\x1f\x8b\x08"
_BZ2_MAGIC = b"BZh"
_BZ2_LEVELS = frozenset(b"123456789")
_XZ_MAGIC = b"\xfd7zXZ\x00"
_COMPRESSED_SUFFIXES = {
    "gzip": (".gz", ".gzip"),
    "bz2": (".bz2", ".bzip2"),
    "xz": (".xz",),
}


class UnsafeCarving(ValueError):
    """An input or tool output violated an extraction safety limit."""


@dataclass
class Budget:
    """Cumulative work budget includes duplicate data, directory entries and time."""

    byte_limit: int = _MAX_TOTAL
    file_limit: int = _MAX_FILES
    consumed: int = 0
    entries: int = 0
    deadline: float | None = None
    fragment_candidates: int = 0

    def count_fragment_candidate(self) -> None:
        """Share the scan limit across fragment runs, including empty archives."""
        self.check_deadline()
        self.fragment_candidates += 1
        if self.fragment_candidates > _MAX_CANDIDATES:
            raise UnsafeCarving("Archive candidate limit exceeded")

    def check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise TimeoutError("Carving time budget exceeded")

    def entry(self) -> None:
        self.check_deadline()
        self.entries += 1
        if self.entries > self.file_limit:
            raise UnsafeCarving("File count limit exceeded")

    def reserve(self, amount: int, written: int) -> None:
        self.check_deadline()
        if written + amount > _MAX_FILE or self.consumed + amount > self.byte_limit:
            raise UnsafeCarving("Extraction byte limit exceeded")
        self.consumed += amount


@dataclass
class Artifacts:
    stage: Path
    budget: Budget = field(default_factory=Budget)
    items: list[dict] = field(default_factory=list)
    by_hash: dict[str, dict] = field(default_factory=dict)
    used_names: set[str] = field(default_factory=set)
    # Successful archive expansions, keyed by digest, with their subtree height.
    expanded: dict[str, int] = field(default_factory=dict)

    def add(self, stream, name: str, tool: str, *, count: bool = True) -> Path:
        """Write a bounded stream under an internally generated filename."""
        if count:
            self.budget.entry()
        else:
            self.budget.check_deadline()
        suffix = _SUFFIX.search(name)
        path = self.stage / f"{len(self.items):03d}{suffix.group().lower() if suffix else '.bin'}"
        digest = hashlib.sha256()
        written = 0
        try:
            with path.open("xb") as output:
                while chunk := stream.read(_CHUNK):
                    self.budget.reserve(len(chunk), written)
                    output.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        sha = digest.hexdigest()
        if sha in self.by_hash:
            path.unlink()
            old = self.by_hash[sha]
            if tool not in old["tools"]:
                old["tools"].append(tool)
            return self.stage / Path(old["path"]).name
        unique_name = _disambiguate_name(name, self.used_names)
        item = {
            "path": f"carving/{path.name}",
            "name": unique_name,
            "tool": tool,
            "tools": [tool],
            "size": written,
            "sha256": sha,
        }
        self.items.append(item)
        self.by_hash[sha] = item
        return path


def parse_signatures(output: str, input_size: int) -> list[dict]:
    """Recognize actual Binwalk table rows, not banners or diagnostics."""
    rows = []
    for line in output.splitlines():
        match = _SIGNATURE.fullmatch(line)
        if match:
            offset, hexadecimal, description = match.groups()
            number = int(offset)
            if number == int(hexadecimal, 16) and 0 <= number < input_size:
                rows.append({"offset": number, "description": description[:500]})
    return rows


def parse_audit(path: Path, *, preflight: bool = False) -> list[tuple[str, int]]:
    """Read the bounded Foremost audit and fail closed on ambiguous entries."""
    if not path.is_file() or path.is_symlink() or path.stat().st_size > _AUDIT_LIMIT:
        raise UnsafeCarving("Missing or oversized Foremost audit")
    rows = []
    names = set()
    total = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        count_match = _AUDIT_TOTAL.match(line)
        if count_match:
            total = int(count_match.group(1))
        if not _AUDIT_PREFIX.match(line):
            continue
        match = _AUDIT_ROW.match(line)
        if not match:
            raise UnsafeCarving("Unrecognized Foremost audit row")
        name, offset = match.groups()
        if not safe_member(name) or "/" in name or "\\" in name:
            raise UnsafeCarving("Unsafe Foremost audit name")
        if not preflight and name in names:
            raise UnsafeCarving("Duplicate Foremost audit name")
        names.add(name)
        rows.append((name, int(offset)))
        if len(rows) > _MAX_FILES:
            raise UnsafeCarving("Foremost audit file count limit exceeded")
    if total is None or total != len(rows):
        raise UnsafeCarving("Incomplete or inconsistent Foremost audit")
    return rows


def safe_member(name: str) -> bool:
    """Deny absolute, drive-relative, traversal and ambiguous archive paths."""
    if not name or "\x00" in name or "\\" in name or len(name) > 1024:
        return False
    path = PurePosixPath(name)
    return (
        not path.is_absolute()
        and not PureWindowsPath(name).drive
        and bool(path.parts)
        and all(
            part not in ("", ".", "..") and ":" not in part
            for part in name.rstrip("/").split("/")
        )
    )


def is_valid_tar_header(data: bytes, offset: int) -> bool:
    """Validate a 512-byte POSIX/GNU TAR header magic and checksum at offset."""
    if offset < 0 or offset + 512 > len(data):
        return False
    header = data[offset:offset + 512]
    if header[257:262] != b"ustar":
        return False
    raw_chk = header[148:156].split(b"\x00", 1)[0].strip()
    if not raw_chk:
        return False
    try:
        stored = int(raw_chk, 8)
    except ValueError:
        return False
    unsigned_sum = sum(header[:148]) + 8 * 32 + sum(header[156:])
    if stored == unsigned_sum:
        return True
    signed_sum = (
        sum(b if b < 128 else b - 256 for b in header[:148])
        + 8 * 32
        + sum(b if b < 128 else b - 256 for b in header[156:])
    )
    return stored == signed_sum


def validate_stream_magic(data: bytes, offset: int, kind: str) -> bool:
    """Verify exact header magic at offset for TAR, gzip, bzip2 or xz."""
    if offset < 0 or offset >= len(data):
        return False
    if kind == "gzip":
        return (
            offset + 10 <= len(data)
            and data.startswith(_GZIP_MAGIC, offset)
            and not data[offset + 3] & 0xE0  # reserved flag bits
        )
    if kind == "bz2":
        return (
            offset + 10 <= len(data)
            and data[offset:offset + 3] == _BZ2_MAGIC
            and data[offset + 3] in _BZ2_LEVELS
            # First block or end-of-stream marker for an empty stream.
            and data[offset + 4:offset + 10] in (b"1AY&SY", b"\x17\x72\x45\x38\x50\x90")
        )
    if kind == "xz":
        return (
            offset + 12 <= len(data)
            and data.startswith(_XZ_MAGIC, offset)
            and data[offset + 6] == 0
            and data[offset + 7] < 16
        )
    if kind == "tar":
        return is_valid_tar_header(data, offset)
    return False


def binwalk_archive_offsets(
    signatures: list[dict],
    data: bytes,
    excluded_spans: list[tuple[int, int]],
) -> list[tuple[int, str]]:
    """Return validated non-ZIP archive offsets reported by Binwalk."""
    found: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for row in signatures:
        offset = row["offset"]
        desc = row["description"].lower()
        if any(start <= offset < end for start, end in excluded_spans):
            continue
        if "gzip" in desc:
            kind = "gzip"
        elif "bzip2" in desc:
            kind = "bz2"
        elif _XZ_WORD.search(desc):
            kind = "xz"
        elif _TAR_WORD.search(desc):
            kind = "tar"
        else:
            continue
        if not validate_stream_magic(data, offset, kind):
            continue
        key = (offset, kind)
        if key in seen:
            continue
        seen.add(key)
        found.append(key)
        if len(found) > _MAX_CANDIDATES:
            raise UnsafeCarving("Too many archive signature candidates")
    return sorted(found, key=lambda item: item[0])


def detect_archive_kind_stream(raw_stream) -> str | None:
    """Detect whether a seekable stream is a supported nested archive or stream."""
    raw_stream.seek(0)
    head = raw_stream.read(512)
    try:
        if head.startswith(_ZIP_START):
            raw_stream.seek(0)
            if zipfile.is_zipfile(raw_stream):
                return "zip"
        if validate_stream_magic(head, 0, "xz"):
            return "xz"
        if validate_stream_magic(head, 0, "gzip"):
            return "gzip"
        if validate_stream_magic(head, 0, "bz2"):
            return "bz2"
        if is_valid_tar_header(head, 0):
            return "tar"
        raw_stream.seek(0)
        if zipfile.is_zipfile(raw_stream):
            return "zip"
        return None
    finally:
        raw_stream.seek(0)


def detect_archive_kind(path: Path) -> str | None:
    """Detect whether an extracted file is a supported nested archive or stream."""
    with path.open("rb") as stream:
        return detect_archive_kind_stream(stream)


def _disambiguate_name(name: str, used: set[str], max_len: int = 200) -> str:
    """Produce a collision-free logical member name within max_len characters."""
    normalized = name.rstrip("/") or "file"
    base_candidate = normalized[:max_len]
    if base_candidate not in used:
        used.add(base_candidate)
        return base_candidate
    posix = PurePosixPath(normalized)
    stem = posix.stem or "file"
    suffix = posix.suffix
    parent = str(posix.parent)
    prefix = f"{parent}/" if parent != "." else ""
    index = 2
    while True:
        tag = f"__{index}"
        tail = f"{tag}{suffix}" if len(tag) + len(suffix) <= max_len else tag
        avail = max_len - len(tail)
        if avail <= 0:
            full = tail[-max_len:]
        elif len(prefix) < avail:
            full = f"{prefix}{stem[: avail - len(prefix)]}{tail}"
        else:
            full = f"{(prefix + stem)[:avail]}{tail}"
        if full not in used:
            used.add(full)
            return full
        index += 1


def _decompressed_name(name: str, kind: str, offset: int | None = None) -> str:
    """Derive a clean output filename after stripping a single compression suffix."""
    lower = name.lower()
    if kind == "gzip" and lower.endswith(".tgz"):
        return name[:-4] + ".tar"
    if kind == "bz2" and lower.endswith(".tbz2"):
        return name[:-5] + ".tar"
    if kind == "xz" and lower.endswith(".txz"):
        return name[:-4] + ".tar"
    for suffix in _COMPRESSED_SUFFIXES.get(kind, ()):
        if lower.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    if offset is not None:
        return f"{kind}-{offset}.bin"
    return f"{name}.out"


class _BoundedDecompressStream:
    """Chunk-bounded streaming decompressor for gzip, bzip2 and xz."""

    def __init__(self, raw_stream, kind: str, budget: Budget) -> None:
        self._raw = raw_stream
        self._kind = kind
        self._budget = budget
        self._eof = False
        self._buffer = bytearray()
        if kind == "gzip":
            self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif kind == "bz2":
            self._decoder = bz2.BZ2Decompressor()
        elif kind == "xz":
            self._decoder = lzma.LZMADecompressor(
                format=lzma.FORMAT_XZ, memlimit=_LZMA_MEMLIMIT
            )
        else:
            raise UnsafeCarving(f"Unsupported compressed stream kind: {kind}")

    @property
    def unused_bytes(self) -> int:
        return len(getattr(self._decoder, "unused_data", b""))

    def read(self, size: int = _CHUNK) -> bytes:
        target = _CHUNK if size <= 0 else min(size, _CHUNK)
        while not self._buffer and not self._eof:
            self._budget.check_deadline()
            if self._kind == "gzip":
                if self._decoder.eof:
                    self._eof = True
                    break
                tail = self._decoder.unconsumed_tail
                if tail:
                    out = self._decoder.decompress(tail, target)
                else:
                    in_chunk = self._raw.read(_CHUNK)
                    if not in_chunk:
                        raise UnsafeCarving("Truncated gzip stream")
                    out = self._decoder.decompress(in_chunk, target)
                if out:
                    self._buffer.extend(out)
                if self._decoder.eof:
                    self._eof = True
            else:
                if self._decoder.eof:
                    self._eof = True
                    break
                if not self._decoder.needs_input:
                    out = self._decoder.decompress(b"", target)
                else:
                    in_chunk = self._raw.read(_CHUNK)
                    if not in_chunk:
                        raise UnsafeCarving(f"Truncated {self._kind} stream")
                    out = self._decoder.decompress(in_chunk, target)
                if out:
                    self._buffer.extend(out)
                if self._decoder.eof:
                    self._eof = True
        chunk = bytes(self._buffer[:target])
        del self._buffer[:target]
        return chunk


def first_zip_header(data: bytes, central: int, end: int, base: int, entries: int) -> int | None:
    """Validate central records and their corresponding physical local headers."""
    pos = central
    first = central
    seen_offsets = set()
    for _ in range(entries):
        if pos + 46 > end or data[pos:pos + 4] != _ZIP_CENTRAL:
            return None
        name, extra, comment, disk = struct.unpack_from("<4H", data, pos + 28)
        compressed = struct.unpack_from("<I", data, pos + 20)[0]
        relative = struct.unpack_from("<I", data, pos + 42)[0]
        next_pos = pos + 46 + name + extra + comment
        local = base + relative
        if (
            disk or next_pos > end or local in seen_offsets
            or local < base or local + 30 > central
            or data[local:local + 4] != _ZIP_START
        ):
            return None
        local_name, local_extra = struct.unpack_from("<2H", data, local + 26)
        payload = local + 30 + local_name + local_extra
        if (
            payload + compressed > central or local_name != name
            or data[local + 30:local + 30 + local_name] != data[pos + 46:pos + 46 + name]
        ):
            return None
        seen_offsets.add(local)
        first = min(first, local)
        pos = next_pos
    return first if pos == end else None


def zip_ranges(data: bytes):
    """Locate complete non-nested ordinary ZIP archives with validated offsets.

    EOCD and central-directory records locate physical local headers for both
    concatenated ZIPs and archives appended with prefix-relative offsets.
    Contained ranges are expanded through their outer archive, not separately.
    """
    cursor = 0
    ranges = set()
    attempts = 0
    while (end := data.find(_ZIP_END, cursor)) != -1:
        cursor = end + len(_ZIP_END)
        attempts += 1
        if attempts > _MAX_CANDIDATES:
            raise UnsafeCarving("Too many possible ZIP end records")
        if end + 22 > len(data):
            continue
        disk, central_disk, disk_entries, entries, size, offset, comment = struct.unpack_from(
            "<4H2IH", data, end + 4
        )
        finish = end + 22 + comment
        central = end - size
        base = central - offset
        if (
            disk or central_disk or disk_entries != entries or finish > len(data)
            or base < 0 or entries == 0 or central + 46 > end
            or data[central:central + 4] != _ZIP_CENTRAL
        ):
            continue
        # Bound work before iterating over attacker-controlled central records.
        if entries > _MAX_FILES or size > _MAX_CENTRAL_DIRECTORY:
            raise UnsafeCarving("ZIP central directory exceeds metadata limits")
        start = first_zip_header(data, central, end, base, entries)
        if start is not None:
            ranges.add((start, finish))

    # A stored inner ZIP appears in the raw image as well as within its parent.
    # Keep just outer ranges; consecutive independent archives remain separate.
    outer_end = -1
    for start, finish in sorted(ranges, key=lambda item: (item[0], -item[1])):
        if finish <= outer_end:
            continue
        if start < outer_end:
            raise UnsafeCarving("Overlapping ZIP archive ranges")
        yield start, finish
        outer_end = finish


def _stream_sha256(raw_stream, budget: Budget) -> str:
    """Hash a seekable stream in bounded chunks while checking the deadline."""
    raw_stream.seek(0)
    hasher = hashlib.sha256()
    while chunk := raw_stream.read(_CHUNK):
        budget.check_deadline()
        hasher.update(chunk)
    raw_stream.seek(0)
    return hasher.hexdigest()


def check_zip_directory_stream(raw_stream, total_size: int, budget: Budget) -> None:
    """Reject excessive central directories before ZipFile allocates member objects."""
    raw_stream.seek(max(0, total_size - 65_557))
    tail = raw_stream.read(65_557)
    end = tail.rfind(_ZIP_END)
    if end < 0 or end + 22 > len(tail):
        raise UnsafeCarving("Missing ZIP end record")
    disk, central_disk, disk_entries, entries, size, offset, _ = struct.unpack_from(
        "<4H2IH", tail, end + 4
    )
    if disk or central_disk or disk_entries != entries or offset == 0xFFFFFFFF:
        raise UnsafeCarving("Multi-volume or ZIP64 archives are unsupported")
    if entries + budget.entries > budget.file_limit or size > _MAX_CENTRAL_DIRECTORY:
        raise UnsafeCarving("ZIP central directory exceeds metadata limits")


def check_zip_directory(source: Path, budget: Budget) -> None:
    """Reject excessive central directories before ZipFile allocates member objects."""
    with source.open("rb") as stream:
        check_zip_directory_stream(stream, source.stat().st_size, budget)


def validate_members(archive: zipfile.ZipFile, budget: Budget) -> list[zipfile.ZipInfo]:
    """Validate every member before writing anything, including symlinks."""
    budget.check_deadline()
    infos = archive.infolist()
    if len(infos) + budget.entries > budget.file_limit:
        raise UnsafeCarving("Archive file count limit exceeded")
    seen = set()
    stated_bytes = 0
    for info in infos:
        budget.check_deadline()
        name = info.orig_filename
        normalized = name.rstrip("/")
        mode = stat.S_IFMT(info.external_attr >> 16)
        if not safe_member(name) or normalized in seen:
            raise UnsafeCarving("Unsafe or duplicate ZIP member path")
        if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise UnsafeCarving("ZIP links and special files are not allowed")
        if (mode == stat.S_IFDIR and not info.is_dir()) or (
            mode == stat.S_IFREG and info.is_dir()
        ):
            raise UnsafeCarving("ZIP member type mismatch")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise UnsafeCarving("Unsupported ZIP compression method")
        if info.flag_bits & 1:
            raise UnsafeCarving("Encrypted ZIP members are unsupported")
        if info.file_size > _MAX_FILE:
            raise UnsafeCarving("ZIP member exceeds byte limit")
        stated_bytes += info.file_size
        if stated_bytes + budget.consumed > budget.byte_limit:
            raise UnsafeCarving("ZIP expanded size exceeds byte limit")
        seen.add(normalized)
    return infos


def extract_zip_stream(raw_stream, total_size: int, artifacts: Artifacts, depth: int = 1) -> int:
    """Expand each seekable ZIP stream digest once; return its subtree height."""
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("ZIP nesting depth limit exceeded")
    artifacts.budget.check_deadline()
    digest = _stream_sha256(raw_stream, artifacts.budget)
    cached_height = artifacts.expanded.get(digest)
    if cached_height is not None:
        # A previously expanded archive may now occur deeper in another archive.
        if depth + cached_height - 1 > _MAX_DEPTH:
            raise UnsafeCarving("ZIP nesting depth limit exceeded")
        return cached_height

    check_zip_directory_stream(raw_stream, total_size, artifacts.budget)
    raw_stream.seek(0)
    height = 1
    with zipfile.ZipFile(raw_stream) as archive:
        members = validate_members(archive, artifacts.budget)
        for info in members:
            artifacts.budget.entry()
            if info.is_dir():
                continue
            with archive.open(info) as stream:
                path = artifacts.add(stream, info.filename, "zipfile", count=False)
            nested_kind = detect_archive_kind(path)
            if nested_kind is not None:
                height = max(
                    height,
                    1 + extract_archive(
                        path, artifacts, depth + 1, kind=nested_kind, original_name=info.filename
                    ),
                )
    # Cache only after validation and all recursive extraction have succeeded.
    artifacts.expanded[digest] = height
    return height


def extract_zip(source: Path, artifacts: Artifacts, depth: int = 1) -> int:
    """Expand each ZIP digest once; return its maximum archive subtree height."""
    with source.open("rb") as stream:
        return extract_zip_stream(stream, source.stat().st_size, artifacts, depth)


def extract_tar_stream(
    raw_stream,
    artifacts: Artifacts,
    *,
    tool: str = "tarfile",
    depth: int = 1,
) -> tuple[int, int]:
    """Lazily iterate a TAR stream, enforcing entry, byte, depth and time budgets.

    Returns (subtree_height, input_bytes_consumed).
    """
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("Archive nesting depth limit exceeded")
    artifacts.budget.check_deadline()
    height = 1
    with tarfile.open(fileobj=raw_stream, mode="r:") as archive:
        while (member := archive.next()) is not None:
            artifacts.budget.entry()
            archive.members.clear()
            if (
                member.issym()
                or member.islnk()
                or member.isdev()
                or member.ischr()
                or member.isblk()
                or member.isfifo()
            ):
                raise UnsafeCarving("TAR links and special files are not allowed")
            if not (member.isfile() or member.isdir()):
                raise UnsafeCarving("Unsupported TAR member type")
            if member.isfile() and member.name.endswith("/"):
                raise UnsafeCarving("TAR member type mismatch")
            if not safe_member(member.name):
                raise UnsafeCarving("Unsafe TAR member path")
            if member.isdir():
                continue
            if member.size < 0 or member.size > _MAX_FILE:
                raise UnsafeCarving("TAR member exceeds byte limit")
            if member.size + artifacts.budget.consumed > artifacts.budget.byte_limit:
                raise UnsafeCarving("TAR expanded size exceeds byte limit")
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            with extracted:
                path = artifacts.add(extracted, member.name, tool, count=False)
            if path.stat().st_size != member.size:
                raise UnsafeCarving("Truncated TAR member payload")
            nested_kind = detect_archive_kind(path)
            if nested_kind is not None:
                height = max(
                    height,
                    1 + extract_archive(
                        path, artifacts, depth + 1, kind=nested_kind, original_name=member.name
                    ),
                )
        consumed = max(int(archive.offset), int(raw_stream.tell()))
    return height, consumed


def extract_tar(source: Path, artifacts: Artifacts, depth: int = 1) -> int:
    """Expand each TAR digest once; return its maximum archive subtree height."""
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("Archive nesting depth limit exceeded")
    artifacts.budget.check_deadline()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    cached_height = artifacts.expanded.get(digest)
    if cached_height is not None:
        if depth + cached_height - 1 > _MAX_DEPTH:
            raise UnsafeCarving("Archive nesting depth limit exceeded")
        return cached_height
    with source.open("rb") as stream:
        height, _ = extract_tar_stream(stream, artifacts, tool="tarfile", depth=depth)
    artifacts.expanded[digest] = height
    return height


class _ConcatStream(io.IOBase):
    """Seekable read-only virtual stream over staged member files (zero disk writes)."""

    def __init__(self, paths: list[Path], budget: Budget) -> None:
        self._budget = budget
        self._paths: list[Path] = []
        self._sizes: list[int] = []
        self._starts: list[int] = []
        offset = 0
        for member_path in paths:
            size = member_path.stat().st_size
            if size <= 0:
                continue
            self._paths.append(member_path)
            self._sizes.append(size)
            self._starts.append(offset)
            offset += size
        self._total_size = offset
        self._pos = 0
        self._current_index = -1
        self._current_file = None

    @property
    def total_size(self) -> int:
        return self._total_size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._total_size + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise OSError("Negative seek position")
        self._pos = target
        return self._pos

    def _open_member(self, index: int):
        if self._current_index != index:
            if self._current_file is not None:
                self._current_file.close()
                self._current_file = None
            self._current_file = self._paths[index].open("rb")
            self._current_index = index
        return self._current_file

    def _member_index_for_pos(self, pos: int) -> int:
        lo, hi = 0, len(self._starts)
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if self._starts[mid] <= pos:
                lo = mid
            else:
                hi = mid
        return lo

    def read(self, size: int = -1) -> bytes:
        self._budget.check_deadline()
        if self._pos >= self._total_size or size == 0:
            return b""
        remaining = (
            self._total_size - self._pos
            if size is None or size < 0
            else min(size, self._total_size - self._pos)
        )
        chunks: list[bytes] = []
        while remaining > 0 and self._pos < self._total_size:
            self._budget.check_deadline()
            idx = self._member_index_for_pos(self._pos)
            member_offset = self._pos - self._starts[idx]
            member_avail = self._sizes[idx] - member_offset
            to_read = min(remaining, member_avail, _CHUNK)
            fh = self._open_member(idx)
            fh.seek(member_offset)
            data = fh.read(to_read)
            if not data:
                break
            chunks.append(data)
            self._pos += len(data)
            remaining -= len(data)
        return b"".join(chunks)

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def close(self) -> None:
        if self._current_file is not None:
            self._current_file.close()
            self._current_file = None
        self._current_index = -1
        super().close()


class _SubStream(io.IOBase):
    """Seekable read-only bounded slice view over a seekable stream (zero disk writes)."""

    def __init__(self, raw_stream, start: int, length: int, budget: Budget) -> None:
        self._raw = raw_stream
        self._start = start
        self._length = max(0, length)
        self._budget = budget
        self._pos = 0

    @property
    def total_size(self) -> int:
        return self._length

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._length + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise OSError("Negative seek position")
        self._pos = target
        return self._pos

    def read(self, size: int = -1) -> bytes:
        self._budget.check_deadline()
        if self._pos >= self._length or size == 0:
            return b""
        remaining = (
            self._length - self._pos
            if size is None or size < 0
            else min(size, self._length - self._pos)
        )
        self._raw.seek(self._start + self._pos)
        data = self._raw.read(remaining)
        self._pos += len(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def close(self) -> None:
        super().close()


def _find_zip_end_at(raw_stream, total_size: int, start: int, budget: Budget) -> int | None:
    """Return the exact end offset of a complete ZIP archive beginning at start."""
    if start < 0 or total_size - start < 22:
        return None
    scan_pos = start
    carry = b""
    attempts = 0
    while scan_pos < total_size:
        budget.check_deadline()
        raw_stream.seek(scan_pos)
        chunk = raw_stream.read(min(_CHUNK, total_size - scan_pos))
        if not chunk:
            break
        window = carry + chunk
        base_offset = scan_pos - len(carry)
        scan_pos += len(chunk)
        cursor = 0
        while (idx := window.find(_ZIP_END, cursor)) != -1:
            cursor = idx + len(_ZIP_END)
            attempts += 1
            if attempts > _MAX_CANDIDATES:
                raise UnsafeCarving("Too many possible ZIP end records")
            eocd_pos = base_offset + idx
            if eocd_pos + 22 > total_size:
                continue
            raw_stream.seek(eocd_pos)
            eocd = raw_stream.read(22)
            if len(eocd) != 22:
                continue
            (
                disk,
                central_disk,
                disk_entries,
                entries,
                cd_size,
                cd_offset,
                comment_len,
            ) = struct.unpack_from("<4H2IH", eocd, 4)
            finish = eocd_pos + 22 + comment_len
            central = eocd_pos - cd_size
            base = central - cd_offset
            if (
                disk
                or central_disk
                or disk_entries != entries
                or cd_offset == 0xFFFFFFFF
                or finish > total_size
                or not 0 <= base <= start
                or entries == 0
                or central < start
                or central + 46 > eocd_pos
            ):
                continue
            raw_stream.seek(central)
            if raw_stream.read(4) != _ZIP_CENTRAL:
                continue
            if entries > _MAX_FILES or cd_size > _MAX_CENTRAL_DIRECTORY:
                raise UnsafeCarving("ZIP central directory exceeds metadata limits")
            raw_stream.seek(central)
            cd_data = raw_stream.read(cd_size)
            if len(cd_data) != cd_size:
                continue
            cd_pos = 0
            seen_offsets: set[int] = set()
            valid = True
            for _ in range(entries):
                budget.check_deadline()
                if cd_pos + 46 > cd_size or cd_data[cd_pos : cd_pos + 4] != _ZIP_CENTRAL:
                    valid = False
                    break
                name_len, extra_len, cmt_len, entry_disk = struct.unpack_from(
                    "<4H", cd_data, cd_pos + 28
                )
                compressed = struct.unpack_from("<I", cd_data, cd_pos + 20)[0]
                relative = struct.unpack_from("<I", cd_data, cd_pos + 42)[0]
                next_cd_pos = cd_pos + 46 + name_len + extra_len + cmt_len
                local = base + relative
                if (
                    entry_disk
                    or next_cd_pos > cd_size
                    or local in seen_offsets
                    or local < start
                    or local + 30 > central
                ):
                    valid = False
                    break
                raw_stream.seek(local)
                local_hdr = raw_stream.read(30 + name_len)
                if len(local_hdr) != 30 + name_len or local_hdr[:4] != _ZIP_START:
                    valid = False
                    break
                local_name_len, local_extra_len = struct.unpack_from("<2H", local_hdr, 26)
                payload = local + 30 + local_name_len + local_extra_len
                if (
                    payload + compressed > central
                    or local_name_len != name_len
                    or local_hdr[30 : 30 + local_name_len]
                    != cd_data[cd_pos + 46 : cd_pos + 46 + name_len]
                ):
                    valid = False
                    break
                seen_offsets.add(local)
                cd_pos = next_cd_pos
            # Append-mode ZIPs can include the prefix in their offsets.
            if valid and cd_pos == cd_size and start in seen_offsets:
                return finish
        carry = window[-3:] if len(window) >= 3 else window
    return None


def _find_tar_end_at(raw_stream, total_size: int, start: int, budget: Budget) -> int | None:
    """Return the exact end offset of a complete TAR archive beginning at start."""
    if start < 0 or total_size - start < 1024:
        return None
    sub = _SubStream(raw_stream, start, total_size - start, budget)
    member_count = 0
    try:
        with tarfile.open(fileobj=sub, mode="r:") as archive:
            while (member := archive.next()) is not None:
                budget.check_deadline()
                member_count += 1
                if member_count > _MAX_FILES:
                    raise UnsafeCarving("Archive file count limit exceeded")
                archive.members.clear()
                if member.size < 0:
                    return None
                padded_end = member.offset_data + ((member.size + 511) // 512) * 512
                if start + padded_end > total_size:
                    return None
            eof_offset = start + int(archive.offset)
    except (tarfile.TarError, OSError, EOFError):
        return None
    if member_count == 0 or eof_offset + 512 > total_size:
        return None
    raw_stream.seek(eof_offset)
    if raw_stream.read(512) != b"\x00" * 512:
        return None
    end = eof_offset + 512
    while end + 512 <= total_size:
        budget.check_deadline()
        raw_stream.seek(end)
        if raw_stream.read(512) != b"\x00" * 512:
            break
        end += 512
    return end


def _empty_zip_size(head: bytes, remaining: int) -> int | None:
    """An empty ZIP consists of a single end record and its bounded comment."""
    if len(head) < 22 or not head.startswith(_ZIP_END):
        return None
    if head[4:20] != bytes(16):
        return None
    size = 22 + struct.unpack_from("<H", head, 20)[0]
    return size if size <= remaining else None


def extract_archive_stream(
    raw_stream,
    total_size: int,
    artifacts: Artifacts,
    depth: int = 1,
    *,
    kind: str | None = None,
    original_name: str = "",
) -> int:
    """Dispatch a seekable archive or compressed stream through unified budgets."""
    archive_kind = kind or detect_archive_kind_stream(raw_stream)
    if archive_kind == "zip":
        return extract_zip_stream(raw_stream, total_size, artifacts, depth)
    if archive_kind == "tar":
        if depth > _MAX_DEPTH:
            raise UnsafeCarving("Archive nesting depth limit exceeded")
        artifacts.budget.check_deadline()
        digest = _stream_sha256(raw_stream, artifacts.budget)
        cached_height = artifacts.expanded.get(digest)
        if cached_height is not None:
            if depth + cached_height - 1 > _MAX_DEPTH:
                raise UnsafeCarving("Archive nesting depth limit exceeded")
            return cached_height
        raw_stream.seek(0)
        height, _ = extract_tar_stream(raw_stream, artifacts, tool="tarfile", depth=depth)
        artifacts.expanded[digest] = height
        return height
    if archive_kind in ("gzip", "bz2", "xz"):
        if depth > _MAX_DEPTH:
            raise UnsafeCarving("Archive nesting depth limit exceeded")
        artifacts.budget.check_deadline()
        digest = _stream_sha256(raw_stream, artifacts.budget)
        cached_height = artifacts.expanded.get(digest)
        if cached_height is not None:
            if depth + cached_height - 1 > _MAX_DEPTH:
                raise UnsafeCarving("Archive nesting depth limit exceeded")
            return cached_height
        raw_stream.seek(0)
        out_name = _decompressed_name(original_name or "archive", archive_kind)
        height, _ = extract_compressed_stream(
            raw_stream, archive_kind, artifacts, output_name=out_name, tool=archive_kind, depth=depth
        )
        artifacts.expanded[digest] = height
        return height
    return 0


def extract_compressed_stream(
    raw_stream,
    kind: str,
    artifacts: Artifacts,
    *,
    output_name: str,
    tool: str,
    depth: int = 1,
) -> tuple[int, int]:
    """Decompress one or more concatenated gzip/bzip2/xz members with strict bounds.

    Returns (subtree_height, input_bytes_consumed).
    """
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("Archive nesting depth limit exceeded")
    start_pos = int(raw_stream.tell())
    pos = start_pos
    member_paths: list[Path] = []
    while True:
        raw_stream.seek(pos)
        artifacts.budget.check_deadline()
        bounded = _BoundedDecompressStream(raw_stream, kind, artifacts.budget)
        path = artifacts.add(bounded, output_name, tool)
        member_paths.append(path)
        member_end = int(raw_stream.tell()) - bounded.unused_bytes
        if member_end <= pos:
            break
        pos = member_end
        raw_stream.seek(pos)
        peek = raw_stream.read(512 if kind == "gzip" else 12)
        if not _stream_candidate(peek, 0, kind):
            break

    # Compression boundaries can coincide with a nested file. Resolve the
    # enclosing archive first, even when one member is a valid archive alone.
    with _ConcatStream(member_paths, artifacts.budget) as combined:
        height = _scan_members(combined, artifacts, depth, output_name)
    return height, pos - start_pos


def _zip_candidate(data: bytes, offset: int) -> bool:
    """Distinguish record fields from a literal PK marker in plain data."""
    if data.startswith(_ZIP_START, offset):
        # A local record has a little-endian version and a nonempty filename.
        return (
            offset + 30 <= len(data)
            and 0 < struct.unpack_from("<H", data, offset + 4)[0] <= 63
            and struct.unpack_from("<H", data, offset + 26)[0] > 0
        )
    if data.startswith(_ZIP_END, offset):
        # Retain truncated or inconsistent empty records for strict validation.
        return data[offset + 4:offset + 8] == bytes(4) or data[offset + 8:offset + 20] == bytes(12)
    return False


def _stream_candidate(data: bytes, offset: int, kind: str) -> bool:
    """Apply the same bounded check at boundaries and inside unstructured data."""
    if not validate_stream_magic(data, offset, kind):
        return False
    if kind != "gzip":
        return True
    try:
        if not data[offset + 3] & 0x1E:
            # No optional fields. Probe raw DEFLATE so checksum failures
            # remain the responsibility of the real gzip decoder.
            probe = zlib.decompressobj(-zlib.MAX_WBITS)
            probe.decompress(data[offset + 10:offset + 512], 64)
            return True
        probe = zlib.decompressobj(16 + zlib.MAX_WBITS)
        for i in range(offset, min(offset + 512, len(data))):
            if probe.decompress(data[i:i + 1], 1) or probe.eof:
                return True
    except zlib.error:
        return False
    # Long optional headers are inconclusive. Let the bounded decoder decide.
    return True


def _next_archive_start(stream: _ConcatStream, pos: int, budget: Budget, probes: int = 0) -> int:
    """Search the logical bytes, independent of the compressor's split points."""
    while pos < stream.total_size:
        budget.check_deadline()
        stream.seek(pos)
        # Include enough lookahead for a full TAR header at the last byte.
        data = stream.read(_CHUNK + 511)
        stop = min(len(data), _CHUNK)
        best = stop
        # Bound the search by the first valid TAR header before spending
        # probe budget on bytes that belong to its contents.
        magic = data.find(b"ustar", 257)
        while magic >= 0 and magic - 257 < best:
            if is_valid_tar_header(data, magic - 257):
                best = magic - 257
                break
            magic = data.find(b"ustar", magic + 1)
        for marker, kind in (
            (_ZIP_START, "zip"), (_ZIP_END, "zip"), (_XZ_MAGIC, "xz"),
            (_BZ2_MAGIC, "bz2"), (_GZIP_MAGIC, "gzip"),
        ):
            offset = data.find(marker)
            while 0 <= offset < best:
                if kind == "gzip" and validate_stream_magic(data, offset, kind):
                    budget.check_deadline()
                    probes += 1
                    if probes > _MAX_CANDIDATES:
                        raise UnsafeCarving("Too many possible gzip headers")
                valid = (
                    _zip_candidate(data, offset) if kind == "zip"
                    else _stream_candidate(data, offset, kind)
                )
                if valid:
                    best = offset
                    break
                offset = data.find(marker, offset + 1)
        if best < stop:
            return pos + best
        if not stop:
            break
        pos += stop
    return stream.total_size


def _scan_members(
    combined: _ConcatStream,
    artifacts: Artifacts,
    depth: int,
    output_name: str,
) -> int:
    """Expand consecutive archives in logical byte order without restaging."""
    cursor = 0
    max_sub_height = 1
    while cursor < combined.total_size:
        artifacts.budget.check_deadline()
        combined.seek(cursor)
        head = combined.read(512)
        if not head:
            break
        if head == bytes(512) and combined.read(512) == bytes(512):
            # Two zero records mark an empty TAR. A single zero block
            # may instead be a plain member before another archive.
            artifacts.budget.count_fragment_candidate()
            cursor += 1024
            while combined.read(512) == bytes(512):
                cursor += 512
        elif head.startswith(_ZIP_END) and _zip_candidate(head, 0):
            artifacts.budget.count_fragment_candidate()
            size = _empty_zip_size(head, combined.total_size - cursor)
            if size is None:
                raise UnsafeCarving("Invalid empty ZIP end record")
            cursor += size
        elif head.startswith(_ZIP_START) and _zip_candidate(head, 0):
            artifacts.budget.count_fragment_candidate()
            end = _find_zip_end_at(
                combined, combined.total_size, cursor, artifacts.budget
            )
            if end is None or end <= cursor:
                raise UnsafeCarving("Incomplete or inconsistent ZIP archive")
            sub = _SubStream(combined, cursor, end - cursor, artifacts.budget)
            max_sub_height = max(
                max_sub_height,
                1
                + extract_archive_stream(
                    sub,
                    sub.total_size,
                    artifacts,
                    depth + 1,
                    kind="zip",
                    original_name=output_name,
                ),
            )
            cursor = end
        elif is_valid_tar_header(head, 0):
            artifacts.budget.count_fragment_candidate()
            end = _find_tar_end_at(
                combined, combined.total_size, cursor, artifacts.budget
            )
            if end is None or end <= cursor:
                break
            sub = _SubStream(combined, cursor, end - cursor, artifacts.budget)
            max_sub_height = max(
                max_sub_height,
                1
                + extract_archive_stream(
                    sub,
                    sub.total_size,
                    artifacts,
                    depth + 1,
                    kind="tar",
                    original_name=output_name,
                ),
            )
            cursor = end
        else:
            sub_kind = None
            for candidate_kind in ("xz", "gzip", "bz2"):
                if _stream_candidate(head, 0, candidate_kind):
                    sub_kind = candidate_kind
                    break
            if sub_kind is None:
                cursor = _next_archive_start(
                    combined, cursor + 1, artifacts.budget,
                    probes=int(validate_stream_magic(head, 0, "gzip")),
                )
                continue
            artifacts.budget.count_fragment_candidate()
            sub = _SubStream(
                combined, cursor, combined.total_size - cursor, artifacts.budget
            )
            sub_height, consumed = extract_compressed_stream(
                sub,
                sub_kind,
                artifacts,
                output_name=_decompressed_name(output_name or "archive", sub_kind),
                tool=sub_kind,
                depth=depth + 1,
            )
            if consumed <= 0:
                break
            max_sub_height = max(max_sub_height, 1 + sub_height)
            cursor += consumed

    # A recognized header without an exact boundary still needs the
    # standard decoder's validation (including truncation and CRC checks).
    if cursor < combined.total_size:
        tail = _SubStream(combined, cursor, combined.total_size - cursor, artifacts.budget)
        tail_kind = detect_archive_kind_stream(tail)
        if tail_kind is not None:
            height = extract_archive_stream(
                tail, tail.total_size, artifacts, depth + 1, kind=tail_kind,
                original_name=output_name,
            )
            max_sub_height = max(max_sub_height, 1 + height)
    return max_sub_height


def extract_compressed(
    source: Path,
    kind: str,
    artifacts: Artifacts,
    depth: int = 1,
    *,
    original_name: str = "",
) -> int:
    """Expand each compressed stream digest once; return its subtree height."""
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("Archive nesting depth limit exceeded")
    artifacts.budget.check_deadline()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    cached_height = artifacts.expanded.get(digest)
    if cached_height is not None:
        if depth + cached_height - 1 > _MAX_DEPTH:
            raise UnsafeCarving("Archive nesting depth limit exceeded")
        return cached_height
    out_name = _decompressed_name(original_name or source.name, kind)
    with source.open("rb") as stream:
        height, _ = extract_compressed_stream(
            stream, kind, artifacts, output_name=out_name, tool=kind, depth=depth
        )
    artifacts.expanded[digest] = height
    return height


def extract_archive(
    source: Path,
    artifacts: Artifacts,
    depth: int = 1,
    *,
    kind: str | None = None,
    original_name: str = "",
) -> int:
    """Dispatch any supported archive or compressed stream through unified budgets."""
    archive_kind = kind or detect_archive_kind(source)
    if archive_kind == "zip":
        return extract_zip(source, artifacts, depth)
    if archive_kind == "tar":
        return extract_tar(source, artifacts, depth)
    if archive_kind in ("gzip", "bz2", "xz"):
        return extract_compressed(
            source, archive_kind, artifacts, depth, original_name=original_name
        )
    return 0


def inspect_foremost(directory: Path, expected: dict[str, int]) -> list[tuple[Path, int]]:
    """Only collect regular, single-link files matching the audit manifest."""
    if directory.is_symlink():
        raise UnsafeCarving("Foremost output directory is a link")
    found = []
    names = set()
    directory_count = 0
    total = 0
    for root, dirs, files in os.walk(directory, followlinks=False):
        for dirname in dirs:
            directory_count += 1
            candidate = Path(root) / dirname
            if directory_count > _MAX_FILES or not stat.S_ISDIR(candidate.lstat().st_mode):
                raise UnsafeCarving("Unsafe Foremost output directory")
        for filename in files:
            path = Path(root) / filename
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise UnsafeCarving("Unsafe Foremost output file")
            if not path.resolve().is_relative_to(directory.resolve()):
                raise UnsafeCarving("Foremost output escaped staging directory")
            if path == directory / "audit.txt":
                continue
            if filename not in expected or filename in names:
                raise UnsafeCarving("Unexpected Foremost output file")
            total += info.st_size
            if total > _MAX_TOTAL or info.st_size > _MAX_FILE:
                raise UnsafeCarving("Foremost output byte limit exceeded")
            names.add(filename)
            found.append((path, expected[filename]))
    if names != set(expected):
        raise UnsafeCarving("Foremost output did not match audit")
    return sorted(found, key=lambda item: (item[1], item[0].name))


def _remaining_timeout(deadline: float, cap: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Carving time budget exceeded")
    return min(cap, remaining)


def foremost_scan(source: Path, work: Path, deadline: float) -> list[tuple[Path, int]]:
    """Audit first, then carve with OS file-size limits derived from file count.

    Foremost writes raw slices (does not expand ZIP members). Its deterministic
    audit-only pass uses the same input and options as the carving pass.
    """
    audit = work / "foremost-audit"
    carved = work / "foremost"
    args = ["foremost", "-i", str(source), "-q"]
    preflight = run_tool(
        ["prlimit", f"--fsize={_AUDIT_LIMIT}:{_AUDIT_LIMIT}", "--", *args,
         "-o", str(audit), "-w"],
        cwd=work, timeout=_remaining_timeout(deadline, 15.0),
    )
    check_tool(preflight, "Foremost audit")
    expected = parse_audit(audit / "audit.txt", preflight=True)
    if not expected:
        return []
    # Every predicted slice gets at most its share of the aggregate allowance.
    per_file = min(_MAX_FILE, _MAX_TOTAL // len(expected))
    result = run_tool(
        ["prlimit", f"--fsize={per_file}:{per_file}", "--", *args, "-o", str(carved)],
        cwd=work, timeout=_remaining_timeout(deadline, 15.0),
    )
    check_tool(result, "Foremost carving")
    actual = parse_audit(carved / "audit.txt")
    # Audit-only names omit zero padding and collision suffixes. Compare
    # source offsets and types, then use the actual names for collection.
    def identity(rows):
        return Counter((offset, Path(name).suffix.lower()) for name, offset in rows)

    if identity(actual) != identity(expected):
        raise UnsafeCarving("Foremost audit changed between passes")
    return inspect_foremost(carved, dict(actual))


def check_tool(result, label: str) -> None:
    if result.timed_out:
        raise TimeoutError(f"{label} timed out")
    if result.returncode != 0 or result.truncated:
        raise UnsafeCarving(f"{label} failed or returned truncated output")


def is_image_self_match(path: Path, offset: int, data: bytes) -> bool:
    """A carved copy of the original image or its image-only prefix is noise."""
    size = path.stat().st_size
    if offset == 0 and 0 < size <= len(data):
        with path.open("rb") as stream:
            for pos in range(0, size, _CHUNK):
                if stream.read(min(_CHUNK, size - pos)) != data[pos:min(pos + _CHUNK, size)]:
                    return False
        return True
    return False


@register_analyzer
class CarvingAnalyzer(BaseAnalyzer):
    name = "carving"
    label = "Binwalk + Foremost"
    supported_mimes = frozenset({"image/*"})
    timeout = 60.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        stage_output = ""
        try:
            deadline = time.monotonic() + self.timeout
            info = ctx.file_path.lstat()
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_INPUT:
                raise UnsafeCarving("Input must be a regular image within the size limit")
            with ctx.file_path.open("rb") as stream:
                data = stream.read(_MAX_INPUT + 1)
            if len(data) > _MAX_INPUT:
                raise UnsafeCarving("Input size limit exceeded")

            ctx.result_dir.mkdir(parents=True, exist_ok=True)
            target = ctx.result_dir / self.name
            if target.exists() or target.is_symlink():
                raise UnsafeCarving("Carving output already exists")
            with tempfile.TemporaryDirectory(prefix=".carving-", dir=ctx.result_dir) as tmp:
                work = Path(tmp).resolve()
                stage = work / "artifacts"
                stage.mkdir()
                # Use an immutable private copy and absolute arguments.
                source = work / "image.bin"
                source.write_bytes(data)
                source.chmod(0o400)
                scan = run_tool(
                    ["binwalk", str(source)],
                    cwd=work,
                    timeout=_remaining_timeout(deadline, 12.0),
                )
                check_tool(scan, "Binwalk")
                signatures = parse_signatures(scan.stdout, len(data))
                stage_output = "DECIMAL      HEXADECIMAL      DESCRIPTION\n"
                stage_output += "\n".join(
                    f"{row['offset']:<12} 0x{row['offset']:08X}       {row['description']}"
                    for row in signatures
                )
                artifacts = Artifacts(stage, Budget(deadline=deadline))
                zip_offsets = {
                    row["offset"] for row in signatures if "zip archive" in row["description"].lower()
                }
                candidates: list[tuple[int, str, int | None]] = [
                    (start, "zip", end) for start, end in zip_ranges(data)
                ]
                candidates.extend(
                    (offset, kind, None)
                    for offset, kind in binwalk_archive_offsets(signatures, data, [])
                )
                candidates.sort(key=lambda item: item[0])
                covered_spans: list[tuple[int, int]] = []
                for offset, kind, zip_end in candidates:
                    if any(start <= offset < end for start, end in covered_spans):
                        continue
                    artifacts.budget.check_deadline()
                    if kind == "zip" and zip_end is not None:
                        tool = "binwalk" if offset in zip_offsets else "zip-range"
                        path = artifacts.add(
                            io.BytesIO(data[offset:zip_end]), f"zip-{offset}.zip", tool
                        )
                        extract_zip(path, artifacts)
                        covered_spans.append((offset, zip_end))
                    elif kind == "tar":
                        raw_slice = io.BytesIO(data[offset:])
                        _, consumed = extract_tar_stream(
                            raw_slice, artifacts, tool="binwalk", depth=1
                        )
                        if consumed > 0:
                            covered_spans.append((offset, offset + consumed))
                    else:
                        raw_slice = io.BytesIO(data[offset:])
                        _, consumed = extract_compressed_stream(
                            raw_slice,
                            kind,
                            artifacts,
                            output_name=_decompressed_name(f"{kind}-{offset}", kind, offset),
                            tool="binwalk",
                            depth=1,
                        )
                        if consumed > 0:
                            covered_spans.append((offset, offset + consumed))

                artifacts.budget.check_deadline()
                for path, offset in foremost_scan(source, work, deadline):
                    if is_image_self_match(path, offset, data):
                        continue
                    with path.open("rb") as stream:
                        saved = artifacts.add(stream, path.name, "foremost")
                    nested_kind = detect_archive_kind(saved)
                    if nested_kind is not None:
                        extract_archive(
                            saved, artifacts, depth=1, kind=nested_kind, original_name=path.name
                        )

                # No partial results are visible if anything is rejected.
                if artifacts.items:
                    stage.rename(target)
                return AnalyzerResult(
                    status="found" if artifacts.items else "nothing",
                    summary=f"Recovered {len(artifacts.items)} unique file(s)"
                    if artifacts.items else "No embedded files recovered",
                    output=stage_output,
                    files=[item["path"] for item in artifacts.items],
                    meta={"signatures": signatures, "files": artifacts.items,
                          "processed_bytes": artifacts.budget.consumed},
                )
        except TimeoutError as exc:
            return AnalyzerResult(status="timeout", summary=str(exc), output=stage_output)
        except UnsafeCarving as exc:
            return AnalyzerResult(status="error", summary=str(exc), output=stage_output)
        except (
            OSError,
            RuntimeError,
            ValueError,
            zipfile.BadZipFile,
            tarfile.TarError,
            EOFError,
            zlib.error,
            lzma.LZMAError,
        ):
            return AnalyzerResult(
                status="error", summary="Unable to safely complete file carving",
                output=stage_output,
            )
