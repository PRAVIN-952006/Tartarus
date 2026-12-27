"""Tests for Bit-Plane Decomposition Engine (#161)."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
import tracemalloc
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app.analyzers import (
    AnalyzerContext,
    AnalyzerResult,
    get_default_registry,
    run_analyzer,
)
from app.analyzers.bitplanes import (
    MAX_IMAGE_PIXELS,
    PREVIEW_MAX_SIDE,
    BitPlanesAnalyzer,
    ImagePixelLimitError,
    _recover_and_prune_staging,
    _subsample_rgba,
    decompose,
    normalize_to_rgba,
    validate_image_dimensions,
)


def _make_ctx(file_path: Path, tmp_path: Path, mime: str = "image/png") -> AnalyzerContext:
    res_dir = tmp_path / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    return AnalyzerContext(
        file_path=file_path,
        result_dir=res_dir,
        mime=mime,
        submission_id="sub-161",
    )


def _build_raw_png(
    width: int,
    height: int,
    bit_depth: int,
    color_type: int,
    rows: list[bytes],
    *,
    trns: bytes | None = None,
) -> bytes:
    """Build a valid raw PNG byte stream with optional tRNS chunk."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if trns is not None:
        parts.append(_chunk(b"tRNS", trns))
    parts.append(_chunk(b"IDAT", zlib.compress(raw)))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def test_bitplanes_registered_and_mime_support() -> None:
    registry = get_default_registry()
    assert "bitplanes" in registry
    analyzer = registry.get("bitplanes")
    assert isinstance(analyzer, BitPlanesAnalyzer)
    assert analyzer.supports_mime("image/png")
    assert analyzer.supports_mime("image/bmp")
    assert analyzer.supports_mime("image/gif")
    assert analyzer.supports_mime("image/tiff")
    assert analyzer.supports_mime("image/webp")
    assert not analyzer.supports_mime("application/pdf")


def test_synthetic_bit_planes_and_rgb_lsb_exact_match(tmp_path: Path) -> None:
    # Deterministic 16x16 RGBA image with distinct patterns across all 4 channels and 8 bits.
    height, width = 16, 16
    ys, xs = np.indices((height, width))
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[:, :, 0] = ((xs * 17 + ys * 3) & 0xFF).astype(np.uint8)
    rgba[:, :, 1] = ((ys * 19 + xs * 5) ^ 0xA5).astype(np.uint8)
    rgba[:, :, 2] = (((xs ^ ys) * 13) & 0xFF).astype(np.uint8)
    rgba[:, :, 3] = np.where((xs + ys) % 2 == 0, 0xFE, 0x7F).astype(np.uint8)

    src_path = tmp_path / "synthetic.png"
    Image.fromarray(rgba, mode="RGBA").save(src_path)

    # Verify plain core decompose() matches expected bits pixel-for-pixel.
    with Image.open(src_path) as img:
        decomp = decompose(img)
    assert len(decomp.all_views()) == 37

    ctx = _make_ctx(src_path, tmp_path)
    result = BitPlanesAnalyzer().run(ctx)
    assert result.status == "nothing"
    assert len(result.files) == 37
    assert len(result.meta["full_res_files"]) == 37
    assert result.meta["preview_files"] == []
    assert result.meta["previews_downscaled"] is False

    for ch_idx, ch_name in enumerate(("r", "g", "b", "a")):
        expected_channel = rgba[:, :, ch_idx]
        for bit in range(8):
            expected_bits = ((expected_channel >> bit) & 1) * 255
            # Check in-memory decompose() output
            mem_plane = np.asarray(decomp.planes[f"{ch_name}_bit_{bit}"].convert("L"))
            np.testing.assert_array_equal(mem_plane, expected_bits)

            # Check saved PNG output
            disk_path = ctx.result_dir / "bitplanes" / f"{ch_name}_bit_{bit}.png"
            assert disk_path.is_file()
            with Image.open(disk_path) as plane_img:
                assert plane_img.mode == "1"
                disk_arr = np.asarray(plane_img.convert("L"))
            np.testing.assert_array_equal(disk_arr, expected_bits)

    expected_lsb = np.stack(
        [((rgba[:, :, c] & 1) * 255).astype(np.uint8) for c in range(3)],
        axis=-1,
    )
    with Image.open(ctx.result_dir / "bitplanes" / "rgb_lsb.png") as lsb_img:
        assert lsb_img.mode == "RGB"
        np.testing.assert_array_equal(np.asarray(lsb_img), expected_lsb)

    tool_res = result.to_tool_result(submission_id="sub-161", tool="bitplanes", duration_ms=12)
    assert tool_res.status == "ok"
    assert len(tool_res.files) == 37


def test_all_four_remaps_preserve_24bit_rgb_distinctness(tmp_path: Path) -> None:
    # Colours that all collide under naive 8-bit `(R&7)<<5 | (G&7)<<2 | (B&3)` indexing,
    # plus single-LSB variations.
    colours = [
        (0, 0, 0),
        (8, 0, 0),
        (0, 8, 0),
        (0, 0, 4),
        (248, 0, 0),
        (0, 248, 0),
        (0, 0, 252),
        (248, 248, 252),
        (100, 100, 100),
        (101, 100, 100),
    ]
    arr = np.zeros((1, len(colours), 4), dtype=np.uint8)
    for idx, (r, g, b) in enumerate(colours):
        arr[0, idx] = (r, g, b, 255)

    img_path = tmp_path / "collisions.png"
    Image.fromarray(arr, mode="RGBA").save(img_path)

    ctx = _make_ctx(img_path, tmp_path)
    result = BitPlanesAnalyzer().run(ctx)
    assert result.status == "nothing"

    for remap_idx in range(4):
        with Image.open(ctx.result_dir / "bitplanes" / f"remap_{remap_idx}.png") as remap_img:
            pixels = [tuple(int(v) for v in px) for px in np.asarray(remap_img)[0]]
        assert len(set(pixels)) == len(colours), (
            f"remap_{remap_idx} collided distinct 24-bit RGB colours"
        )

    # Verify determinism across repeated runs.
    ctx2 = _make_ctx(img_path, tmp_path / "second")
    BitPlanesAnalyzer().run(ctx2)
    for remap_idx in range(4):
        with (
            Image.open(ctx.result_dir / "bitplanes" / f"remap_{remap_idx}.png") as im1,
            Image.open(ctx2.result_dir / "bitplanes" / f"remap_{remap_idx}.png") as im2,
        ):
            np.testing.assert_array_equal(np.asarray(im1), np.asarray(im2))


def test_16bit_grayscale_png_trns_compared_before_downshift(tmp_path: Path) -> None:
    # 0x0100 == 256 (matches tRNS -> transparent), 0x0101 == 257 (same high byte 0x01 -> opaque!)
    samples = [0x0100, 0x0101, 0x8000, 0xFF00]
    row = struct.pack(">4H", *samples)
    png_bytes = _build_raw_png(4, 1, 16, 0, [row], trns=struct.pack(">H", 0x0100))

    p16 = tmp_path / "gray16_trns.png"
    p16.write_bytes(png_bytes)

    ctx = _make_ctx(p16, tmp_path)
    result = BitPlanesAnalyzer().run(ctx)
    assert result.status == "nothing"
    assert result.meta["sixteen_bit"]["has_trns"] is True
    assert 0 in result.meta["sixteen_bit"]["low_byte_active_bits"]

    # Pixel 0 must be transparent (alpha=0), pixel 1..3 must be opaque (alpha=255).
    with Image.open(ctx.result_dir / "bitplanes" / "a_bit_7.png") as alpha_msb:
        a_vals = list(np.asarray(alpha_msb.convert("L"))[0])
    assert a_vals == [0, 255, 255, 255]

    # High-byte intensity must be downshifted properly (>> 8), not clamped at 255.
    with Image.open(ctx.result_dir / "bitplanes" / "r_bit_7.png") as r_msb:
        r_msb_vals = list(np.asarray(r_msb.convert("L"))[0])
    # High bytes: 0x01 (b7=0), 0x01 (b7=0), 0x80 (b7=1), 0xFF (b7=1)
    assert r_msb_vals == [0, 0, 255, 255]


def test_palette_and_trns_modes_preserve_transparency(tmp_path: Path) -> None:
    # Palette (P) mode PNG with tRNS index 0 transparent, index 1 opaque red.
    pal_img = Image.new("P", (2, 1))
    pal_img.putpalette([10, 20, 30, 200, 40, 80] + [0] * 762)
    pal_img.putdata([0, 1])
    pal_path = tmp_path / "palette.png"
    pal_img.save(pal_path, format="PNG", transparency=0)

    res_p = BitPlanesAnalyzer().run(_make_ctx(pal_path, tmp_path / "p_out"))
    assert res_p.meta["source_mode"] == "P"
    with Image.open(tmp_path / "p_out" / "results" / "bitplanes" / "a_bit_0.png") as a0:
        assert list(np.asarray(a0.convert("L"))[0]) == [0, 255]

    # 8-bit Grayscale (L) with tRNS=42
    l_bytes = _build_raw_png(2, 1, 8, 0, [bytes([42, 43])], trns=struct.pack(">H", 42))
    l_path = tmp_path / "gray8_trns.png"
    l_path.write_bytes(l_bytes)
    res_l = BitPlanesAnalyzer().run(_make_ctx(l_path, tmp_path / "l_out"))
    assert res_l.meta["source_mode"] == "L"
    with Image.open(tmp_path / "l_out" / "results" / "bitplanes" / "a_bit_0.png") as a0_l:
        assert list(np.asarray(a0_l.convert("L"))[0]) == [0, 255]

    # RGB with tRNS=(10, 20, 30) transparent, (10, 20, 31) opaque
    rgb_bytes = _build_raw_png(
        2, 1, 8, 2, [bytes([10, 20, 30, 10, 20, 31])], trns=struct.pack(">HHH", 10, 20, 30)
    )
    rgb_path = tmp_path / "rgb_trns.png"
    rgb_path.write_bytes(rgb_bytes)
    res_rgb = BitPlanesAnalyzer().run(_make_ctx(rgb_path, tmp_path / "rgb_out"))
    assert res_rgb.meta["source_mode"] == "RGB"
    with Image.open(tmp_path / "rgb_out" / "results" / "bitplanes" / "a_bit_0.png") as a0_rgb:
        assert list(np.asarray(a0_rgb.convert("L"))[0]) == [0, 255]

    # 1-bit monochrome & CMYK TIFF/JPEG modes convert cleanly to 37 PNGs
    mono = Image.new("1", (4, 2), 1)
    mono_path = tmp_path / "mono.png"
    mono.save(mono_path)
    assert len(BitPlanesAnalyzer().run(_make_ctx(mono_path, tmp_path / "mono_out")).files) == 37

    cmyk = Image.new("CMYK", (4, 2), (0, 255, 255, 0))
    cmyk_path = tmp_path / "cmyk.tiff"
    cmyk.save(cmyk_path)
    assert len(BitPlanesAnalyzer().run(_make_ctx(cmyk_path, tmp_path / "cmyk_out"), ).files) == 37


def test_oversized_image_rejected_before_load_is_called(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Valid 1x1 PNG file on disk, wrapped so header reports > MAX_IMAGE_PIXELS before load().
    small_path = tmp_path / "small.png"
    Image.new("RGB", (1, 1), (12, 34, 56)).save(small_path)

    load_called = False
    orig_load = Image.Image.load

    def spy_load(self: Image.Image) -> object:
        nonlocal load_called
        load_called = True
        return orig_load(self)

    monkeypatch.setattr(Image.Image, "load", spy_load)

    with Image.open(small_path) as img:
        img._size = (12000, 10000)  # 120 MP > MAX_IMAGE_PIXELS
        with pytest.raises(ImagePixelLimitError):
            normalize_to_rgba(img, max_pixels=MAX_IMAGE_PIXELS)

    assert load_called is False

    # Also test validate_image_dimensions rejects empty dimensions cleanly.
    with Image.open(small_path) as img:
        img._size = (0, 10)
        with pytest.raises(ValueError):
            validate_image_dimensions(img)


def test_large_image_generates_downscaled_previews_and_full_res_via_registry(
    tmp_path: Path,
) -> None:
    # Width > 4096 triggers preview generation while preserving full-res 4100x32 outputs.
    arr = np.zeros((32, 4100, 3), dtype=np.uint8)
    arr[:, :2050, 0] = 0x01  # Red LSB set on left half
    large_path = tmp_path / "wide_4100x32.png"
    Image.fromarray(arr, mode="RGB").save(large_path, compress_level=1)

    analyzer = get_default_registry().get("bitplanes")
    ctx = _make_ctx(large_path, tmp_path)
    result = run_analyzer(analyzer, ctx)

    assert result.status == "nothing"
    assert result.meta["previews_downscaled"] is True
    assert result.meta["preview_dimensions"] == {"width": PREVIEW_MAX_SIDE, "height": 8}
    assert len(result.meta["full_res_files"]) == 37
    assert len(result.meta["preview_files"]) == 37
    assert len(result.files) == 74

    # Full resolution PNG remains 4100x32; preview PNG is downscaled to 1024x8.
    with Image.open(ctx.result_dir / "bitplanes" / "r_bit_0.png") as full_im:
        assert full_im.size == (4100, 32)
    with Image.open(ctx.result_dir / "bitplanes" / "previews" / "r_bit_0.png") as prev_im:
        assert prev_im.size == (PREVIEW_MAX_SIDE, 8)

    tool_res = result.to_tool_result(submission_id="sub-161", tool="bitplanes", duration_ms=100)
    assert tool_res.status == "ok"
    assert len(tool_res.files) == 74
    for rel in tool_res.files:
        assert (ctx.result_dir / rel).is_file()


def test_bounded_worker_concurrency_and_error_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analyzers import bitplanes as bp_mod

    active = 0
    peak = 0
    lock = threading.Lock()
    orig_stream = bp_mod._stream_bitplane_png

    def wrapped_stream(*args: object, **kwargs: object) -> tuple[int, float]:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.01)
            return orig_stream(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(bp_mod, "_stream_bitplane_png", wrapped_stream)
    rgba = np.zeros((16, 16, 4), dtype=np.uint8)
    bp_mod._write_view_set(rgba, tmp_path / "bp", "bitplanes", max_workers=3)
    assert peak <= 3

    # Non-image input returns status="error" cleanly.
    bad = tmp_path / "not_an_image.png"
    bad.write_bytes(b"definitely-not-a-png")
    err_res = BitPlanesAnalyzer().run(_make_ctx(bad, tmp_path / "bad_out"))
    assert err_res.status == "error"


def test_repo_bitplane_sample_end_to_end(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sample_dir = repo_root / "samples" / "bit-plane"
    samples = sorted(sample_dir.glob("*.png"))
    if not samples:
        pytest.skip("Repository bit-plane samples not found")

    lsb_only_red = False
    for idx, sample_path in enumerate(samples):
        ctx = _make_ctx(sample_path, tmp_path / f"s_{idx}")
        result = BitPlanesAnalyzer().run(ctx)
        assert result.status == "nothing"
        assert len(result.files) == 37
        if (
            result.meta["plane_ones_ratio"]["r_bit_0"] > 0.1
            and result.meta["plane_ones_ratio"]["g_bit_0"] == 0.0
            and result.meta["plane_ones_ratio"]["b_bit_0"] == 0.0
        ):
            lsb_only_red = True

    assert lsb_only_red is True


def test_subsample_rgba_direct_indexing_avoids_full_width_buffer() -> None:
    # Wide row (8192 px) -> direct rgba[ys[:, None], xs] allocates ~64x32x4 (~8 KiB),
    # never a 32 x 8192 x 4 (~1 MiB) full-width intermediate row slice.
    wide = np.zeros((4097, 8192, 4), dtype=np.uint8)
    wide[0, 0] = (11, 22, 33, 255)
    wide[-1, -1] = (44, 55, 66, 255)

    tracemalloc.start()
    sub, dims = _subsample_rgba(wide, max_side=64)
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert dims == (64, 32)
    assert sub.shape == (32, 64, 4)
    assert tuple(sub[0, 0]) == (11, 22, 33, 255)
    assert tuple(sub[-1, -1]) == (44, 55, 66, 255)
    assert peak_bytes < 256 * 1024


class _SimulatedTermError(BaseException):
    """Test-only BaseException mirroring SIGTERM analyzer cancellation."""


def test_atomic_staging_leaves_no_partial_files_on_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analyzers import bitplanes as bp_mod

    img_path = tmp_path / "small.png"
    Image.new("RGBA", (16, 16), (1, 2, 3, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    def abort_remap(*_args: object, **_kwargs: object) -> int:
        raise _SimulatedTermError("simulated SIGTERM timeout")

    monkeypatch.setattr(bp_mod, "_stream_remap_png", abort_remap)

    with pytest.raises(_SimulatedTermError):
        BitPlanesAnalyzer().run(ctx)

    # Neither partial PNGs nor leftover staging folders may exist in result_dir.
    assert not (ctx.result_dir / "bitplanes").exists()
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


def test_rollback_preserves_previous_results_when_rename_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_dir = tmp_path / "results" / "bitplanes"
    final_dir.mkdir(parents=True, exist_ok=True)
    prev_marker = final_dir / "previous_marker.txt"
    prev_marker.write_text("keep-existing-results", encoding="utf-8")
    prev_plane = final_dir / "r_bit_0.png"
    prev_plane.write_bytes(b"original-plane-bytes")

    img_path = tmp_path / "new.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    orig_rename = Path.rename

    def fail_staged_rename(self: Path, target: Path | str) -> Path:
        target_path = Path(target)
        # Allow moving existing -> backup AND rollback backup -> final, only fail staged -> final.
        if (
            self.name == "bitplanes"
            and self.parent.name.startswith(".bitplanes-stage-")
            and target_path == final_dir
        ):
            raise OSError("simulated rename failure")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_staged_rename)

    with pytest.raises(OSError, match="simulated rename failure"):
        BitPlanesAnalyzer().run(ctx)

    assert final_dir.is_dir()
    assert prev_marker.read_text(encoding="utf-8") == "keep-existing-results"
    assert prev_plane.read_bytes() == b"original-plane-bytes"
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


class _SlowTimeoutBitPlanesAnalyzer(BitPlanesAnalyzer):
    """Module-level test analyzer whose PNG streaming exceeds its short timeout."""

    name = "bitplanes_slow_test"
    timeout = 0.25

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        # Hold work inside staged dir long enough for run_analyzer() to terminate.
        from app.analyzers import bitplanes as bp_mod

        orig_stream = bp_mod._stream_remap_png

        def slow_stream(*args: object, **kwargs: object) -> int:
            stop_event = kwargs.get("stop_event")
            if isinstance(stop_event, threading.Event):
                stop_event.wait(2.0)
            else:
                time.sleep(2.0)
            return orig_stream(*args, **kwargs)  # type: ignore[arg-type]

        bp_mod._stream_remap_png = slow_stream
        try:
            return super().run(ctx)
        finally:
            bp_mod._stream_remap_png = orig_stream


def test_registry_timeout_preserves_previous_results_and_cleans_staging(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "sample.png"
    Image.new("RGBA", (16, 16), (12, 34, 56, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    # First produce valid previous results.
    first = BitPlanesAnalyzer().run(ctx)
    assert first.status == "nothing"
    sentinel = ctx.result_dir / "bitplanes" / "sentinel.txt"
    sentinel.write_text("prior-good-output", encoding="utf-8")

    # Actual registry timeout terminates child process mid-run.
    timed_out = run_analyzer(_SlowTimeoutBitPlanesAnalyzer(), ctx)
    assert timed_out.status == "timeout"
    assert sentinel.read_text(encoding="utf-8") == "prior-good-output"
    assert len(list((ctx.result_dir / "bitplanes").glob("*.png"))) == 37

    # On POSIX SIGTERM runs finally so stage dir is already gone; on Windows
    # TerminateProcess leaves stage dir behind, and the next run sweeps it cleanly.
    if os.name == "posix":
        assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []

    recovered = BitPlanesAnalyzer().run(ctx)
    assert recovered.status == "nothing"
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


def test_forcible_kill_preserves_previous_results_and_sweeps_on_next_run(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "sample.png"
    Image.new("RGBA", (32, 32), (20, 40, 60, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    first = BitPlanesAnalyzer().run(ctx)
    assert first.status == "nothing"
    sentinel = ctx.result_dir / "bitplanes" / "sentinel.txt"
    sentinel.write_text("survives-sigkill", encoding="utf-8")

    ready_flag = tmp_path / "child_writing.flag"
    child_code = "\n".join(
        [
            "import threading",
            "from pathlib import Path",
            "from app.analyzers import bitplanes as bp",
            "from app.analyzers.base import AnalyzerContext",
            "orig = bp._stream_remap_png",
            f"flag = Path({str(ready_flag)!r})",
            "def slow(*a, **kw):",
            "    flag.write_text('1')",
            "    threading.Event().wait(10)",
            "    return orig(*a, **kw)",
            "bp._stream_remap_png = slow",
            f"bp.BitPlanesAnalyzer().run(AnalyzerContext(file_path=Path({str(img_path)!r}), result_dir=Path({str(ctx.result_dir)!r}), mime='image/png'))",
        ]
    )
    proc = subprocess.Popen([sys.executable, "-c", child_code])
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not ready_flag.exists():
            time.sleep(0.02)
        assert ready_flag.exists(), "Child never entered staged PNG write"
        proc.kill()  # SIGKILL on POSIX / TerminateProcess on Windows (bypasses finally!)
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()

    # Previous results must stay untouched and no partial PNGs leak into bitplanes/.
    assert sentinel.read_text(encoding="utf-8") == "survives-sigkill"
    assert len(list((ctx.result_dir / "bitplanes").glob("*.png"))) == 37
    # Hard kill bypasses finally, leaving an orphaned hidden staging folder until next run.
    assert len(list(ctx.result_dir.glob(".bitplanes-stage-*"))) == 1

    # Next run cleans up the orphaned staging dir automatically.
    next_run = BitPlanesAnalyzer().run(ctx)
    assert next_run.status == "nothing"
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


def test_recovery_restores_backup_after_hard_kill(tmp_path: Path) -> None:
    result_dir = tmp_path / "results"
    result_dir.mkdir(parents=True, exist_ok=True)
    final_dir = result_dir / "bitplanes"

    # Simulate SIGKILL right after moving final -> backup, before staged -> final.
    orphan_stage = result_dir / ".bitplanes-stage-killed"
    (orphan_stage / "bitplanes").mkdir(parents=True)
    (orphan_stage / "bitplanes" / "partial.png").write_bytes(b"incomplete")
    (orphan_stage / "backup").mkdir(parents=True)
    (orphan_stage / "backup" / "preserved.txt").write_text("restored-after-sigkill", encoding="utf-8")

    _recover_and_prune_staging(result_dir, final_dir)

    assert (final_dir / "preserved.txt").read_text(encoding="utf-8") == "restored-after-sigkill"
    assert not (final_dir / "partial.png").exists()
    assert list(result_dir.glob(".bitplanes-stage-*")) == []


def test_double_rename_failure_preserves_backup_until_recovery_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_dir = tmp_path / "results" / "bitplanes"
    final_dir.mkdir(parents=True, exist_ok=True)
    prev_marker = final_dir / "previous_marker.txt"
    prev_marker.write_text("keep-across-double-failure", encoding="utf-8")
    prev_plane = final_dir / "r_bit_0.png"
    prev_plane.write_bytes(b"original-plane-bytes")

    img_path = tmp_path / "new.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    orig_rename = Path.rename

    def fail_publish_and_rollback(self: Path, target: Path | str) -> Path:
        target_path = Path(target)
        # Allow moving final -> backup, but fail BOTH staged -> final AND backup -> final.
        if (
            self.parent.name.startswith(".bitplanes-stage-")
            and target_path == final_dir
            and self.name in {"bitplanes", "backup"}
        ):
            raise OSError(f"simulated rename failure for {self.name}")
        return orig_rename(self, target)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "rename", fail_publish_and_rollback)
        with pytest.raises(OSError, match="simulated rename failure for backup"):
            BitPlanesAnalyzer().run(ctx)

        # Backup must stay intact even if an intermediate recovery call also fails.
        with pytest.raises(OSError, match="simulated rename failure for backup"):
            _recover_and_prune_staging(ctx.result_dir, final_dir)

        preserved_stages = list(ctx.result_dir.glob(".bitplanes-stage-*"))
        assert len(preserved_stages) == 1
        backup_dir = preserved_stages[0] / "backup"
        assert (backup_dir / "previous_marker.txt").read_text(encoding="utf-8") == (
            "keep-across-double-failure"
        )
        assert (backup_dir / "r_bit_0.png").read_bytes() == b"original-plane-bytes"
        assert not (preserved_stages[0] / "bitplanes").exists()
        assert not final_dir.exists()

    # Once the rename issue clears, recovery restores the preserved backup and cleans up.
    _recover_and_prune_staging(ctx.result_dir, final_dir)
    assert prev_marker.read_text(encoding="utf-8") == "keep-across-double-failure"
    assert prev_plane.read_bytes() == b"original-plane-bytes"
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


def test_concurrent_recovery_skips_active_stage_and_serializes_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analyzers import bitplanes as bp_mod

    img_path = tmp_path / "sample.png"
    Image.new("RGBA", (16, 16), (30, 60, 90, 255)).save(img_path)
    ctx = _make_ctx(img_path, tmp_path)

    # Plant an orphaned dead staging folder alongside an upcoming active run.
    dead_stage = ctx.result_dir / ".bitplanes-stage-dead-orphan"
    (dead_stage / "bitplanes").mkdir(parents=True)
    (dead_stage / "bitplanes" / "stale.png").write_bytes(b"stale")

    entered_stage = threading.Event()
    allow_finish = threading.Event()
    orig_stream = bp_mod._stream_remap_png

    def paused_stream(*args: object, **kwargs: object) -> int:
        if not entered_stage.is_set():
            entered_stage.set()
            assert allow_finish.wait(timeout=10.0), "Timed out waiting for recovery check"
        return orig_stream(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(bp_mod, "_stream_remap_png", paused_stream)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut1 = pool.submit(BitPlanesAnalyzer().run, ctx)
        try:
            assert entered_stage.wait(timeout=10.0)
            # Plant another dead orphan while worker 1 is active inside its own stage dir.
            orphan_during_active = ctx.result_dir / ".bitplanes-stage-orphan-midrun"
            (orphan_during_active / "bitplanes").mkdir(parents=True)
            (orphan_during_active / "bitplanes" / "orphan.png").write_bytes(b"orphan")

            # Direct + cross-process recovery must prune dead orphans without touching active stage.
            _recover_and_prune_staging(ctx.result_dir, ctx.result_dir / "bitplanes")
            backend_root = str(Path(__file__).resolve().parents[1])
            cross_cmd = (
                "from pathlib import Path; "
                "from app.analyzers.bitplanes import _recover_and_prune_staging; "
                f"_recover_and_prune_staging(Path({str(ctx.result_dir)!r}), "
                f"Path({str(ctx.result_dir / 'bitplanes')!r}))"
            )
            cross_proc = subprocess.run(
                [sys.executable, "-c", cross_cmd],
                env={**os.environ, "PYTHONPATH": backend_root},
                capture_output=True,
                text=True,
                timeout=10.0,
                check=True,
            )
            assert cross_proc.returncode == 0
            assert not dead_stage.exists()
            assert not orphan_during_active.exists()
            active_stages = list(ctx.result_dir.glob(".bitplanes-stage-*"))
            assert len(active_stages) == 1
            assert (active_stages[0] / ".owner.lock").exists()
        finally:
            allow_finish.set()
        run1_result = fut1.result(timeout=10.0)

    assert run1_result.status == "nothing"
    assert len(list((ctx.result_dir / "bitplanes").glob("*.png"))) == 37
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []

    # Now verify concurrent BitPlanesAnalyzer.run() calls on the same result_dir serialize cleanly.
    monkeypatch.undo()
    overlap_guard = threading.Lock()
    active_count = 0
    max_active = 0
    orig_write = bp_mod._write_view_set

    def tracked_write(*args: object, **kwargs: object) -> tuple[dict[str, str], dict[str, float], int]:
        nonlocal active_count, max_active
        with overlap_guard:
            active_count += 1
            max_active = max(max_active, active_count)
        try:
            time.sleep(0.05)
            return orig_write(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            with overlap_guard:
                active_count -= 1

    monkeypatch.setattr(bp_mod, "_write_view_set", tracked_write)
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(BitPlanesAnalyzer().run, ctx) for _ in range(3)]
        results = [f.result(timeout=15.0) for f in futs]

    assert len(results) == 3
    assert all(r.status == "nothing" for r in results)
    assert max_active == 1
    assert len(list((ctx.result_dir / "bitplanes").glob("*.png"))) == 37
    assert list(ctx.result_dir.glob(".bitplanes-stage-*")) == []


def test_streaming_and_in_memory_match_reference_across_strips_and_odd_width(
    tmp_path: Path,
) -> None:
    from app.analyzers.bitplanes import REMAP_SEEDS, _build_remap_tables

    # Odd width (not a multiple of 8) and height spanning multiple strips (> _STRIP_ROWS).
    width, height = 37, 600
    rng = np.random.default_rng(2026)
    rgba = rng.integers(0, 256, size=(height, width, 4), dtype=np.uint8)

    rgba_path = tmp_path / "multistrip_rgba.png"
    Image.fromarray(rgba, mode="RGBA").save(rgba_path, compress_level=1)

    with Image.open(rgba_path) as img:
        decomp = decompose(img)

    ctx = _make_ctx(rgba_path, tmp_path / "rgba_run")
    res = BitPlanesAnalyzer().run(ctx)
    assert res.status == "nothing"
    assert len(res.files) == 37

    # Verify all 32 bit planes against direct bit shifts.
    for ch_idx, ch_name in enumerate(("r", "g", "b", "a")):
        ch = rgba[:, :, ch_idx]
        for bit in range(8):
            expected = (((ch >> bit) & 1) * 255).astype(np.uint8)
            mem_arr = np.asarray(decomp.planes[f"{ch_name}_bit_{bit}"].convert("L"))
            np.testing.assert_array_equal(mem_arr, expected)
            with Image.open(ctx.result_dir / "bitplanes" / f"{ch_name}_bit_{bit}.png") as im:
                np.testing.assert_array_equal(np.asarray(im.convert("L")), expected)

    # Verify rgb_lsb.
    expected_lsb = ((rgba[:, :, :3] & 1) * np.uint8(255)).astype(np.uint8)
    np.testing.assert_array_equal(np.asarray(decomp.rgb_lsb), expected_lsb)
    with Image.open(ctx.result_dir / "bitplanes" / "rgb_lsb.png") as lsb_im:
        np.testing.assert_array_equal(np.asarray(lsb_im), expected_lsb)

    # Verify all 4 remaps against the reference bijective formula.
    for idx, seed in enumerate(REMAP_SEEDS):
        tables = _build_remap_tables(seed, idx)
        p0, p1, p2 = tables.channel_perm
        l0, l1, l2 = tables.luts
        o0 = l0[rgba[:, :, p0]]
        o1 = l1[rgba[:, :, p1] ^ tables.mix01[o0]]
        o2 = l2[rgba[:, :, p2] ^ tables.mix02[o0] ^ tables.mix12[o1]]
        expected_remap = np.stack((o0, o1, o2), axis=-1)

        np.testing.assert_array_equal(np.asarray(decomp.remaps[f"remap_{idx}"]), expected_remap)
        with Image.open(ctx.result_dir / "bitplanes" / f"remap_{idx}.png") as rm_im:
            np.testing.assert_array_equal(np.asarray(rm_im), expected_remap)

    # Also verify strip-based RGB (no alpha) normalization preserves all channels and alpha=255.
    rgb_path = tmp_path / "multistrip_rgb.png"
    Image.fromarray(rgba[:, :, :3], mode="RGB").save(rgb_path, compress_level=1)
    with Image.open(rgb_path) as rgb_img:
        norm_rgba, src_mode, _ = normalize_to_rgba(rgb_img)
    assert src_mode == "RGB"
    np.testing.assert_array_equal(norm_rgba[:, :, :3], rgba[:, :, :3])
    assert int(norm_rgba[:, :, 3].min()) == 255


def test_worker_scratch_reuses_buffers_across_strips_and_views() -> None:
    from app.analyzers.bitplanes import _WorkerScratch

    scratch = _WorkerScratch(width=53, max_strip_h=64)

    w_full = scratch.plane_work(64)
    w_tail = scratch.plane_work(19)
    assert np.shares_memory(w_full, w_tail)
    assert w_tail.shape == (19, 53)

    s0_a, s1_a = scratch.remap_pair(64)
    s0_b, s1_b = scratch.remap_pair(19)
    assert np.shares_memory(s0_a, w_full)
    assert np.shares_memory(s0_a, s0_b)
    assert np.shares_memory(s1_a, s1_b)

    bf_a = scratch.bit_filtered(64)
    bf_b = scratch.bit_filtered(19)
    assert np.shares_memory(bf_a, bf_b)
    assert bf_a.shape == (64, (53 + 7) // 8 + 1)
    assert int(bf_a[:, 0].max()) == 0

    rf_a, rv_a = scratch.rgb_filtered(64)
    rf_b, rv_b = scratch.rgb_filtered(19)
    assert np.shares_memory(rf_a, rf_b)
    assert np.shares_memory(rf_a, rv_a)
    assert np.shares_memory(rf_b, rv_b)
    assert rv_a.shape == (64, 53, 3)
    assert int(rf_a[:, 0].max()) == 0

    # Writing through the 3D view lands directly in filtered[:, 1:] with filter byte intact.
    rv_b[0, 0] = (11, 22, 33)
    assert int(rf_b[0, 0]) == 0
    assert list(rf_b[0, 1:4]) == [11, 22, 33]


def test_streaming_png_multi_idat_chunks_and_exact_byte_count(tmp_path: Path) -> None:
    from app.analyzers.bitplanes import (
        _IDAT_CHUNK_LIMIT,
        _build_remap_tables,
        _stream_remap_png,
    )

    # Incompressible random 300x300 RGB produces > 200 KiB of IDAT -> multiple 64 KiB chunks.
    rng = np.random.default_rng(99)
    rgba = rng.integers(0, 256, size=(300, 300, 4), dtype=np.uint8)
    tables = _build_remap_tables(101, 0)
    out_path = tmp_path / "multi_idat.png"

    bytes_written = _stream_remap_png(rgba, tables, out_path, compress_level=1)
    raw = out_path.read_bytes()
    assert bytes_written == len(raw)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"

    # Parse all PNG chunks and verify IDAT size cap and CRC-32 checksums.
    pos = 8
    idat_sizes: list[int] = []
    chunk_types: list[bytes] = []
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        data = raw[pos + 8 : pos + 8 + length]
        expected_crc = struct.unpack(">I", raw[pos + 8 + length : pos + 12 + length])[0]
        actual_crc = zlib.crc32(data, zlib.crc32(ctype)) & 0xFFFFFFFF
        assert actual_crc == expected_crc
        chunk_types.append(ctype)
        if ctype == b"IDAT":
            idat_sizes.append(length)
        pos += 12 + length

    assert chunk_types[0] == b"IHDR"
    assert chunk_types[-1] == b"IEND"
    assert len(idat_sizes) >= 2
    assert all(sz <= _IDAT_CHUNK_LIMIT for sz in idat_sizes)

    with Image.open(out_path) as decoded:
        assert decoded.size == (300, 300)
        assert decoded.mode == "RGB"
        assert np.asarray(decoded).shape == (300, 300, 3)

