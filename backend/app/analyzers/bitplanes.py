"""Streaming bit-plane decomposition, combined LSB, and bijective colour remap analyzer."""

from __future__ import annotations

import gc
import os
import shutil
import struct
import tempfile
import threading
import warnings
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import Any

import numpy as np
from filelock import FileLock, Timeout
from PIL import Image, UnidentifiedImageError

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer

CHANNELS: tuple[str, ...] = ("r", "g", "b", "a")
NUM_BITS = 8
REMAP_SEEDS: tuple[int, ...] = (101, 202, 303, 404)
PREVIEW_DIMENSION_THRESHOLD = 4096
PREVIEW_MAX_SIDE = 1024
MAX_IMAGE_PIXELS = 100_000_000

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IDAT_CHUNK_LIMIT = 65536
_STRIP_ROWS = 256
_DEFAULT_COMPRESS_LEVEL = 1
_STAGE_PREFIX = ".bitplanes-stage-"
_STAGE_REGISTRY_LOCK = threading.Lock()
_ACTIVE_STAGE_DIRS: set[Path] = set()
_RESULT_DIR_LOCKS_MUTEX = threading.Lock()
_RESULT_DIR_LOCKS: dict[Path, threading.RLock] = {}
_REMAP_PERMS: tuple[tuple[int, int, int], ...] = (
    (0, 1, 2),
    (1, 2, 0),
    (2, 0, 1),
    (0, 2, 1),
)


class ImagePixelLimitError(ValueError):
    """Raised when an image exceeds the configured pixel safety limit."""


class _AbortedWriteError(Exception):
    """Internal signal raised inside a worker thread when execution is cancelled."""


@dataclass(frozen=True)
class RemapTables:
    """Deterministic bijective 24-bit RGB permutation tables."""

    luts: tuple[np.ndarray, np.ndarray, np.ndarray]
    mix01: np.ndarray
    mix02: np.ndarray
    mix12: np.ndarray
    channel_perm: tuple[int, int, int]


@dataclass
class BitPlaneDecomposition:
    """In-memory output returned by :func:`decompose`."""

    width: int
    height: int
    source_mode: str
    planes: dict[str, Image.Image]
    rgb_lsb: Image.Image
    remaps: dict[str, Image.Image]
    previews: dict[str, Image.Image] = field(default_factory=dict)
    sixteen_bit_info: dict[str, Any] | None = None

    def all_views(self) -> dict[str, Image.Image]:
        """Return all 37 standard views ordered deterministically."""
        views = dict(self.planes)
        views["rgb_lsb"] = self.rgb_lsb
        views.update(self.remaps)
        return views


def validate_image_dimensions(
    image: Image.Image,
    *,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> tuple[int, int]:
    """Check image header dimensions against *max_pixels* before decoding pixels."""
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")
    if width * height > max_pixels:
        raise ImagePixelLimitError(
            f"Image dimensions {width}x{height} ({width * height:,} pixels) "
            f"exceed the {max_pixels:,}-pixel limit"
        )
    return width, height


def _inspect_low_byte_activity(raw: np.ndarray) -> dict[str, Any]:
    """Summarize variation in the discarded low 8 bits of a 16-bit image."""
    height, _ = raw.shape
    first_low = int(raw[0, 0]) & 0xFF
    diff_mask = 0
    for y0 in range(0, height, _STRIP_ROWS):
        y1 = min(y0 + _STRIP_ROWS, height)
        strip_low = raw[y0:y1] & 0xFF
        diff_mask |= int(np.bitwise_or.reduce(strip_low ^ first_low, axis=None))
        if diff_mask == 0xFF:
            break
    active_bits = [bit for bit in range(NUM_BITS) if (diff_mask >> bit) & 1]
    return {
        "low_byte_varying": bool(active_bits),
        "low_byte_active_bits": active_bits,
    }


def _is_sixteen_bit_mode(image: Image.Image, raw: np.ndarray) -> bool:
    """Return True when Pillow's decoded container holds >8-bit grayscale samples."""
    if image.mode.startswith("I;16") or raw.dtype == np.uint16:
        return True
    if image.mode == "I":
        if image.info.get("bitdepth") == 16 or image.format == "PNG":
            return True
        if raw.size > 0 and int(raw.max()) > 255:
            return True
    return False


def normalize_to_rgba(
    image: Image.Image,
    *,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> tuple[np.ndarray, str, dict[str, Any] | None]:
    """Convert any supported Pillow image to contiguous uint8 RGBA.

    Validates header dimensions before triggering pixel decoding and compares
    16-bit grayscale samples against PNG ``tRNS`` transparency *before*
    downshifting from 16 bits to 8 bits.
    """
    width, height = validate_image_dimensions(image, max_pixels=max_pixels)
    source_mode = image.mode

    if source_mode == "I" or source_mode.startswith("I;16"):
        image.load()
        raw = np.asarray(image)
        if raw.ndim != 2:
            raw = raw.reshape(height, width)

        transparency = image.info.get("transparency")
        has_trns = isinstance(transparency, int)
        if has_trns:
            alpha = np.where(raw == transparency, np.uint8(0), np.uint8(255))
        else:
            alpha = np.full((height, width), 255, dtype=np.uint8)

        is_16bit = _is_sixteen_bit_mode(image, raw)
        sixteen_bit_info: dict[str, Any] | None = None
        if is_16bit:
            sixteen_bit_info = _inspect_low_byte_activity(raw)
            sixteen_bit_info["source_dtype"] = str(raw.dtype)
            sixteen_bit_info["has_trns"] = has_trns
            if raw.dtype == np.uint16:
                gray8 = (raw >> 8).astype(np.uint8)
            else:
                gray8 = (np.clip(raw, 0, 65535) >> 8).astype(np.uint8)
        else:
            gray8 = np.clip(raw, 0, 255).astype(np.uint8)

        rgba = np.empty((height, width, 4), dtype=np.uint8)
        rgba[:, :, 0] = gray8
        rgba[:, :, 1] = gray8
        rgba[:, :, 2] = gray8
        rgba[:, :, 3] = alpha
        return rgba, source_mode, sixteen_bit_info

    if source_mode == "RGBA":
        image.load()
        rgba = np.empty((height, width, 4), dtype=np.uint8)
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            strip = image.crop((0, y0, width, y1))
            try:
                rgba[y0:y1] = np.asarray(strip, dtype=np.uint8)
            finally:
                strip.close()
        return rgba, source_mode, None

    if source_mode == "RGB" and "transparency" not in image.info:
        image.load()
        rgba = np.empty((height, width, 4), dtype=np.uint8)
        rgba[:, :, 3] = 255
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            strip = image.crop((0, y0, width, y1))
            try:
                rgba[y0:y1, :, :3] = np.asarray(strip, dtype=np.uint8)
            finally:
                strip.close()
        return rgba, source_mode, None

    image.load()
    converted = image.convert("RGBA")
    try:
        rgba = np.asarray(converted, dtype=np.uint8)
        return np.ascontiguousarray(rgba), source_mode, None
    finally:
        converted.close()


def _build_remap_tables(seed: int, index: int) -> RemapTables:
    """Create deterministic bijective 24-bit RGB remap lookup tables."""
    rng = np.random.default_rng(seed)
    luts = (
        rng.permutation(256).astype(np.uint8),
        rng.permutation(256).astype(np.uint8),
        rng.permutation(256).astype(np.uint8),
    )
    return RemapTables(
        luts=luts,
        mix01=rng.integers(0, 256, size=256, dtype=np.uint8),
        mix02=rng.integers(0, 256, size=256, dtype=np.uint8),
        mix12=rng.integers(0, 256, size=256, dtype=np.uint8),
        channel_perm=_REMAP_PERMS[index % len(_REMAP_PERMS)],
    )


class _WorkerScratch:
    """Reusable per-worker strip buffers to avoid repeated temporary allocations."""

    def __init__(self, width: int, max_strip_h: int) -> None:
        self.width = width
        self.max_strip_h = max(1, max_strip_h)
        self._plane_work: np.ndarray | None = None
        self._remap_tmp: np.ndarray | None = None
        self._bit_filtered: np.ndarray | None = None
        self._rgb_filtered: np.ndarray | None = None

    def plane_work(self, strip_h: int) -> np.ndarray:
        if self._plane_work is None or strip_h > self._plane_work.shape[0]:
            self._plane_work = np.empty(
                (max(self.max_strip_h, strip_h), self.width), dtype=np.uint8
            )
        return self._plane_work[:strip_h]

    def remap_pair(self, strip_h: int) -> tuple[np.ndarray, np.ndarray]:
        s0 = self.plane_work(strip_h)
        if self._remap_tmp is None or strip_h > self._remap_tmp.shape[0]:
            self._remap_tmp = np.empty(
                (max(self.max_strip_h, strip_h), self.width), dtype=np.uint8
            )
        return s0, self._remap_tmp[:strip_h]

    def bit_filtered(self, strip_h: int) -> np.ndarray:
        row_bytes = (self.width + 7) // 8
        if self._bit_filtered is None or strip_h > self._bit_filtered.shape[0]:
            buf = np.empty(
                (max(self.max_strip_h, strip_h), row_bytes + 1), dtype=np.uint8
            )
            buf[:, 0] = 0
            self._bit_filtered = buf
        return self._bit_filtered[:strip_h]

    def rgb_filtered(self, strip_h: int) -> tuple[np.ndarray, np.ndarray]:
        if self._rgb_filtered is None or strip_h > self._rgb_filtered.shape[0]:
            buf = np.empty(
                (max(self.max_strip_h, strip_h), self.width * 3 + 1), dtype=np.uint8
            )
            buf[:, 0] = 0
            self._rgb_filtered = buf
        filtered = self._rgb_filtered[:strip_h]
        rgb_view = np.ndarray(
            shape=(strip_h, self.width, 3),
            dtype=np.uint8,
            buffer=self._rgb_filtered,
            offset=1,
            strides=(self._rgb_filtered.strides[0], 3, 1),
        )
        return filtered, rgb_view


def _apply_remap_slice(
    rgb_slice: np.ndarray,
    tables: RemapTables,
    *,
    out: np.ndarray | None = None,
    scratch: _WorkerScratch | None = None,
) -> np.ndarray:
    """Apply bijective 3-channel permutation with cross-channel diffusion."""
    strip_h, width = rgb_slice.shape[0], rgb_slice.shape[1]
    p0, p1, p2 = tables.channel_perm
    l0, l1, l2 = tables.luts

    if out is None:
        out = np.empty((strip_h, width, 3), dtype=np.uint8)

    if scratch is not None and scratch.width == width:
        s0, s1 = scratch.remap_pair(strip_h)
    else:
        s0 = np.empty((strip_h, width), dtype=np.uint8)
        s1 = np.empty((strip_h, width), dtype=np.uint8)

    s0[:] = l0[rgb_slice[:, :, p0]]
    out[:, :, 0] = s0

    s1[:] = tables.mix01[s0]
    np.bitwise_xor(s1, rgb_slice[:, :, p1], out=s1)
    s1[:] = l1[s1]
    out[:, :, 1] = s1

    s0[:] = tables.mix02[s0]
    np.bitwise_xor(s0, tables.mix12[s1], out=s0)
    np.bitwise_xor(s0, rgb_slice[:, :, p2], out=s0)
    out[:, :, 2] = l2[s0]
    return out


def _compute_preview_size(
    width: int,
    height: int,
    *,
    max_side: int = PREVIEW_MAX_SIDE,
) -> tuple[int, int]:
    """Compute aspect-preserving downscaled preview dimensions."""
    longest = max(width, height)
    if longest <= max_side:
        return width, height
    scale = max_side / longest
    return max(1, round(width * scale)), max(1, round(height * scale))


def _subsample_rgba(
    rgba: np.ndarray,
    *,
    max_side: int = PREVIEW_MAX_SIDE,
) -> tuple[np.ndarray, tuple[int, int]]:
    """Sample a small nearest-neighbor RGBA view directly without full-width copies."""
    height, width, _ = rgba.shape
    pw, ph = _compute_preview_size(width, height, max_side=max_side)
    ys = np.linspace(0, height - 1, ph, dtype=np.intp)
    xs = np.linspace(0, width - 1, pw, dtype=np.intp)
    return np.ascontiguousarray(rgba[ys[:, None], xs]), (pw, ph)


def _prepend_filter_zero(rows_2d: np.ndarray) -> bytes:
    """Prefix every scanline row with PNG filter type 0 (None)."""
    height, row_bytes = rows_2d.shape
    filtered = np.empty((height, row_bytes + 1), dtype=np.uint8)
    filtered[:, 0] = 0
    filtered[:, 1:] = rows_2d
    return filtered.tobytes()


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    """Serialize one PNG chunk with CRC-32."""
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _write_png_chunk(fh: Any, chunk_type: bytes, data: bytes | memoryview) -> int:
    """Write one PNG chunk directly to *fh* without concatenating payload bytes."""
    crc = zlib.crc32(data, zlib.crc32(chunk_type)) & 0xFFFFFFFF
    fh.write(struct.pack(">I", len(data)))
    fh.write(chunk_type)
    if data:
        fh.write(data)
    fh.write(struct.pack(">I", crc))
    return len(data) + 12


def _write_streaming_png(
    out_path: Path,
    width: int,
    height: int,
    *,
    color_type: int,
    bit_depth: int,
    strip_bytes_iter: Iterator[bytes | memoryview],
    compress_level: int = _DEFAULT_COMPRESS_LEVEL,
    stop_event: threading.Event | None = None,
) -> int:
    """Write a standard PNG to disk in bounded strips without full-frame copies."""
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    compressor = zlib.compressobj(level=compress_level)
    buffer = bytearray()
    bytes_written = len(_PNG_SIGNATURE)

    with out_path.open("wb") as fh:
        fh.write(_PNG_SIGNATURE)
        bytes_written += _write_png_chunk(fh, b"IHDR", ihdr)
        for raw_strip in strip_bytes_iter:
            if stop_event is not None and stop_event.is_set():
                raise _AbortedWriteError
            compressed = compressor.compress(raw_strip)
            if not compressed:
                continue
            if not buffer and len(compressed) >= _IDAT_CHUNK_LIMIT:
                comp_view = memoryview(compressed)
                offset = 0
                limit = len(comp_view)
                while limit - offset >= _IDAT_CHUNK_LIMIT:
                    bytes_written += _write_png_chunk(
                        fh, b"IDAT", comp_view[offset : offset + _IDAT_CHUNK_LIMIT]
                    )
                    offset += _IDAT_CHUNK_LIMIT
                if offset < limit:
                    buffer.extend(comp_view[offset:])
                comp_view.release()
            else:
                buffer.extend(compressed)
                if len(buffer) >= _IDAT_CHUNK_LIMIT:
                    buf_view = memoryview(buffer)
                    offset = 0
                    limit = len(buf_view)
                    while limit - offset >= _IDAT_CHUNK_LIMIT:
                        bytes_written += _write_png_chunk(
                            fh, b"IDAT", buf_view[offset : offset + _IDAT_CHUNK_LIMIT]
                        )
                        offset += _IDAT_CHUNK_LIMIT
                    buf_view.release()
                    del buffer[:offset]
        tail = compressor.flush()
        if tail:
            buffer.extend(tail)
        if buffer:
            buf_view = memoryview(buffer)
            offset = 0
            limit = len(buf_view)
            while offset < limit:
                end = min(offset + _IDAT_CHUNK_LIMIT, limit)
                bytes_written += _write_png_chunk(fh, b"IDAT", buf_view[offset:end])
                offset = end
            buf_view.release()
        bytes_written += _write_png_chunk(fh, b"IEND", b"")

    return bytes_written


def _stream_bitplane_png(
    channel: np.ndarray,
    bit: int,
    out_path: Path,
    *,
    compress_level: int = _DEFAULT_COMPRESS_LEVEL,
    stop_event: threading.Event | None = None,
    scratch: _WorkerScratch | None = None,
) -> tuple[int, float]:
    """Stream one 1-bit monochrome PNG bit plane and compute its white ratio."""
    height, width = channel.shape
    mask = np.uint8(1 << bit)
    ones_count = 0
    active_scratch = (
        scratch
        if (scratch is not None and scratch.width == width)
        else _WorkerScratch(width, min(_STRIP_ROWS, height))
    )

    def strips() -> Iterator[memoryview]:
        nonlocal ones_count
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            strip_h = y1 - y0
            work = active_scratch.plane_work(strip_h)
            np.bitwise_and(channel[y0:y1], mask, out=work)
            ones_count += int(np.count_nonzero(work))
            filtered = active_scratch.bit_filtered(strip_h)
            filtered[:, 1:] = np.packbits(work, axis=1)
            yield memoryview(filtered)

    try:
        num_bytes = _write_streaming_png(
            out_path,
            width,
            height,
            color_type=0,
            bit_depth=1,
            strip_bytes_iter=strips(),
            compress_level=compress_level,
            stop_event=stop_event,
        )
    except _AbortedWriteError:
        return 0, 0.0
    ratio = ones_count / (width * height)
    return num_bytes, round(ratio, 6)


def _stream_rgb_lsb_png(
    rgba: np.ndarray,
    out_path: Path,
    *,
    compress_level: int = _DEFAULT_COMPRESS_LEVEL,
    stop_event: threading.Event | None = None,
    scratch: _WorkerScratch | None = None,
) -> int:
    """Stream the combined RGB LSB (bit 0 of R, G, B scaled to 0/255) as RGB PNG."""
    height, width, _ = rgba.shape
    active_scratch = (
        scratch
        if (scratch is not None and scratch.width == width)
        else _WorkerScratch(width, min(_STRIP_ROWS, height))
    )

    def strips() -> Iterator[memoryview]:
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            strip_h = y1 - y0
            filtered, rgb_view = active_scratch.rgb_filtered(strip_h)
            np.bitwise_and(rgba[y0:y1, :, :3], np.uint8(1), out=rgb_view)
            np.multiply(rgb_view, np.uint8(255), out=rgb_view)
            yield memoryview(filtered)

    try:
        return _write_streaming_png(
            out_path,
            width,
            height,
            color_type=2,
            bit_depth=8,
            strip_bytes_iter=strips(),
            compress_level=compress_level,
            stop_event=stop_event,
        )
    except _AbortedWriteError:
        return 0


def _stream_remap_png(
    rgba: np.ndarray,
    tables: RemapTables,
    out_path: Path,
    *,
    compress_level: int = _DEFAULT_COMPRESS_LEVEL,
    stop_event: threading.Event | None = None,
    scratch: _WorkerScratch | None = None,
) -> int:
    """Stream a bijective 24-bit seeded colour remap as an RGB PNG."""
    height, width, _ = rgba.shape
    active_scratch = (
        scratch
        if (scratch is not None and scratch.width == width)
        else _WorkerScratch(width, min(_STRIP_ROWS, height))
    )

    def strips() -> Iterator[memoryview]:
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            strip_h = y1 - y0
            filtered, rgb_view = active_scratch.rgb_filtered(strip_h)
            _apply_remap_slice(
                rgba[y0:y1], tables, out=rgb_view, scratch=active_scratch
            )
            yield memoryview(filtered)

    try:
        return _write_streaming_png(
            out_path,
            width,
            height,
            color_type=2,
            bit_depth=8,
            strip_bytes_iter=strips(),
            compress_level=compress_level,
            stop_event=stop_event,
        )
    except _AbortedWriteError:
        return 0


def _build_in_memory_views(
    rgba: np.ndarray,
    *,
    seeds: tuple[int, ...] = REMAP_SEEDS,
) -> tuple[dict[str, Image.Image], Image.Image, dict[str, Image.Image]]:
    """Build all 37 PIL Images in memory from a normalized RGBA array."""
    height, width, _ = rgba.shape
    row_bytes = (width + 7) // 8
    scratch = _WorkerScratch(width, min(_STRIP_ROWS, height))
    planes: dict[str, Image.Image] = {}

    for ch_idx, ch_name in enumerate(CHANNELS):
        channel = rgba[:, :, ch_idx]
        for bit in range(NUM_BITS):
            mask = np.uint8(1 << bit)
            packed = np.empty((height, row_bytes), dtype=np.uint8)
            for y0 in range(0, height, _STRIP_ROWS):
                y1 = min(y0 + _STRIP_ROWS, height)
                work = scratch.plane_work(y1 - y0)
                np.bitwise_and(channel[y0:y1], mask, out=work)
                packed[y0:y1] = np.packbits(work, axis=1)
            planes[f"{ch_name}_bit_{bit}"] = Image.frombytes(
                "1", (width, height), packed.tobytes()
            )

    rgb_lsb_arr = np.empty((height, width, 3), dtype=np.uint8)
    for y0 in range(0, height, _STRIP_ROWS):
        y1 = min(y0 + _STRIP_ROWS, height)
        dest = rgb_lsb_arr[y0:y1]
        np.bitwise_and(rgba[y0:y1, :, :3], np.uint8(1), out=dest)
        np.multiply(dest, np.uint8(255), out=dest)
    rgb_lsb = Image.fromarray(rgb_lsb_arr, mode="RGB")

    remaps: dict[str, Image.Image] = {}
    for idx, seed in enumerate(seeds):
        tables = _build_remap_tables(seed, idx)
        remap_arr = np.empty((height, width, 3), dtype=np.uint8)
        for y0 in range(0, height, _STRIP_ROWS):
            y1 = min(y0 + _STRIP_ROWS, height)
            _apply_remap_slice(
                rgba[y0:y1], tables, out=remap_arr[y0:y1], scratch=scratch
            )
        remaps[f"remap_{idx}"] = Image.fromarray(remap_arr, mode="RGB")

    return planes, rgb_lsb, remaps


def decompose(
    image: Image.Image,
    *,
    max_pixels: int = MAX_IMAGE_PIXELS,
    preview_threshold: int = PREVIEW_DIMENSION_THRESHOLD,
    preview_max_side: int = PREVIEW_MAX_SIDE,
    seeds: tuple[int, ...] = REMAP_SEEDS,
) -> BitPlaneDecomposition:
    """Split *image* into 32 channel bit planes, RGB LSB view, and 4 colour remaps.

    When ``max(width, height) > preview_threshold``, downscaled preview images
    (up to *preview_max_side* px) are also attached in ``result.previews``.
    """
    rgba, source_mode, sixteen_bit_info = normalize_to_rgba(
        image, max_pixels=max_pixels
    )
    height, width, _ = rgba.shape
    planes, rgb_lsb, remaps = _build_in_memory_views(rgba, seeds=seeds)

    previews: dict[str, Image.Image] = {}
    if max(width, height) > preview_threshold:
        sub_rgba, _ = _subsample_rgba(rgba, max_side=preview_max_side)
        p_planes, p_lsb, p_remaps = _build_in_memory_views(sub_rgba, seeds=seeds)
        previews.update(p_planes)
        previews["rgb_lsb"] = p_lsb
        previews.update(p_remaps)

    return BitPlaneDecomposition(
        width=width,
        height=height,
        source_mode=source_mode,
        planes=planes,
        rgb_lsb=rgb_lsb,
        remaps=remaps,
        previews=previews,
        sixteen_bit_info=sixteen_bit_info,
    )


def _write_view_set(
    rgba: np.ndarray,
    target_dir: Path,
    rel_prefix: str,
    *,
    seeds: tuple[int, ...] = REMAP_SEEDS,
    max_workers: int = 4,
    compress_level: int = _DEFAULT_COMPRESS_LEVEL,
) -> tuple[dict[str, str], dict[str, float], int]:
    """Encode all 37 PNGs into *target_dir* with bounded in-flight tasks."""
    target_dir.mkdir(parents=True, exist_ok=True)
    height, width, _ = rgba.shape
    strip_cap = min(_STRIP_ROWS, height)
    rel_paths: dict[str, str] = {}
    ones_ratio: dict[str, float] = {}
    total_bytes = 0
    max_outstanding = max(1, max_workers)

    stop_event = threading.Event()
    worker_local = threading.local()

    def _get_scratch() -> _WorkerScratch:
        buf = getattr(worker_local, "scratch", None)
        if buf is None:
            buf = _WorkerScratch(width, strip_cap)
            worker_local.scratch = buf
        return buf

    plane_tasks: list[tuple[str, str, Callable[[], Any]]] = []
    heavy_tasks: list[tuple[str, str, Callable[[], Any]]] = []

    for ch_idx, ch_name in enumerate(CHANNELS):
        channel = rgba[:, :, ch_idx]
        for bit in range(NUM_BITS):
            key = f"{ch_name}_bit_{bit}"
            filename = f"{key}.png"
            rel_paths[key] = f"{rel_prefix}/{filename}"
            out_path = target_dir / filename
            plane_tasks.append(
                (
                    "plane",
                    key,
                    lambda c=channel, b=bit, p=out_path: _stream_bitplane_png(
                        c,
                        b,
                        p,
                        compress_level=compress_level,
                        stop_event=stop_event,
                        scratch=_get_scratch(),
                    ),
                )
            )

    rel_paths["rgb_lsb"] = f"{rel_prefix}/rgb_lsb.png"
    heavy_tasks.append(
        (
            "view",
            "rgb_lsb",
            lambda p=target_dir / "rgb_lsb.png": _stream_rgb_lsb_png(
                rgba,
                p,
                compress_level=compress_level,
                stop_event=stop_event,
                scratch=_get_scratch(),
            ),
        )
    )

    for idx, seed in enumerate(seeds):
        key = f"remap_{idx}"
        filename = f"{key}.png"
        rel_paths[key] = f"{rel_prefix}/{filename}"
        tables = _build_remap_tables(seed, idx)
        heavy_tasks.append(
            (
                "view",
                key,
                lambda t=tables, p=target_dir / filename: _stream_remap_png(
                    rgba,
                    t,
                    p,
                    compress_level=compress_level,
                    stop_event=stop_event,
                    scratch=_get_scratch(),
                ),
            )
        )

    # Schedule heavier 24-bit RGB tasks first to avoid tail latency on large images.
    tasks = heavy_tasks + plane_tasks

    pending: dict[Future[Any], tuple[str, str]] = {}

    def _drain(done_futures: set[Future[Any]]) -> None:
        nonlocal total_bytes
        for fut in done_futures:
            kind, key = pending.pop(fut)
            res = fut.result()
            if kind == "plane":
                nbytes, ratio = res
                total_bytes += nbytes
                ones_ratio[key] = ratio
            else:
                total_bytes += int(res)

    executor = ThreadPoolExecutor(max_workers=max_outstanding)
    try:
        for kind, key, fn in tasks:
            while len(pending) >= max_outstanding:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                _drain(done)
            fut = executor.submit(fn)
            pending[fut] = (kind, key)

        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            _drain(done)
    except BaseException:
        stop_event.set()
        for fut in pending:
            fut.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)

    ordered_ratios = {
        f"{ch}_bit_{bit}": ones_ratio[f"{ch}_bit_{bit}"]
        for ch in CHANNELS
        for bit in range(NUM_BITS)
    }
    return rel_paths, ordered_ratios, total_bytes


def _format_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable units."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} B" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _format_output(
    filename: str,
    width: int,
    height: int,
    source_mode: str,
    ones_ratio: dict[str, float],
    total_bytes: int,
    preview_dims: tuple[int, int] | None,
    sixteen_bit_info: dict[str, Any] | None,
) -> str:
    """Build a readable summary report for the Bit-Plane UI panel."""
    lines = [
        f"File: {filename}",
        f"Dimensions: {width} x {height} ({width * height:,} pixels)",
        f"Source mode: {source_mode} -> normalized RGBA",
        "Generated views: 32 bit planes (R/G/B/A bits 0-7), rgb_lsb, remap_0..remap_3 (37 full-res PNGs)",
    ]
    if preview_dims is not None:
        lines.append(
            f"Downscaled previews: 37 PNGs at {preview_dims[0]} x {preview_dims[1]} "
            f"(input exceeds {PREVIEW_DIMENSION_THRESHOLD} px; full-resolution downloads preserved)"
        )
    if sixteen_bit_info is not None:
        active = sixteen_bit_info["low_byte_active_bits"]
        low_note = (
            f"variation in bits {active}" if active else "uniform (no variation)"
        )
        lines.append(
            f"16-bit handling: tRNS transparency compared before >>8 shift "
            f"(has_trns={sixteen_bit_info['has_trns']}); low byte 0-7: {low_note}"
        )

    lines.append("")
    lines.append("Bit-1 density per plane (bit 7 MSB -> bit 0 LSB):")
    lines.append("  Ch    b7     b6     b5     b4     b3     b2     b1     b0")
    for ch in CHANNELS:
        vals = "  ".join(f"{ones_ratio[f'{ch}_bit_{b}']:.2f}" for b in range(7, -1, -1))
        lines.append(f"  {ch.upper()}   {vals}")

    lines.append("")
    lines.append(f"Total PNG output size: {_format_bytes(total_bytes)} ({total_bytes:,} bytes)")
    return "\n".join(lines) + "\n"


@contextmanager
def _serialize_result_dir(result_dir: Path) -> Iterator[None]:
    """Serialize BitPlanesAnalyzer runs targeting the same result directory."""
    resolved = result_dir.resolve()
    with _RESULT_DIR_LOCKS_MUTEX:
        thread_lock = _RESULT_DIR_LOCKS.get(resolved)
        if thread_lock is None:
            thread_lock = threading.RLock()
            _RESULT_DIR_LOCKS[resolved] = thread_lock

    lock_dir = result_dir / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    proc_lock = FileLock(str(lock_dir / "bitplanes.lock"))

    with thread_lock:
        proc_lock.acquire()
        try:
            yield
        finally:
            proc_lock.release()


def _is_stage_active(stage_root: Path) -> bool:
    """Return True if stage_root is actively owned by a live thread or process."""
    resolved = stage_root.resolve()
    with _STAGE_REGISTRY_LOCK:
        if resolved in _ACTIVE_STAGE_DIRS:
            return True

    owner_lock_path = stage_root / ".owner.lock"
    if not owner_lock_path.exists():
        return False

    probe = FileLock(str(owner_lock_path))
    try:
        probe.acquire(timeout=0)
    except (Timeout, OSError):
        return True
    else:
        probe.release()
        return False


@contextmanager
def _active_staging_dir(result_dir: Path) -> Iterator[Path]:
    """Create a tracked staging directory protected by in-process and OS locks."""
    with _STAGE_REGISTRY_LOCK:
        stage_root = Path(tempfile.mkdtemp(prefix=_STAGE_PREFIX, dir=result_dir))
        resolved = stage_root.resolve()
        owner_lock = FileLock(str(stage_root / ".owner.lock"))
        try:
            owner_lock.acquire(timeout=0)
        except BaseException:
            shutil.rmtree(stage_root, ignore_errors=True)
            raise
        _ACTIVE_STAGE_DIRS.add(resolved)

    try:
        yield stage_root
    finally:
        with _STAGE_REGISTRY_LOCK:
            _ACTIVE_STAGE_DIRS.discard(resolved)
            try:
                owner_lock.release()
            except OSError:
                pass


def _cleanup_stage_dir(
    stage_root: Path,
    staged_bp_dir: Path,
    final_bp_dir: Path,
    *,
    published: bool,
) -> None:
    """Remove stage artifacts while keeping unrecovered backups intact."""
    backup_dir = stage_root / "backup"
    if not published and backup_dir.exists() and not final_bp_dir.exists():
        # Double failure: preserve backup until a future recovery succeeds.
        shutil.rmtree(staged_bp_dir, ignore_errors=True)
        return
    shutil.rmtree(stage_root, ignore_errors=True)


def _recover_and_prune_staging(result_dir: Path, final_bp_dir: Path) -> None:
    """Restore any interrupted backup if target is absent and prune stale stage dirs."""
    if not result_dir.exists():
        return
    for entry in list(result_dir.iterdir()):
        if not (entry.is_dir() and entry.name.startswith(_STAGE_PREFIX)):
            continue
        if _is_stage_active(entry):
            continue
        backup_dir = entry / "backup"
        if backup_dir.is_dir() and not final_bp_dir.exists():
            backup_dir.rename(final_bp_dir)
        if backup_dir.exists() and not final_bp_dir.exists():
            continue
        shutil.rmtree(entry, ignore_errors=True)


def _publish_staged_results(
    staged_bp_dir: Path,
    final_bp_dir: Path,
    stage_root: Path,
) -> None:
    """Atomically swap staged outputs into place, rolling back on rename failure."""
    backup_dir: Path | None = None
    if final_bp_dir.exists():
        backup_dir = stage_root / "backup"
        final_bp_dir.rename(backup_dir)

    try:
        staged_bp_dir.rename(final_bp_dir)
    except BaseException as publish_exc:
        if backup_dir is not None and backup_dir.exists() and not final_bp_dir.exists():
            try:
                backup_dir.rename(final_bp_dir)
            except BaseException as rollback_exc:
                raise rollback_exc from publish_exc
        raise


@register_analyzer
class BitPlanesAnalyzer(BaseAnalyzer):
    """Decompose an uploaded image into 32 bit planes, RGB LSB, and 4 colour remaps."""

    name = "bitplanes"
    label = "Bit-Plane Decomposition"
    supported_mimes = frozenset({"image/*"})
    needs_password = False
    deep_only = False
    # Sized above worst-case 100 MP high-entropy RGBA (~40-48s) within 300s job limit.
    timeout = 90.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            info = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to inspect uploaded image file",
            )

        if not S_ISREG(info.st_mode):
            return AnalyzerResult(
                status="error",
                summary="Uploaded path is not a regular file",
            )

        max_workers = max(1, min(8, os.cpu_count() or 4))

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(ctx.file_path) as img:
                    frames = int(getattr(img, "n_frames", 1))
                    rgba, source_mode, sixteen_bit_info = normalize_to_rgba(
                        img, max_pixels=MAX_IMAGE_PIXELS
                    )
        except ImagePixelLimitError as exc:
            return AnalyzerResult(status="error", summary=str(exc))
        except Image.DecompressionBombError:
            return AnalyzerResult(
                status="error",
                summary=f"Image exceeds safe pixel limit ({MAX_IMAGE_PIXELS:,} pixels)",
            )
        except (UnidentifiedImageError, ValueError, OSError) as exc:
            return AnalyzerResult(
                status="error",
                summary=f"Unable to decode image for bit-plane decomposition ({type(exc).__name__})",
            )

        height, width, _ = rgba.shape
        pixels = width * height
        ctx.result_dir.mkdir(parents=True, exist_ok=True)
        final_bp_dir = ctx.result_dir / "bitplanes"
        with _serialize_result_dir(ctx.result_dir):
            _recover_and_prune_staging(ctx.result_dir, final_bp_dir)
            published = False
            stage_root: Path | None = None
            try:
                with _active_staging_dir(ctx.result_dir) as stage_root:
                    staged_bp_dir = stage_root / "bitplanes"
                    full_paths, ones_ratio, full_bytes = _write_view_set(
                        rgba,
                        staged_bp_dir,
                        "bitplanes",
                        max_workers=max_workers,
                        compress_level=_DEFAULT_COMPRESS_LEVEL,
                    )

                    preview_paths: dict[str, str] = {}
                    preview_dims: tuple[int, int] | None = None
                    preview_bytes = 0
                    if max(width, height) > PREVIEW_DIMENSION_THRESHOLD:
                        sub_rgba, preview_dims = _subsample_rgba(
                            rgba, max_side=PREVIEW_MAX_SIDE
                        )
                        try:
                            preview_paths, _, preview_bytes = _write_view_set(
                                sub_rgba,
                                staged_bp_dir / "previews",
                                "bitplanes/previews",
                                max_workers=max_workers,
                                compress_level=_DEFAULT_COMPRESS_LEVEL,
                            )
                        finally:
                            del sub_rgba

                    _publish_staged_results(staged_bp_dir, final_bp_dir, stage_root)
                    published = True
            finally:
                if stage_root is not None:
                    _cleanup_stage_dir(
                        stage_root,
                        stage_root / "bitplanes",
                        final_bp_dir,
                        published=published,
                    )
                del rgba
                if pixels > PREVIEW_DIMENSION_THRESHOLD * PREVIEW_DIMENSION_THRESHOLD:
                    gc.collect()

        total_bytes = full_bytes + preview_bytes
        ordered_full = list(full_paths.values())
        ordered_previews = list(preview_paths.values())
        all_files = ordered_full + ordered_previews

        views_meta = {
            key: {
                "full": full_path,
                "preview": preview_paths.get(key, full_path),
            }
            for key, full_path in full_paths.items()
        }

        if preview_dims is not None:
            summary = (
                f"Generated 37 full-res bit-plane PNGs ({width}x{height} {source_mode}) "
                f"and 37 previews ({preview_dims[0]}x{preview_dims[1]})"
            )
        else:
            summary = f"Generated 37 bit-plane PNGs ({width}x{height} {source_mode})"

        output = _format_output(
            ctx.file_path.name,
            width,
            height,
            source_mode,
            ones_ratio,
            total_bytes,
            preview_dims,
            sixteen_bit_info,
        )

        meta: dict[str, Any] = {
            "width": width,
            "height": height,
            "pixels": pixels,
            "source_mode": source_mode,
            "frames": frames,
            "previews_downscaled": preview_dims is not None,
            "preview_dimensions": (
                {"width": preview_dims[0], "height": preview_dims[1]}
                if preview_dims is not None
                else None
            ),
            "full_res_files": ordered_full,
            "preview_files": ordered_previews,
            "views": views_meta,
            "plane_ones_ratio": ones_ratio,
            "sixteen_bit": sixteen_bit_info,
            "total_output_bytes": total_bytes,
        }

        return AnalyzerResult(
            status="nothing",
            summary=summary,
            output=output,
            files=all_files,
            meta=meta,
        )
