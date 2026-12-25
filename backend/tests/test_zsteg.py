"""Tests for the zsteg PNG/BMP LSB analyzer plugin."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from app.analyzers.base import AnalyzerContext
from app.analyzers.registry import get_default_registry, run_analyzer
from app.analyzers.zsteg import ZstegAnalyzer, parse_zsteg_output
from app.utils.runner import RunResult

REPO_ROOT = Path(__file__).resolve().parents[2]
LSB_SAMPLES_DIR = REPO_ROOT / "samples" / "lsb"


def _make_ctx(
    tmp_path: Path,
    *,
    filename: str = "sample.png",
    mime: str = "image/png",
    deep: bool = False,
    create_file: bool = True,
) -> AnalyzerContext:
    img = tmp_path / filename
    if create_file:
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
    result_dir = tmp_path / "results"
    result_dir.mkdir(exist_ok=True)
    return AnalyzerContext(
        file_path=img,
        result_dir=result_dir,
        mime=mime,
        deep=deep,
    )


def test_zsteg_registered_in_default_registry() -> None:
    registry = get_default_registry()
    assert "zsteg" in registry
    assert isinstance(registry.get("zsteg"), ZstegAnalyzer)


def test_zsteg_skips_jpeg_and_accepts_png_and_bmp(tmp_path: Path) -> None:
    analyzer = ZstegAnalyzer()

    jpeg_ctx = _make_ctx(tmp_path, filename="photo.jpg", mime="image/jpeg")
    assert analyzer.skip_reason(jpeg_ctx) is not None

    registry = get_default_registry()
    assert "zsteg" not in {a.name for a in registry.select(jpeg_ctx)}
    assert run_analyzer(analyzer, jpeg_ctx).status == "skipped"

    png_ctx = _make_ctx(tmp_path, filename="a.png", mime="image/png")
    bmp_ctx = _make_ctx(tmp_path, filename="b.bmp", mime="image/bmp")
    assert analyzer.skip_reason(png_ctx) is None
    assert analyzer.skip_reason(bmp_ctx) is None
    assert "zsteg" in {a.name for a in registry.select(png_ctx)}
    assert "zsteg" in {a.name for a in registry.select(bmp_ctx)}


def test_zsteg_uses_dash_a_only_when_deep_is_enabled(tmp_path: Path) -> None:
    analyzer = ZstegAnalyzer()
    fake_result = RunResult(
        returncode=0,
        stdout="",
        stderr="",
        truncated=False,
        timed_out=False,
    )

    shallow_ctx = _make_ctx(tmp_path, deep=False)
    deep_ctx = _make_ctx(tmp_path, deep=True)

    with patch("app.analyzers.zsteg.run_tool", return_value=fake_result) as mock_run:
        analyzer.run(shallow_ctx)
        assert mock_run.call_args.args[0] == ["zsteg", str(shallow_ctx.file_path)]

    with patch("app.analyzers.zsteg.run_tool", return_value=fake_result) as mock_run:
        analyzer.run(deep_ctx)
        assert mock_run.call_args.args[0] == ["zsteg", "-a", str(deep_ctx.file_path)]


def test_parse_zsteg_output_ranks_strongest_hits_first() -> None:
    sample_stdout = (
        'b2,r,msb,xy         .. text: "short"\n'
        "b1,bgr,msb,xy       .. file: OpenPGP Secret Key\n"
        'b1,rgb,lsb,xy       .. text: "this is a long printable hidden message in lsb"\n'
        'b1,r,lsb,xy         .. text: "TARTARUS{lsb_pixels_hide_the_truth_26}"\n'
    )

    hits = parse_zsteg_output(sample_stdout)
    assert len(hits) == 4
    assert hits[0].channel == "b1,r,lsb,xy"
    assert hits[0].bit_order == "lsb"
    assert hits[0].has_flag is True
    assert "TARTARUS{lsb_pixels_hide_the_truth_26}" in hits[0].preview

    assert hits[1].channel == "b1,rgb,lsb,xy"
    assert hits[1].has_flag is False
    assert hits[1].longest_printable > 20

    assert hits[-1].preview == "short"


def test_zsteg_returns_found_for_flag_or_long_printable_and_nothing_for_short(
    tmp_path: Path,
) -> None:
    analyzer = ZstegAnalyzer()
    ctx = _make_ctx(tmp_path)

    flag_proc = RunResult(
        returncode=0,
        stdout='b1,rgb,lsb,xy .. text: "TARTARUS{demo_flag_123}"\n',
        stderr="",
        truncated=False,
        timed_out=False,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=flag_proc):
        res = analyzer.run(ctx)
        assert res.status == "found"
        assert "TARTARUS{demo_flag_123}" in res.summary
        assert res.meta["hits"][0]["has_flag"] is True

    long_text_proc = RunResult(
        returncode=0,
        stdout='b1,r,lsb,xy .. text: "123456789012345678901"\n',
        stderr="",
        truncated=False,
        timed_out=False,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=long_text_proc):
        res = analyzer.run(ctx)
        assert res.status == "found"
        assert res.meta["strong_hits"] == 1

    short_text_proc = RunResult(
        returncode=0,
        stdout='b1,r,lsb,xy .. text: "12345678901234567890"\n',
        stderr="",
        truncated=False,
        timed_out=False,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=short_text_proc):
        res = analyzer.run(ctx)
        assert res.status == "nothing"
        assert res.meta["strong_hits"] == 0


@pytest.mark.parametrize(
    ("preview", "expected_status", "expected_flag"),
    [
        ("CTF{x}", "found", True),
        ("CTF{ab}", "found", True),
        ("CTF{}", "nothing", False),
    ],
)
def test_zsteg_short_flags_and_empty_braces_regression(
    tmp_path: Path,
    preview: str,
    expected_status: str,
    expected_flag: bool,
) -> None:
    analyzer = ZstegAnalyzer()
    ctx = _make_ctx(tmp_path)
    proc = RunResult(
        returncode=0,
        stdout=f'b1,rgb,lsb,xy .. text: "{preview}"\n',
        stderr="",
        truncated=False,
        timed_out=False,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=proc):
        res = analyzer.run(ctx)
        assert res.status == expected_status
        assert res.meta["hits"][0]["has_flag"] is expected_flag


def test_zsteg_handles_timeout_error_missing_binary_and_missing_file(tmp_path: Path) -> None:
    analyzer = ZstegAnalyzer()

    missing_ctx = _make_ctx(tmp_path, create_file=False)
    assert analyzer.run(missing_ctx).status == "error"

    ctx = _make_ctx(tmp_path)

    with patch("app.analyzers.zsteg.run_tool", side_effect=FileNotFoundError):
        res = analyzer.run(ctx)
        assert res.status == "error"

    timeout_proc = RunResult(
        returncode=None,
        stdout="",
        stderr="",
        truncated=False,
        timed_out=True,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=timeout_proc):
        assert analyzer.run(ctx).status == "timeout"

    fail_proc = RunResult(
        returncode=1,
        stdout="",
        stderr="invalid PNG header",
        truncated=False,
        timed_out=False,
    )
    with patch("app.analyzers.zsteg.run_tool", return_value=fail_proc):
        res = analyzer.run(ctx)
        assert res.status == "error"
        assert "invalid PNG header" in res.output


@pytest.mark.skipif(shutil.which("zsteg") is None, reason="zsteg is not installed")
@pytest.mark.parametrize(
    "sample_stem",
    ["PRAVIN-952006", "kumarilakshita"],
)
def test_zsteg_finds_flags_in_lsb_samples(tmp_path: Path, sample_stem: str) -> None:
    image_path = LSB_SAMPLES_DIR / f"{sample_stem}.png"
    meta_path = LSB_SAMPLES_DIR / f"{sample_stem}.json"
    expected_flag = json.loads(meta_path.read_text(encoding="utf-8"))["flag"]

    result_dir = tmp_path / "results"
    result_dir.mkdir()
    ctx = AnalyzerContext(
        file_path=image_path,
        result_dir=result_dir,
        mime="image/png",
        deep=False,
    )

    result = ZstegAnalyzer().run(ctx)
    assert result.status == "found"
    assert expected_flag in result.output
    assert expected_flag in result.meta["hits"][0]["preview"]
