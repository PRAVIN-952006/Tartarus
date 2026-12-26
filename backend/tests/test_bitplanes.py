"""Clean-room test suite for the streaming bit-plane decomposition engine."""

from __future__ import annotations

import multiprocessing
import os
import signal
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app.analyzers.base import AnalyzerContext
from app.analyzers.bitplanes import (
    BIT_DEPTH,
    CHANNEL_ORDER,
    DEFAULT_PALETTE_SEEDS,
    BitPlanesAnalyzer,
    FeistelColorCipher,
    PixelBudgetExceededError,
    StagingWorkspace,
    decompose,
    downscale_nearest,
    load_rgba_array,
)
from app.analyzers.registry import AnalyzerRegistry, run_analyzer


def _ctx(file_path: Path, result_dir: Path, mime: str = "image/png") -> AnalyzerContext:
    return AnalyzerContext(file_path=file_path, result_dir=result_dir, mime=mime)


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(payload, zlib.crc32(tag)) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _write_16bit_gray_png_with_trns(
    dest: Path, pixels: np.ndarray, *, trns_value: int | None
) -> None:
    """Build a valid 16-bit big-endian grayscale PNG with optional tRNS chunk."""
    height, width = pixels.shape
    raw_rows = bytearray()
    for row in pixels:
        raw_rows.append(0)  # filter type 0
        raw_rows.extend(row.astype(">u2").tobytes())

    chunks = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 16, 0, 0, 0, 0)),
    ]
    if trns_value is not None:
        chunks.append(_png_chunk(b"tRNS", struct.pack(">H", trns_value)))
    chunks.append(_png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), level=1)))
    chunks.append(_png_chunk(b"IEND", b""))
    dest.write_bytes(b"".join(chunks))


def _sigkill_worker(image_path: str, result_dir: str) -> None:
    """Top-level multiprocessing target for the real SIGKILL crash test."""
    BitPlanesAnalyzer().run(
        AnalyzerContext(
            file_path=Path(image_path),
            result_dir=Path(result_dir),
            mime="image/png",
        )
    )


def test_registry_discovers_bitplanes_and_filters_mimes(tmp_path: Path) -> None:
    registry = AnalyzerRegistry.discover()
    assert "bitplanes" in registry
    plugin = registry.get("bitplanes")
    assert isinstance(plugin, BitPlanesAnalyzer)

    dummy = tmp_path / "sample.png"
    dummy.write_bytes(b"")

    for mime in ("image/png", "image/jpeg", "image/bmp", "image/webp"):
        assert plugin.skip_reason(_ctx(dummy, tmp_path / "out", mime=mime)) is None

    for mime in ("text/plain", "application/pdf", "audio/wav"):
        assert plugin.skip_reason(_ctx(dummy, tmp_path / "out", mime=mime)) is not None


def test_synthetic_bitplanes_and_rgb_lsb_match_exact_bits() -> None:
    # 4x4 RGBA image where every channel encodes a distinct known bit pattern.
    arr = np.zeros((4, 4, 4), dtype=np.uint8)
    for y in range(4):
        for x in range(4):
            arr[y, x, 0] = (1 << ((x + y) % 8))  # single rotating 1-bit in R
            arr[y, x, 1] = 0xAA if (x % 2 == 0) else 0x55  # alternating bits in G
            arr[y, x, 2] = 0xFF if y < 2 else 0x00  # top half all-1s in B
            arr[y, x, 3] = 0xFE if (x == y) else 0xFF  # diagonal bit-0 cleared in A

    bundle = decompose(Image.fromarray(arr, mode="RGBA"))
    assert len(bundle.planes) == 32
    assert len(bundle.remaps) == 4
    assert len(bundle.all_views()) == 37
    assert bundle.previews is None

    for ch_idx, ch_name in enumerate(CHANNEL_ORDER):
        for bit in range(BIT_DEPTH):
            key = f"{ch_name}_bit_{bit}"
            got = (np.asarray(bundle.planes[key], dtype=np.uint8) != 0).astype(np.uint8)
            expected = ((arr[:, :, ch_idx] >> bit) & 1).astype(np.uint8)
            np.testing.assert_array_equal(got, expected, err_msg=f"Mismatch in {key}")
            assert bundle.bit1_density[key] == pytest.approx(float(expected.mean()))

    expected_lsb = (arr[:, :, :3] & np.uint8(1)) * np.uint8(255)
    np.testing.assert_array_equal(np.asarray(bundle.rgb_lsb, dtype=np.uint8), expected_lsb)


def test_feistel_color_cipher_is_bijective_invertible_and_deterministic() -> None:
    rng = np.random.default_rng(2026)
    sample = rng.integers(0, 256, size=(64, 64, 3), dtype=np.uint8)

    # Adjacent colours differing by only 1 bit in R, G, or B LSB.
    adjacent = np.array(
        [[[120, 120, 120], [120, 120, 121], [120, 121, 120], [121, 120, 120]]],
        dtype=np.uint8,
    )

    for seed in DEFAULT_PALETTE_SEEDS:
        cipher = FeistelColorCipher(seed)
        mapped = cipher.apply_rgb(sample)
        mapped_again = FeistelColorCipher(seed).apply_rgb(sample)
        np.testing.assert_array_equal(mapped, mapped_again)

        # Exact mathematical inverse proves bijection on 24-bit RGB space.
        restored = cipher.invert_rgb(mapped)
        np.testing.assert_array_equal(restored, sample)

        # LSB-adjacent colours must map to 4 strictly distinct outputs.
        adj_out = cipher.apply_rgb(adjacent).reshape(-1, 3)
        unique_colors = {tuple(int(v) for v in row) for row in adj_out}
        assert len(unique_colors) == 4


def test_handles_palette_grayscale_mono_cmyk_and_rgb_trns(tmp_path: Path) -> None:
    # 1. Palette (P) with tRNS index 0 transparent
    pal_img = Image.new("P", (8, 8))
    pal_img.putpalette([10, 20, 30, 200, 150, 100] + [0] * (768 - 6))
    pal_img.putdata([0 if i < 32 else 1 for i in range(64)])
    pal_path = tmp_path / "palette_trns.png"
    pal_img.save(pal_path, transparency=0)
    with Image.open(pal_path) as opened:
        norm = load_rgba_array(opened)
        assert norm.source_mode == "P"
        assert norm.rgba[:4, :, 3].max() == 0
        assert norm.rgba[4:, :, 3].min() == 255

    # 2. RGB with tRNS transparent colour key
    rgb_img = Image.new("RGB", (6, 6), (40, 80, 120))
    rgb_img.putpixel((0, 0), (1, 2, 3))
    rgb_path = tmp_path / "rgb_trns.png"
    rgb_img.save(rgb_path, transparency=(1, 2, 3))
    with Image.open(rgb_path) as opened:
        norm = load_rgba_array(opened)
        assert norm.rgba[0, 0, 3] == 0
        assert norm.rgba[1, 1, 3] == 255

    # 3. L, LA, 1-bit monochrome, and CMYK modes
    for mode in ("L", "LA", "1", "CMYK"):
        img = Image.new(mode, (12, 10))
        bundle = decompose(img)
        assert bundle.source_mode == mode
        assert len(bundle.planes) == 32
        assert bundle.rgb_lsb.size == (12, 10)


def test_sixteen_bit_grayscale_evaluates_trns_before_shift_and_saves_low_lsb(
    tmp_path: Path,
) -> None:
    # Two pixels share high byte 0x12 (0x1200 and 0x1201), but only 0x1200 is tRNS.
    # Low byte bit-0 alternates so raw16_bit_0 must be preserved.
    pixels = np.array(
        [
            [0x1200, 0x1201, 0x8000, 0x8001],
            [0x1201, 0x1200, 0x8001, 0x8000],
        ],
        dtype=np.uint16,
    )
    png_path = tmp_path / "gray16_trns.png"
    _write_16bit_gray_png_with_trns(png_path, pixels, trns_value=0x1200)

    res = BitPlanesAnalyzer().run(_ctx(png_path, tmp_path / "out"))
    assert res.status == "found"
    assert "bitplanes/raw16_bit_0.png" in res.files
    assert res.meta["sixteen_bit"]["has_trns"] is True
    assert 0 in res.meta["sixteen_bit"]["low_byte_active_bits"]

    # Alpha plane bit 7 must be 0 ONLY where raw16 == 0x1200, NOT where raw16 == 0x1201.
    with Image.open(tmp_path / "out" / "bitplanes" / "a_bit_7.png") as a7:
        alpha_bits = (np.asarray(a7, dtype=np.uint8) != 0).astype(np.uint8)
    expected_alpha = (pixels != 0x1200).astype(np.uint8)
    np.testing.assert_array_equal(alpha_bits, expected_alpha)

    with Image.open(tmp_path / "out" / "bitplanes" / "raw16_bit_0.png") as low0:
        low_bits = (np.asarray(low0, dtype=np.uint8) != 0).astype(np.uint8)
    np.testing.assert_array_equal(low_bits, (pixels & 1).astype(np.uint8))


def test_pixel_budget_rejects_oversized_header_without_loading_pixels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build a synthetic tiny image but override its reported size & trap load().
    img = Image.new("RGBA", (8, 8))
    load_called = False

    def _boom() -> object:
        nonlocal load_called
        load_called = True
        raise AssertionError("load() must not be called for oversized images")

    monkeypatch.setattr(img, "load", _boom)
    with pytest.raises(PixelBudgetExceededError):
        load_rgba_array(img, max_pixels=16)
    assert not load_called

    # Also verify graceful error status on missing / non-regular / corrupt files.
    analyzer = BitPlanesAnalyzer()
    assert analyzer.run(_ctx(tmp_path / "missing.png", tmp_path / "r1")).status == "error"
    assert analyzer.run(_ctx(tmp_path, tmp_path / "r2")).status == "error"
    bad = tmp_path / "corrupt.png"
    bad.write_bytes(b"not-a-valid-image")
    assert analyzer.run(_ctx(bad, tmp_path / "r3")).status == "error"


def test_large_image_generates_downscaled_previews_and_keeps_full_resolution(
    tmp_path: Path,
) -> None:
    # 4200x32 exceeds PREVIEW_LIMIT_PX (4096) while staying fast in CI.
    arr = np.zeros((32, 4200, 4), dtype=np.uint8)
    arr[:, ::2, 0] = 0xFF
    arr[:, :, 3] = 0xFF
    big_path = tmp_path / "wide_4200.png"
    Image.fromarray(arr, mode="RGBA").save(big_path, compress_level=1)

    res_dir = tmp_path / "results"
    res = run_analyzer(BitPlanesAnalyzer(), _ctx(big_path, res_dir))
    assert res.status == "found"
    assert res.meta["full_count"] == 37
    assert res.meta["preview_count"] == 37
    assert len(res.files) == 74

    full_png = res_dir / "bitplanes" / "r_bit_0.png"
    preview_png = res_dir / "bitplanes" / "previews" / "r_bit_0.png"
    assert full_png.exists() and preview_png.exists()
    with Image.open(full_png) as full_im, Image.open(preview_png) as prev_im:
        assert full_im.size == (4200, 32)
        assert prev_im.size == (1024, 8)

    # Verify downscale_nearest keeps exact target dimensions.
    sub = downscale_nearest(arr, (512, 16))
    assert sub.shape == (16, 512, 4)


def test_real_registry_timeout_cleans_stage_and_preserves_previous_results(
    tmp_path: Path,
) -> None:
    rng = np.random.default_rng(7)
    noise = rng.integers(0, 256, size=(2048, 2048, 4), dtype=np.uint8)
    img_path = tmp_path / "noisy_2048.png"
    Image.fromarray(noise, mode="RGBA").save(img_path, compress_level=1)

    res_dir = tmp_path / "timeout_res"
    prev_dir = res_dir / "bitplanes"
    prev_dir.mkdir(parents=True)
    sentinel = prev_dir / "previous_output.png"
    sentinel.write_bytes(b"PREVIOUS_OK")

    analyzer = BitPlanesAnalyzer()
    analyzer.timeout = 0.25
    res = run_analyzer(analyzer, _ctx(img_path, res_dir))

    assert res.status == "timeout"
    assert sentinel.read_bytes() == b"PREVIOUS_OK"
    assert list(res_dir.glob(".bp-work-*")) == []


def test_real_sigkill_preserves_previous_results_and_next_run_recovers_orphan(
    tmp_path: Path,
) -> None:
    rng = np.random.default_rng(99)
    noise = rng.integers(0, 256, size=(2048, 2048, 4), dtype=np.uint8)
    big_path = tmp_path / "sigkill_2048.png"
    Image.fromarray(noise, mode="RGBA").save(big_path, compress_level=1)

    res_dir = tmp_path / "sigkill_res"
    prev_dir = res_dir / "bitplanes"
    prev_dir.mkdir(parents=True)
    sentinel = prev_dir / "previous_output.png"
    sentinel.write_bytes(b"PREVIOUS_OK")

    proc = multiprocessing.get_context("spawn").Process(
        target=_sigkill_worker, args=(str(big_path), str(res_dir))
    )
    proc.start()

    killed = False
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline and proc.is_alive():
        stages = list(res_dir.glob(".bp-work-*"))
        if stages and any(stages[0].rglob("*.png")):
            os.kill(proc.pid, signal.SIGKILL)
            killed = True
            break
        time.sleep(0.01)
    proc.join(timeout=5.0)

    assert killed, "Worker finished before staging files were observed"
    assert proc.exitcode == -signal.SIGKILL
    # Previous output is untouched even when finally could not run.
    assert sentinel.read_bytes() == b"PREVIOUS_OK"
    orphans = list(res_dir.glob(".bp-work-*"))
    assert len(orphans) == 1

    # Next run automatically sweeps the dead orphaned staging directory.
    tiny_path = tmp_path / "tiny.png"
    Image.new("RGBA", (16, 16), (12, 34, 56, 255)).save(tiny_path)
    res = BitPlanesAnalyzer().run(_ctx(tiny_path, res_dir))
    assert res.status == "found"
    assert list(res_dir.glob(".bp-work-*")) == []
    assert (res_dir / "bitplanes" / "rgb_lsb.png").exists()


def test_orphan_recovery_restores_backup_if_sigkill_hit_mid_swap(tmp_path: Path) -> None:
    # Simulate a SIGKILL right after final_dir -> previous_bitplanes rename.
    dead_stage = tmp_path / ".bp-work-999999-deadbeef"
    backup = dead_stage / "previous_bitplanes"
    backup.mkdir(parents=True)
    (backup / "restored.png").write_bytes(b"SAVED")

    recovered = StagingWorkspace.recover_orphans(tmp_path)
    assert recovered == 1
    assert not dead_stage.exists()
    assert (tmp_path / "bitplanes" / "restored.png").read_bytes() == b"SAVED"


def test_orphan_recovery_preserves_backup_when_restore_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead_stage = tmp_path / ".bp-work-999999-cafebabe"
    backup = dead_stage / "previous_bitplanes"
    backup.mkdir(parents=True)
    (backup / "only_copy.png").write_bytes(b"MUST_SURVIVE")

    real_rename = Path.rename

    def _failing_rename(self: Path, target: Path) -> Path:
        if self == backup:
            raise OSError("Simulated cross-device / permission rename failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", _failing_rename)

    # First attempt fails: backup directory must survive and not be counted as cleaned.
    cleaned = StagingWorkspace.recover_orphans(tmp_path)
    assert cleaned == 0
    assert dead_stage.exists()
    assert (backup / "only_copy.png").read_bytes() == b"MUST_SURVIVE"
    assert not (tmp_path / "bitplanes").exists()

    # Once the rename error clears, a subsequent retry restores the backup cleanly.
    monkeypatch.undo()
    cleaned_retry = StagingWorkspace.recover_orphans(tmp_path)
    assert cleaned_retry == 1
    assert not dead_stage.exists()
    assert (tmp_path / "bitplanes" / "only_copy.png").read_bytes() == b"MUST_SURVIVE"


def test_commit_and_rollback_double_rename_failure_preserves_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res_dir = tmp_path / "double_fail"
    prev_dir = res_dir / "bitplanes"
    prev_dir.mkdir(parents=True)
    (prev_dir / "original.png").write_bytes(b"ORIGINAL_DATA")

    ws = StagingWorkspace(res_dir)
    staged_dir = ws.prepare()
    (staged_dir / "new.png").write_bytes(b"NEW_DATA")

    real_rename = Path.rename

    def _fail_publish_and_rollback(self: Path, target: Path) -> Path:
        if self in (ws.staged_dir, ws.backup_dir) and target == ws.final_dir:
            raise OSError("Simulated publish and rollback rename failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", _fail_publish_and_rollback)

    with pytest.raises(OSError):
        try:
            ws.commit()
        finally:
            ws.cleanup()

    # Backup must survive cleanup() when both publish and rollback renames fail.
    assert not ws.final_dir.exists()
    assert not ws.staged_dir.exists()
    assert ws.stage_root.exists()
    assert (ws.backup_dir / "original.png").read_bytes() == b"ORIGINAL_DATA"

    # Once rename succeeds again, orphan recovery restores the backup cleanly.
    monkeypatch.undo()
    cleaned = StagingWorkspace.recover_orphans(res_dir)
    assert cleaned == 1
    assert not ws.stage_root.exists()
    assert (ws.final_dir / "original.png").read_bytes() == b"ORIGINAL_DATA"


def test_same_process_concurrent_workspaces_do_not_delete_each_other(
    tmp_path: Path,
) -> None:
    res_dir = tmp_path / "same_proc"
    ws1 = StagingWorkspace(res_dir)
    ws2 = StagingWorkspace(res_dir)

    staged1 = ws1.prepare()
    (staged1 / "from_ws1.png").write_bytes(b"WS1")

    # Preparing a second workspace in the same process must not wipe ws1's stage.
    staged2 = ws2.prepare()
    (staged2 / "from_ws2.png").write_bytes(b"WS2")
    assert staged1 != staged2
    assert (staged1 / "from_ws1.png").read_bytes() == b"WS1"
    assert StagingWorkspace.recover_orphans(res_dir) == 0

    # Double-preparing an already active workspace fails safely without unregistering it.
    with pytest.raises(RuntimeError):
        ws1.prepare()
    assert StagingWorkspace.recover_orphans(res_dir) == 0

    try:
        ws1.commit()
    finally:
        ws1.cleanup()

    assert (res_dir / "bitplanes" / "from_ws1.png").read_bytes() == b"WS1"
    assert (staged2 / "from_ws2.png").read_bytes() == b"WS2"

    try:
        ws2.commit()
    finally:
        ws2.cleanup()

    assert (res_dir / "bitplanes" / "from_ws2.png").read_bytes() == b"WS2"
    assert not (res_dir / "bitplanes" / "from_ws1.png").exists()
    assert list(res_dir.glob(".bp-work-*")) == []


def test_concurrent_threads_sharing_result_dir_serialize_cleanly(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "thread_sample.png"
    rng = np.random.default_rng(123)
    arr = rng.integers(0, 256, size=(64, 64, 4), dtype=np.uint8)
    Image.fromarray(arr, mode="RGBA").save(img_path)

    res_dir = tmp_path / "shared_threads"

    def _run_once(_: int) -> object:
        return BitPlanesAnalyzer().run(_ctx(img_path, res_dir))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_run_once, range(4)))

    assert all(r.status == "found" for r in results)
    assert all(len(r.files) == 37 for r in results)
    assert list(res_dir.glob(".bp-work-*")) == []
    for rel in results[0].files:
        assert (res_dir / rel).is_file()


def test_repo_lsb_sample_end_to_end(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sample_path = repo_root / "samples" / "lsb" / "PRAVIN-952006.png"
    if not sample_path.exists():
        pytest.skip("Repository LSB sample not available")

    res_dir = tmp_path / "sample_out"
    res = run_analyzer(BitPlanesAnalyzer(), _ctx(sample_path, res_dir))
    assert res.status == "found"
    assert res.meta["full_count"] == 37
    assert len(res.files) == 37
    for rel in res.files:
        assert (res_dir / rel).is_file()
