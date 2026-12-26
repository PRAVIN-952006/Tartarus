"""Clean-room streaming bit-plane decomposition engine for Tartarus.

Splits any supported image into:
- 32 binary (1-bit) bit planes across RGBA channels (bits 0..7),
- 1 combined RGB LSB composite (bit 0 of R, G, and B amplified to 0/255),
- 4 deterministic, provably bijective 24-bit colour remaps powered by a
  4-round 12-bit balanced Feistel network (L1-cache-resident lookup tables),
- an optional raw 16-bit LSB plane (``raw16_bit_0``) when a 16-bit source
  carries non-uniform low-byte data that 8-bit quantization would hide, and
- nearest-neighbor downscaled previews whenever ``max(width, height) > 4096``
  while keeping every full-resolution PNG intact.

All disk writes stream strip-by-strip into a PID-tagged staging directory and
swap into ``<result_dir>/bitplanes`` atomically, with automatic recovery and
cleanup of orphaned staging directories left behind by forced termination
(``SIGKILL``).
"""

from __future__ import annotations

import gc
import os
import re
import secrets
import shutil
import struct
import threading
import warnings
import weakref
import zlib
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Any, BinaryIO, ClassVar

import numpy as np
from PIL import Image, UnidentifiedImageError

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer

CHANNEL_ORDER: tuple[str, ...] = ("r", "g", "b", "a")
BIT_DEPTH: int = 8
DEFAULT_PALETTE_SEEDS: tuple[int, ...] = (
    0x54415201,
    0x54415202,
    0x54415203,
    0x54415204,
)
PREVIEW_LIMIT_PX: int = 4096
PREVIEW_TARGET_PX: int = 1024
PIXEL_CAP: int = 100_000_000
STRIP_ROWS: int = 256
PNG_COMPRESSION_LEVEL: int = 1

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_STAGE_PREFIX = ".bp-work-"
_STAGE_NAME_RE = re.compile(r"^\.bp-work-(\d+)-[0-9a-f]+$")
_SIXTEEN_BIT_MODES = frozenset({"I;16", "I;16B", "I;16L", "I;16N"})


class PixelBudgetExceededError(ValueError):
    """Raised when an image's declared header dimensions exceed the RAM cap."""


class RenderCancelledError(RuntimeError):
    """Internal signal raised inside worker threads when a run is cancelled."""


@dataclass(frozen=True, slots=True)
class NormalizedImage:
    """Normalized 8-bit RGBA raster plus optional 16-bit forensic metadata."""

    rgba: np.ndarray
    source_mode: str
    raw16_lsb: np.ndarray | None = None
    sixteen_bit_report: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class PlaneBundle:
    """In-memory decomposition returned by :func:`decompose`."""

    planes: dict[str, Image.Image]
    rgb_lsb: Image.Image
    remaps: dict[str, Image.Image]
    source_mode: str
    width: int
    height: int
    bit1_density: dict[str, float]
    previews: dict[str, Image.Image] | None = None
    raw16_lsb: Image.Image | None = None
    sixteen_bit_report: dict[str, Any] | None = None

    def all_views(self) -> dict[str, Image.Image]:
        """Return every full-resolution view in canonical display order."""
        merged: dict[str, Image.Image] = dict(self.planes)
        merged["rgb_lsb"] = self.rgb_lsb
        merged.update(self.remaps)
        if self.raw16_lsb is not None:
            merged["raw16_bit_0"] = self.raw16_lsb
        return merged


class FeistelColorCipher:
    """Deterministic 4-round balanced Feistel bijection over all 2^24 RGB triples.

    Each 24-bit RGB pixel is split into two 12-bit halves ``(L, R)``. Each round
    applies ``L, R = R, L ^ F_k(R)`` where ``F_k`` is a 4096-entry ``uint16``
    table (8 KB, L1-cache resident). Because every Feistel network is strictly
    invertible for any round function ``F_k``, two distinct 24-bit colours —
    even differing by 1 bit in an LSB — are guaranteed to map to distinct,
    visually separated output colours.
    """

    __slots__ = ("_tables", "seed")

    def __init__(self, seed: int, *, rounds: int = 4) -> None:
        if rounds < 2:
            raise ValueError("FeistelColorCipher requires at least 2 rounds")
        self.seed = int(seed)
        rng = np.random.default_rng(self.seed)
        self._tables: tuple[np.ndarray, ...] = tuple(
            rng.integers(0, 4096, size=4096, dtype=np.uint16) for _ in range(rounds)
        )

    def apply_rgb(self, rgb: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
        """Bijectively remap an ``(H, W, 3)`` (or ``(H, W, 4)``) ``uint8`` slice."""
        r = rgb[..., 0].astype(np.uint16)
        g = rgb[..., 1].astype(np.uint16)
        b = rgb[..., 2].astype(np.uint16)

        left = (r << 4) | (g >> 4)
        right = ((g & 0x0F) << 8) | b

        for table in self._tables:
            nxt = np.bitwise_xor(left, table[right])
            left = right
            right = nxt

        if out is None:
            out = np.empty((*rgb.shape[:-1], 3), dtype=np.uint8)
        out[..., 0] = (left >> 4).astype(np.uint8)
        out[..., 1] = (((left & 0x0F) << 4) | (right >> 8)).astype(np.uint8)
        out[..., 2] = (right & 0xFF).astype(np.uint8)
        return out

    def invert_rgb(self, rgb: np.ndarray) -> np.ndarray:
        """Exact mathematical inverse of :meth:`apply_rgb` (used for proofs/tests)."""
        r = rgb[..., 0].astype(np.uint16)
        g = rgb[..., 1].astype(np.uint16)
        b = rgb[..., 2].astype(np.uint16)

        left = (r << 4) | (g >> 4)
        right = ((g & 0x0F) << 8) | b

        for table in reversed(self._tables):
            prev_left = np.bitwise_xor(right, table[left])
            right = left
            left = prev_left

        restored = np.empty((*rgb.shape[:-1], 3), dtype=np.uint8)
        restored[..., 0] = (left >> 4).astype(np.uint8)
        restored[..., 1] = (((left & 0x0F) << 4) | (right >> 8)).astype(np.uint8)
        restored[..., 2] = (right & 0xFF).astype(np.uint8)
        return restored


class StreamingPngEncoder:
    """Zero-full-buffer streaming PNG writer for 1-bit grayscale and 8-bit RGB.

    Compresses and flushes ``IDAT`` chunks strip-by-strip directly to disk so
    peak memory stays proportional to one strip (``STRIP_ROWS``) rather than
    the whole image.
    """

    __slots__ = ("_bytes_written", "_closed", "_compressor", "_fh")

    def __init__(
        self,
        fh: BinaryIO,
        *,
        width: int,
        height: int,
        bit_depth: int,
        color_type: int,
        compress_level: int = PNG_COMPRESSION_LEVEL,
    ) -> None:
        self._fh = fh
        self._compressor = zlib.compressobj(level=compress_level)
        self._bytes_written = 0
        self._closed = False

        self._write_raw(_PNG_SIGNATURE)
        ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
        self._write_chunk(b"IHDR", ihdr)

    def _write_raw(self, payload: bytes) -> None:
        self._fh.write(payload)
        self._bytes_written += len(payload)

    def _write_chunk(self, tag: bytes, data: bytes) -> None:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        self._write_raw(struct.pack(">I", len(data)))
        self._write_raw(tag)
        if data:
            self._write_raw(data)
        self._write_raw(struct.pack(">I", crc))

    def push_strip(self, filtered_rows: bytes | memoryview) -> None:
        """Compress one strip of filter-prefixed scanlines and flush any output."""
        compressed = self._compressor.compress(filtered_rows)
        if compressed:
            self._write_chunk(b"IDAT", compressed)

    def finish(self) -> int:
        """Flush zlib tail, write ``IEND``, and return total PNG bytes written."""
        if self._closed:
            return self._bytes_written
        tail = self._compressor.flush()
        if tail:
            self._write_chunk(b"IDAT", tail)
        self._write_chunk(b"IEND", b"")
        self._closed = True
        return self._bytes_written


def assert_pixel_budget(width: int, height: int, *, max_pixels: int = PIXEL_CAP) -> None:
    """Validate image dimensions before Pillow decodes pixel data."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")
    total = width * height
    if total > max_pixels:
        raise PixelBudgetExceededError(
            f"Image dimensions {width}x{height} ({total:,} px) exceed "
            f"pixel budget ({max_pixels:,} px)"
        )


def compute_preview_dimensions(
    width: int,
    height: int,
    *,
    limit: int = PREVIEW_LIMIT_PX,
    target: int = PREVIEW_TARGET_PX,
) -> tuple[int, int] | None:
    """Return aspect-preserving preview ``(w, h)`` if image exceeds *limit*."""
    longest = max(width, height)
    if longest <= limit:
        return None
    scale = target / float(longest)
    return max(1, round(width * scale)), max(1, round(height * scale))


def downscale_nearest(array: np.ndarray, target_size: tuple[int, int]) -> np.ndarray:
    """Fast nearest-neighbor stride subsample that preserves crisp bit edges."""
    target_w, target_h = target_size
    src_h, src_w = array.shape[:2]
    row_idx = (np.arange(target_h, dtype=np.int64) * src_h) // target_h
    col_idx = (np.arange(target_w, dtype=np.int64) * src_w) // target_w
    # Select rows first, then columns — avoids materializing intermediate full-width copies
    # when downscaling wide images dramatically.
    sampled = array[row_idx]
    return np.ascontiguousarray(sampled[:, col_idx])


def _extract_sixteen_bit(
    image: Image.Image, *, capture_low_lsb: bool
) -> NormalizedImage:
    """Decode a 16-bit grayscale image, checking tRNS before downshifting."""
    raw16 = np.asarray(image, dtype=np.uint16)
    height, width = raw16.shape

    trns_value = image.info.get("transparency")
    has_trns = isinstance(trns_value, int)
    if has_trns:
        alpha = np.where(raw16 == trns_value, np.uint8(0), np.uint8(255))
    else:
        alpha = np.full((height, width), 255, dtype=np.uint8)

    low_byte = (raw16 & 0x00FF).astype(np.uint8)
    active_low_bits: list[int] = []
    for bit in range(BIT_DEPTH):
        mask = np.uint8(1 << bit)
        plane = (low_byte & mask) != 0
        if bool(plane.any()) and not bool(plane.all()):
            active_low_bits.append(bit)

    raw_low_lsb = (low_byte & 1).astype(np.uint8) if (capture_low_lsb and active_low_bits) else None
    high_byte = (raw16 >> 8).astype(np.uint8)

    rgba = np.empty((height, width, 4), dtype=np.uint8)
    rgba[..., 0] = high_byte
    rgba[..., 1] = high_byte
    rgba[..., 2] = high_byte
    rgba[..., 3] = alpha

    report = {
        "has_trns": has_trns,
        "trns_value": trns_value if has_trns else None,
        "low_byte_active_bits": active_low_bits,
    }
    return NormalizedImage(
        rgba=rgba,
        source_mode=image.mode,
        raw16_lsb=raw_low_lsb,
        sixteen_bit_report=report,
    )


def load_rgba_array(
    image: Image.Image,
    *,
    max_pixels: int = PIXEL_CAP,
    capture_low_lsb: bool = True,
) -> NormalizedImage:
    """Normalize any Pillow image mode to a contiguous ``(H, W, 4)`` uint8 array."""
    assert_pixel_budget(image.width, image.height, max_pixels=max_pixels)
    source_mode = image.mode

    if source_mode in _SIXTEEN_BIT_MODES:
        return _extract_sixteen_bit(image, capture_low_lsb=capture_low_lsb)

    # Pillow's convert("RGBA") handles P (+ tRNS), L (+ tRNS), LA, RGB (+ tRNS),
    # 1-bit monochrome, CMYK, and YCbCr cleanly.
    converted = image if source_mode == "RGBA" else image.convert("RGBA")
    rgba = np.ascontiguousarray(np.asarray(converted, dtype=np.uint8))
    if rgba.ndim != 3 or rgba.shape[2] != 4:
        raise ValueError(f"Expected RGBA raster, got shape {rgba.shape}")
    return NormalizedImage(rgba=rgba, source_mode=source_mode)


def _encode_bitplane_file(
    channel: np.ndarray,
    bit: int,
    dest: Path,
    *,
    stop_event: threading.Event,
    compress_level: int = PNG_COMPRESSION_LEVEL,
) -> tuple[float, int]:
    """Stream one 1-bit grayscale PNG plane to *dest*; return ``(ones_ratio, bytes)``."""
    height, width = channel.shape
    packed_row_bytes = (width + 7) // 8
    strip_buf = np.empty((min(STRIP_ROWS, height), packed_row_bytes + 1), dtype=np.uint8)
    strip_buf[:, 0] = 0  # PNG filter type 0 (None)

    mask = np.uint8(1 << bit)
    ones_total = 0

    with dest.open("wb") as fh:
        encoder = StreamingPngEncoder(
            fh,
            width=width,
            height=height,
            bit_depth=1,
            color_type=0,
            compress_level=compress_level,
        )
        for y0 in range(0, height, STRIP_ROWS):
            if stop_event.is_set():
                raise RenderCancelledError("Bit-plane encoding cancelled")
            y1 = min(y0 + STRIP_ROWS, height)
            rows = y1 - y0
            bits = ((channel[y0:y1] & mask) != 0).astype(np.uint8)
            ones_total += int(bits.sum())
            packed = np.packbits(bits, axis=1, bitorder="big")
            view = strip_buf[:rows]
            view[:, 1:] = packed
            encoder.push_strip(memoryview(view).cast("B"))
        byte_count = encoder.finish()

    ratio = ones_total / float(width * height)
    return ratio, byte_count


def _encode_binary_mask_file(
    binary_mask: np.ndarray,
    dest: Path,
    *,
    stop_event: threading.Event,
    compress_level: int = PNG_COMPRESSION_LEVEL,
) -> int:
    """Stream a pre-extracted 0/1 uint8 mask (e.g. ``raw16_bit_0``) as 1-bit PNG."""
    height, width = binary_mask.shape
    packed_row_bytes = (width + 7) // 8
    strip_buf = np.empty((min(STRIP_ROWS, height), packed_row_bytes + 1), dtype=np.uint8)
    strip_buf[:, 0] = 0

    with dest.open("wb") as fh:
        encoder = StreamingPngEncoder(
            fh,
            width=width,
            height=height,
            bit_depth=1,
            color_type=0,
            compress_level=compress_level,
        )
        for y0 in range(0, height, STRIP_ROWS):
            if stop_event.is_set():
                raise RenderCancelledError("Binary mask encoding cancelled")
            y1 = min(y0 + STRIP_ROWS, height)
            rows = y1 - y0
            packed = np.packbits(binary_mask[y0:y1], axis=1, bitorder="big")
            view = strip_buf[:rows]
            view[:, 1:] = packed
            encoder.push_strip(memoryview(view).cast("B"))
        return encoder.finish()


def _encode_rgb_lsb_file(
    rgba: np.ndarray,
    dest: Path,
    *,
    stop_event: threading.Event,
    compress_level: int = PNG_COMPRESSION_LEVEL,
) -> int:
    """Stream the combined RGB bit-0 composite as an 8-bit RGB PNG."""
    height, width, _ = rgba.shape
    row_bytes = width * 3
    strip_buf = np.empty((min(STRIP_ROWS, height), row_bytes + 1), dtype=np.uint8)
    strip_buf[:, 0] = 0

    with dest.open("wb") as fh:
        encoder = StreamingPngEncoder(
            fh,
            width=width,
            height=height,
            bit_depth=8,
            color_type=2,
            compress_level=compress_level,
        )
        for y0 in range(0, height, STRIP_ROWS):
            if stop_event.is_set():
                raise RenderCancelledError("RGB LSB encoding cancelled")
            y1 = min(y0 + STRIP_ROWS, height)
            rows = y1 - y0
            lsb = (rgba[y0:y1, :, :3] & np.uint8(1)) * np.uint8(255)
            view = strip_buf[:rows]
            view[:, 1:] = lsb.reshape(rows, row_bytes)
            encoder.push_strip(memoryview(view).cast("B"))
        return encoder.finish()


def _encode_remap_file(
    rgba: np.ndarray,
    cipher: FeistelColorCipher,
    dest: Path,
    *,
    stop_event: threading.Event,
    compress_level: int = PNG_COMPRESSION_LEVEL,
) -> int:
    """Stream one bijective Feistel colour remap as an 8-bit RGB PNG."""
    height, width, _ = rgba.shape
    row_bytes = width * 3
    strip_buf = np.empty((min(STRIP_ROWS, height), row_bytes + 1), dtype=np.uint8)
    strip_buf[:, 0] = 0
    rgb_scratch = np.empty((min(STRIP_ROWS, height), width, 3), dtype=np.uint8)

    with dest.open("wb") as fh:
        encoder = StreamingPngEncoder(
            fh,
            width=width,
            height=height,
            bit_depth=8,
            color_type=2,
            compress_level=compress_level,
        )
        for y0 in range(0, height, STRIP_ROWS):
            if stop_event.is_set():
                raise RenderCancelledError("Colour remap encoding cancelled")
            y1 = min(y0 + STRIP_ROWS, height)
            rows = y1 - y0
            remapped = cipher.apply_rgb(rgba[y0:y1], out=rgb_scratch[:rows])
            view = strip_buf[:rows]
            view[:, 1:] = remapped.reshape(rows, row_bytes)
            encoder.push_strip(memoryview(view).cast("B"))
        return encoder.finish()


def _render_view_collection(
    rgba: np.ndarray,
    output_dir: Path,
    rel_prefix: str,
    *,
    raw16_lsb: np.ndarray | None,
    seeds: tuple[int, ...],
    max_workers: int,
    compress_level: int,
) -> tuple[dict[str, str], dict[str, float], int]:
    """Encode a full set of views into *output_dir* with bounded concurrency."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stop_event = threading.Event()
    jobs: list[tuple[str, str, Callable[[], tuple[float | None, int]]]] = []

    for ch_idx, ch_name in enumerate(CHANNEL_ORDER):
        channel_view = rgba[:, :, ch_idx]
        for bit in range(BIT_DEPTH):
            key = f"{ch_name}_bit_{bit}"
            dest = output_dir / f"{key}.png"
            jobs.append(
                (
                    key,
                    f"{rel_prefix}/{key}.png",
                    lambda c=channel_view, b=bit, p=dest: _encode_bitplane_file(
                        c, b, p, stop_event=stop_event, compress_level=compress_level
                    ),
                )
            )

    lsb_dest = output_dir / "rgb_lsb.png"
    jobs.append(
        (
            "rgb_lsb",
            f"{rel_prefix}/rgb_lsb.png",
            lambda p=lsb_dest: (
                None,
                _encode_rgb_lsb_file(
                    rgba, p, stop_event=stop_event, compress_level=compress_level
                ),
            ),
        )
    )

    for idx, seed in enumerate(seeds):
        key = f"remap_{idx}"
        dest = output_dir / f"{key}.png"
        cipher = FeistelColorCipher(seed)
        jobs.append(
            (
                key,
                f"{rel_prefix}/{key}.png",
                lambda cp=cipher, p=dest: (
                    None,
                    _encode_remap_file(
                        rgba, cp, p, stop_event=stop_event, compress_level=compress_level
                    ),
                ),
            )
        )

    if raw16_lsb is not None:
        dest = output_dir / "raw16_bit_0.png"
        jobs.append(
            (
                "raw16_bit_0",
                f"{rel_prefix}/raw16_bit_0.png",
                lambda m=raw16_lsb, p=dest: (
                    None,
                    _encode_binary_mask_file(
                        m, p, stop_event=stop_event, compress_level=compress_level
                    ),
                ),
            )
        )

    rel_paths: dict[str, str] = {}
    densities: dict[str, float] = {}
    total_bytes = 0
    in_flight: dict[Future[tuple[float | None, int]], tuple[str, str]] = {}

    def _collect(done_futs: set[Future[tuple[float | None, int]]]) -> None:
        nonlocal total_bytes
        for fut in done_futs:
            key, rel = in_flight.pop(fut)
            ratio, nbytes = fut.result()
            rel_paths[key] = rel
            total_bytes += nbytes
            if ratio is not None:
                densities[key] = ratio

    worker_count = max(1, min(max_workers, len(jobs)))
    pool = ThreadPoolExecutor(max_workers=worker_count)
    try:
        for key, rel, fn in jobs:
            while len(in_flight) >= worker_count:
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                _collect(done)
            in_flight[pool.submit(fn)] = (key, rel)

        while in_flight:
            done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            _collect(done)
    except BaseException:
        stop_event.set()
        for fut in in_flight:
            fut.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)

    ordered_keys = [key for key, _, _ in jobs]
    return (
        {key: rel_paths[key] for key in ordered_keys},
        {
            f"{ch}_bit_{bit}": densities[f"{ch}_bit_{bit}"]
            for ch in CHANNEL_ORDER
            for bit in range(BIT_DEPTH)
        },
        total_bytes,
    )


def _pid_is_alive(pid: int) -> bool:
    """Return ``True`` if *pid* refers to a live OS process."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _DirLock:
    """Weak-referenceable wrapper around ``threading.RLock``."""

    __slots__ = ("__weakref__", "lock")

    def __init__(self) -> None:
        self.lock = threading.RLock()


class StagingWorkspace:
    """Crash-safe staging directory with atomic swap and ``SIGKILL`` recovery.

    Writes go into ``<result_dir>/.bp-work-<pid>-<nonce>/bitplanes`` so any
    existing ``<result_dir>/bitplanes`` remains completely untouched until
    :meth:`commit`. Active staging directories in the current process are
    tracked in a thread-safe registry and per-directory operations
    (``prepare``, ``commit``, ``cleanup``, and ``recover_orphans``) are
    serialized per ``result_dir`` so concurrent workspaces in the same
    process never delete each other's active staging directories or race on
    the atomic swap.
    """

    _registry_lock: ClassVar[threading.Lock] = threading.Lock()
    _active_stage_roots: ClassVar[set[Path]] = set()
    _dir_locks: ClassVar[weakref.WeakValueDictionary[Path, _DirLock]] = (
        weakref.WeakValueDictionary()
    )

    @classmethod
    def _lock_for(cls, result_dir: Path) -> _DirLock:
        key = result_dir.resolve()
        with cls._registry_lock:
            holder = cls._dir_locks.get(key)
            if holder is None:
                holder = _DirLock()
                cls._dir_locks[key] = holder
            return holder

    def __init__(self, result_dir: Path) -> None:
        self.result_dir = result_dir
        self.final_dir = result_dir / "bitplanes"
        self.stage_root = result_dir / f"{_STAGE_PREFIX}{os.getpid()}-{secrets.token_hex(6)}"
        self.staged_dir = self.stage_root / "bitplanes"
        self.backup_dir = self.stage_root / "previous_bitplanes"
        self._active_key: Path | None = None

    @classmethod
    def recover_orphans(cls, result_dir: Path) -> int:
        """Sweep dead ``.bp-work-*`` directories left behind by ``SIGKILL``.

        Skips any staging directory belonging to an active workspace in the
        current process or a live external PID. If an orphaned staging dir
        contains ``previous_bitplanes`` while ``result_dir/bitplanes`` is
        missing, the backup is restored before the staging dir is removed.
        """
        holder = cls._lock_for(result_dir)
        with holder.lock:
            if not result_dir.exists():
                return 0
            final_dir = result_dir / "bitplanes"
            current_pid = os.getpid()
            cleaned = 0

            with cls._registry_lock:
                active_roots = frozenset(cls._active_stage_roots)

            for entry in list(result_dir.iterdir()):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                match = _STAGE_NAME_RE.match(entry.name)
                if match is None:
                    continue
                if entry.resolve() in active_roots:
                    continue
                owner_pid = int(match.group(1))
                if owner_pid != current_pid and _pid_is_alive(owner_pid):
                    continue

                orphaned_backup = entry / "previous_bitplanes"
                if orphaned_backup.exists() and not final_dir.exists():
                    try:
                        orphaned_backup.rename(final_dir)
                    except OSError:
                        # Keep the directory holding the only backup intact for a later retry.
                        continue
                shutil.rmtree(entry, ignore_errors=True)
                cleaned += 1

            return cleaned

    def prepare(self) -> Path:
        """Create the staging directory and return its ``bitplanes`` path."""
        holder = self._lock_for(self.result_dir)
        with holder.lock:
            if self._active_key is not None:
                raise RuntimeError("StagingWorkspace is already prepared")
            self.result_dir.mkdir(parents=True, exist_ok=True)
            self.recover_orphans(self.result_dir)
            resolved = self.stage_root.resolve()
            with self._registry_lock:
                self._active_stage_roots.add(resolved)
                self._active_key = resolved
            try:
                self.staged_dir.mkdir(parents=True, exist_ok=False)
            except BaseException:
                with self._registry_lock:
                    self._active_stage_roots.discard(resolved)
                    self._active_key = None
                raise
            return self.staged_dir

    def commit(self) -> None:
        """Atomically replace ``result_dir/bitplanes`` with the staged output."""
        holder = self._lock_for(self.result_dir)
        with holder.lock:
            if not self.final_dir.exists():
                self.staged_dir.rename(self.final_dir)
                return

            self.final_dir.rename(self.backup_dir)
            try:
                self.staged_dir.rename(self.final_dir)
            except BaseException:
                if self.backup_dir.exists() and not self.final_dir.exists():
                    self.backup_dir.rename(self.final_dir)
                raise

    def cleanup(self) -> None:
        """Remove the staging directory unless it holds the only surviving backup."""
        holder = self._lock_for(self.result_dir)
        with holder.lock:
            with self._registry_lock:
                key = self._active_key or self.stage_root.resolve()
                self._active_stage_roots.discard(key)
                self._active_key = None
            if self.backup_dir.exists() and not self.final_dir.exists():
                shutil.rmtree(self.staged_dir, ignore_errors=True)
                return
            shutil.rmtree(self.stage_root, ignore_errors=True)


def _build_pil_views(
    rgba: np.ndarray,
    *,
    seeds: tuple[int, ...],
) -> tuple[dict[str, Image.Image], Image.Image, dict[str, Image.Image], dict[str, float]]:
    """Construct in-memory Pillow images for :func:`decompose`."""
    height, width, _ = rgba.shape
    total_pixels = float(width * height)
    planes: dict[str, Image.Image] = {}
    densities: dict[str, float] = {}

    for ch_idx, ch_name in enumerate(CHANNEL_ORDER):
        ch_arr = rgba[:, :, ch_idx]
        for bit in range(BIT_DEPTH):
            key = f"{ch_name}_bit_{bit}"
            bits = ((ch_arr >> bit) & 1).astype(np.uint8)
            densities[key] = float(bits.sum()) / total_pixels
            packed = np.packbits(bits, axis=1, bitorder="big")
            planes[key] = Image.frombytes("1", (width, height), packed.tobytes())

    rgb_lsb_arr = (rgba[:, :, :3] & np.uint8(1)) * np.uint8(255)
    rgb_lsb = Image.fromarray(rgb_lsb_arr, mode="RGB")

    remaps: dict[str, Image.Image] = {}
    for idx, seed in enumerate(seeds):
        cipher = FeistelColorCipher(seed)
        remapped = cipher.apply_rgb(rgba)
        remaps[f"remap_{idx}"] = Image.fromarray(remapped, mode="RGB")

    return planes, rgb_lsb, remaps, densities


def decompose(
    image: Image.Image,
    *,
    remap_seeds: tuple[int, ...] = DEFAULT_PALETTE_SEEDS,
    preview_limit: int = PREVIEW_LIMIT_PX,
    max_pixels: int = PIXEL_CAP,
) -> PlaneBundle:
    """Decompose *image* into 32 bit planes, RGB LSB, and 4 bijective remaps."""
    norm = load_rgba_array(image, max_pixels=max_pixels, capture_low_lsb=True)
    rgba = norm.rgba
    height, width, _ = rgba.shape

    planes, rgb_lsb, remaps, densities = _build_pil_views(rgba, seeds=remap_seeds)

    raw16_img: Image.Image | None = None
    if norm.raw16_lsb is not None:
        packed = np.packbits(norm.raw16_lsb, axis=1, bitorder="big")
        raw16_img = Image.frombytes("1", (width, height), packed.tobytes())

    previews: dict[str, Image.Image] | None = None
    preview_size = compute_preview_dimensions(width, height, limit=preview_limit)
    if preview_size is not None:
        small_rgba = downscale_nearest(rgba, preview_size)
        p_planes, p_lsb, p_remaps, _ = _build_pil_views(small_rgba, seeds=remap_seeds)
        previews = dict(p_planes)
        previews["rgb_lsb"] = p_lsb
        previews.update(p_remaps)
        if norm.raw16_lsb is not None:
            small_raw16 = downscale_nearest(norm.raw16_lsb, preview_size)
            packed_p = np.packbits(small_raw16, axis=1, bitorder="big")
            previews["raw16_bit_0"] = Image.frombytes("1", preview_size, packed_p.tobytes())

    return PlaneBundle(
        planes=planes,
        rgb_lsb=rgb_lsb,
        remaps=remaps,
        source_mode=norm.source_mode,
        width=width,
        height=height,
        bit1_density=densities,
        previews=previews,
        raw16_lsb=raw16_img,
        sixteen_bit_report=norm.sixteen_bit_report,
    )


def _human_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _build_report_text(
    *,
    filename: str,
    width: int,
    height: int,
    source_mode: str,
    densities: dict[str, float],
    total_bytes: int,
    full_count: int,
    preview_size: tuple[int, int] | None,
    sixteen_bit_report: dict[str, Any] | None,
) -> str:
    lines = [
        f"File: {filename}",
        f"Dimensions: {width} x {height} ({width * height:,} pixels)",
        f"Source mode: {source_mode} -> normalized RGBA",
        f"Views generated: {full_count} full-resolution PNGs (32 bit planes, rgb_lsb, 4 Feistel remaps)",
    ]
    if preview_size is not None:
        lines.append(
            f"Previews: {full_count} downscaled PNGs at {preview_size[0]} x {preview_size[1]} "
            f"(exceeds {PREVIEW_LIMIT_PX} px threshold; full-resolution downloads kept)"
        )
    if sixteen_bit_report is not None:
        active = sixteen_bit_report["low_byte_active_bits"]
        low_detail = (
            f"active bits {active} (saved raw16_bit_0.png)"
            if active
            else "uniform low byte"
        )
        lines.append(
            f"16-bit source: tRNS evaluated before >>8 shift "
            f"(has_trns={sixteen_bit_report['has_trns']}); low byte: {low_detail}"
        )

    lines.append("")
    lines.append("Bit-1 density per plane (bit 7 MSB -> bit 0 LSB):")
    lines.append("  Ch    b7     b6     b5     b4     b3     b2     b1     b0")
    for ch in CHANNEL_ORDER:
        row = "  ".join(f"{densities[f'{ch}_bit_{b}']:.2f}" for b in range(7, -1, -1))
        lines.append(f"  {ch.upper()}   {row}")

    lines.append("")
    lines.append(f"Total PNG output size: {_human_size(total_bytes)} ({total_bytes:,} bytes)")
    return "\n".join(lines) + "\n"


@register_analyzer
class BitPlanesAnalyzer(BaseAnalyzer):
    """Tartarus analyzer plugin for streaming bit-plane decomposition."""

    name = "bitplanes"
    label = "Bit-Plane Decomposition"
    supported_mimes = frozenset({"image/*"})
    needs_password = False
    deep_only = False
    timeout = 90.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            st = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded image file",
            )

        if not S_ISREG(st.st_mode):
            return AnalyzerResult(
                status="error",
                summary="Uploaded path is not a regular file",
            )

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(ctx.file_path) as img:
                    n_frames = int(getattr(img, "n_frames", 1))
                    norm = load_rgba_array(
                        img, max_pixels=PIXEL_CAP, capture_low_lsb=True
                    )
        except PixelBudgetExceededError as exc:
            return AnalyzerResult(status="error", summary=str(exc))
        except Image.DecompressionBombError:
            return AnalyzerResult(
                status="error",
                summary=f"Image exceeds safe pixel limit ({PIXEL_CAP:,} pixels)",
            )
        except (UnidentifiedImageError, ValueError, OSError) as exc:
            return AnalyzerResult(
                status="error",
                summary=f"Unable to decode image for bit-plane decomposition ({type(exc).__name__})",
            )

        rgba = norm.rgba
        raw16_lsb = norm.raw16_lsb
        height, width, _ = rgba.shape
        max_workers = max(1, min(8, os.cpu_count() or 4))

        workspace = StagingWorkspace(ctx.result_dir)
        try:
            staged_dir = workspace.prepare()
            full_paths, densities, full_bytes = _render_view_collection(
                rgba,
                staged_dir,
                "bitplanes",
                raw16_lsb=raw16_lsb,
                seeds=DEFAULT_PALETTE_SEEDS,
                max_workers=max_workers,
                compress_level=PNG_COMPRESSION_LEVEL,
            )

            preview_paths: dict[str, str] = {}
            preview_bytes = 0
            preview_size = compute_preview_dimensions(width, height)
            if preview_size is not None:
                small_rgba = downscale_nearest(rgba, preview_size)
                small_raw16 = (
                    downscale_nearest(raw16_lsb, preview_size)
                    if raw16_lsb is not None
                    else None
                )
                try:
                    preview_paths, _, preview_bytes = _render_view_collection(
                        small_rgba,
                        staged_dir / "previews",
                        "bitplanes/previews",
                        raw16_lsb=small_raw16,
                        seeds=DEFAULT_PALETTE_SEEDS,
                        max_workers=max_workers,
                        compress_level=PNG_COMPRESSION_LEVEL,
                    )
                finally:
                    del small_rgba
                    del small_raw16

            workspace.commit()
        finally:
            workspace.cleanup()
            del rgba
            del raw16_lsb
            if width * height > PREVIEW_LIMIT_PX * PREVIEW_LIMIT_PX:
                gc.collect()

        sixteen_report = dict(norm.sixteen_bit_report) if norm.sixteen_bit_report else None
        if sixteen_report is not None and "raw16_bit_0" in full_paths:
            sixteen_report["low_byte_lsb_file"] = full_paths["raw16_bit_0"]

        total_bytes = full_bytes + preview_bytes
        all_files = list(full_paths.values()) + list(preview_paths.values())
        full_count = len(full_paths)

        views_index = {
            key: {
                "full": full_rel,
                "preview": preview_paths.get(key, full_rel),
            }
            for key, full_rel in full_paths.items()
        }

        if preview_size is not None:
            summary = (
                f"Generated {full_count} full-res bit-plane PNGs ({width}x{height} {norm.source_mode}) "
                f"and {len(preview_paths)} previews ({preview_size[0]}x{preview_size[1]})"
            )
        else:
            summary = (
                f"Generated {full_count} bit-plane PNGs "
                f"({width}x{height} {norm.source_mode}, {_human_size(total_bytes)})"
            )

        output_text = _build_report_text(
            filename=ctx.file_path.name,
            width=width,
            height=height,
            source_mode=norm.source_mode,
            densities=densities,
            total_bytes=total_bytes,
            full_count=full_count,
            preview_size=preview_size,
            sixteen_bit_report=sixteen_report,
        )

        meta: dict[str, Any] = {
            "width": width,
            "height": height,
            "source_mode": norm.source_mode,
            "n_frames": n_frames,
            "full_count": full_count,
            "preview_count": len(preview_paths),
            "preview_dimensions": list(preview_size) if preview_size else None,
            "remap_seeds": list(DEFAULT_PALETTE_SEEDS),
            "bit1_density": densities,
            "total_bytes": total_bytes,
            "views": views_index,
        }
        if sixteen_report is not None:
            meta["sixteen_bit"] = sixteen_report

        return AnalyzerResult(
            status="found",
            summary=summary,
            output=output_text,
            files=all_files,
            meta=meta,
        )
