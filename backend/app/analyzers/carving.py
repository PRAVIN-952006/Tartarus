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
        return offset + 10 <= len(data) and data[offset:offset + 3] == _GZIP_MAGIC
    if kind == "bz2":
        return (
            offset + 4 <= len(data)
            and data[offset:offset + 3] == _BZ2_MAGIC
            and data[offset + 3] in _BZ2_LEVELS
        )
    if kind == "xz":
        return offset + 12 <= len(data) and data[offset:offset + 6] == _XZ_MAGIC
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


def detect_archive_kind(path: Path) -> str | None:
    """Detect whether an extracted file is a supported nested archive or stream."""
    with path.open("rb") as stream:
        head = stream.read(512)
    if head.startswith(_ZIP_START) and zipfile.is_zipfile(path):
        return "zip"
    if validate_stream_magic(head, 0, "xz"):
        return "xz"
    if validate_stream_magic(head, 0, "gzip"):
        return "gzip"
    if validate_stream_magic(head, 0, "bz2"):
        return "bz2"
    if is_valid_tar_header(head, 0):
        return "tar"
    if zipfile.is_zipfile(path):
        return "zip"
    return None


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


def check_zip_directory(source: Path, budget: Budget) -> None:
    """Reject excessive central directories before ZipFile allocates member objects."""
    with source.open("rb") as stream:
        stream.seek(max(0, source.stat().st_size - 65_557))
        tail = stream.read(65_557)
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


def extract_zip(source: Path, artifacts: Artifacts, depth: int = 1) -> int:
    """Expand each ZIP digest once; return its maximum archive subtree height."""
    if depth > _MAX_DEPTH:
        raise UnsafeCarving("ZIP nesting depth limit exceeded")
    artifacts.budget.check_deadline()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    cached_height = artifacts.expanded.get(digest)
    if cached_height is not None:
        # A previously expanded archive may now occur deeper in another archive.
        if depth + cached_height - 1 > _MAX_DEPTH:
            raise UnsafeCarving("ZIP nesting depth limit exceeded")
        return cached_height

    check_zip_directory(source, artifacts.budget)
    height = 1
    with zipfile.ZipFile(source) as archive:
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


def _reconstruct_concatenated(
    member_paths: list[Path],
    work_dir: Path,
    budget: Budget,
) -> Path:
    """Reconstruct a concatenated multi-member stream into a bounded temp file."""
    fd, raw_path = tempfile.mkstemp(prefix=".concat-", dir=work_dir)
    combined = Path(raw_path)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out:
            for member_path in member_paths:
                with member_path.open("rb") as src:
                    while chunk := src.read(_CHUNK):
                        budget.check_deadline()
                        written += len(chunk)
                        if written > _MAX_FILE:
                            raise UnsafeCarving("Extraction byte limit exceeded")
                        out.write(chunk)
    except BaseException:
        combined.unlink(missing_ok=True)
        raise
    return combined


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
        peek = raw_stream.read(12)
        if not peek or not validate_stream_magic(peek, 0, kind):
            break

    max_height = 1
    if len(member_paths) == 1:
        nested_kind = detect_archive_kind(member_paths[0])
        if nested_kind is not None:
            max_height = max(
                max_height,
                1 + extract_archive(
                    member_paths[0],
                    artifacts,
                    depth + 1,
                    kind=nested_kind,
                    original_name=output_name,
                ),
            )
    elif len(member_paths) > 1:
        combined = _reconstruct_concatenated(
            member_paths, artifacts.stage.parent, artifacts.budget
        )
        try:
            combined_kind = detect_archive_kind(combined)
            if combined_kind is not None:
                max_height = max(
                    max_height,
                    1 + extract_archive(
                        combined,
                        artifacts,
                        depth + 1,
                        kind=combined_kind,
                        original_name=output_name,
                    ),
                )
            else:
                for member_path in member_paths:
                    nested_kind = detect_archive_kind(member_path)
                    if nested_kind is not None:
                        max_height = max(
                            max_height,
                            1 + extract_archive(
                                member_path,
                                artifacts,
                                depth + 1,
                                kind=nested_kind,
                                original_name=output_name,
                            ),
                        )
        finally:
            combined.unlink(missing_ok=True)
    return max_height, pos - start_pos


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
