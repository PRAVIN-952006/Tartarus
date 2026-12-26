"""Tests for the pngcheck + pure-Python PNG chunk & CRC analyzer."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from app.analyzers import AnalyzerContext, discover_analyzers
from app.analyzers.png_chunks import (
    PngChunksAnalyzer,
    parse_png_chunks,
    parse_pngcheck_output,
)
from app.utils.runner import RunResult

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLES_DIR = REPO_ROOT / "samples"


def _make_chunk(chunk_type: bytes, data: bytes, *, override_crc: int | None = None) -> bytes:
    crc = (
        zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        if override_crc is None
        else override_crc
    )
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _build_minimal_png(
    *,
    width: int = 2,
    height: int = 2,
    bad_ihdr_crc: bool = False,
    extra_chunks: list[tuple[bytes, bytes, int | None]] | None = None,
    trailing: bytes = b"",
) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    idat_data = zlib.compress(raw_scanlines)

    ihdr_crc = None
    if bad_ihdr_crc:
        ihdr_crc = (zlib.crc32(b"IHDR" + ihdr_data) ^ 0x12345678) & 0xFFFFFFFF

    parts = [
        b"\x89PNG\r\n\x1a\n",
        _make_chunk(b"IHDR", ihdr_data, override_crc=ihdr_crc),
    ]
    for ctype, cdata, custom_crc in extra_chunks or []:
        parts.append(_make_chunk(ctype, cdata, override_crc=custom_crc))
    parts.append(_make_chunk(b"IDAT", idat_data))
    parts.append(_make_chunk(b"IEND", b""))
    parts.append(trailing)
    return b"".join(parts)


def test_png_chunks_registered_for_png_only() -> None:
    analyzers = {a.name: a for a in discover_analyzers()}
    assert "png_chunks" in analyzers
    analyzer = analyzers["png_chunks"]
    assert isinstance(analyzer, PngChunksAnalyzer)
    assert analyzer.supported_mimes == frozenset({"image/png"})
    assert analyzer.supports_mime("image/png") is True
    assert analyzer.supports_mime("image/jpeg") is False
    assert analyzer.supports_mime("image/bmp") is False


def test_clean_png_returns_nothing_and_populates_chunk_table(
    tmp_path: Path, monkeypatch
) -> None:
    img = tmp_path / "clean.png"
    img.write_bytes(_build_minimal_png())

    pngcheck_stdout = (
        f"File: {img} ({img.stat().st_size} bytes)\n"
        "  chunk IHDR at offset 0x0000c, length 13\n"
        "    2 x 2 image, 24-bit RGB, non-interlaced\n"
        "  chunk IDAT at offset 0x00025, length 19\n"
        "  chunk IEND at offset 0x00044, length 0\n"
        f"No errors detected in {img} (3 chunks).\n"
    )
    seen_argv: list[list[str]] = []

    def _fake_run_tool(argv: list[str], **_kwargs) -> RunResult:
        seen_argv.append(argv)
        return RunResult(
            returncode=0,
            stdout=pngcheck_stdout,
            stderr="",
            truncated=False,
            timed_out=False,
        )

    monkeypatch.setattr("app.analyzers.png_chunks.run_tool", _fake_run_tool)

    ctx = AnalyzerContext(file_path=img, result_dir=tmp_path / "res", mime="image/png")
    res = PngChunksAnalyzer().run(ctx)

    assert seen_argv == [["pngcheck", "-v", str(img)]]
    assert res.status == "nothing"
    assert res.meta["chunk_count"] == 3
    assert res.meta["ihdr_crc_mismatch"] is False
    assert res.meta["bad_crc_chunks"] == []
    assert res.meta["non_standard_chunks"] == []
    assert res.meta["trailing_bytes"] == 0
    assert all(chunk["crc_valid"] for chunk in res.meta["chunks"])
    assert res.meta["pngcheck"]["available"] is True
    assert len(res.meta["pngcheck"]["chunks"]) == 3
    assert "Chunk Table:" in res.output


def test_detects_bad_ihdr_crc_in_handmade_png(tmp_path: Path, monkeypatch) -> None:
    img = tmp_path / "bad_ihdr.png"
    img.write_bytes(_build_minimal_png(width=4, height=4, bad_ihdr_crc=True))

    pngcheck_stderr = (
        f"  chunk IHDR at offset 0x0000c, length 13\n"
        "  CRC error in chunk IHDR (computed 11223344, expected aabbccdd)\n"
        f"ERRORS DETECTED in {img}.\n"
    )
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: RunResult(
            returncode=2,
            stdout="",
            stderr=pngcheck_stderr,
            truncated=False,
            timed_out=False,
        ),
    )

    ctx = AnalyzerContext(file_path=img, result_dir=tmp_path / "res", mime="image/png")
    res = PngChunksAnalyzer().run(ctx)

    assert res.status == "found"
    assert "IHDR CRC mismatch" in res.summary
    assert res.meta["ihdr_crc_mismatch"] is True
    assert res.meta["bad_crc_chunks"] == ["IHDR"]
    ihdr = res.meta["chunks"][0]
    assert ihdr["type"] == "IHDR"
    assert ihdr["crc_valid"] is False
    assert ihdr["stored_crc"] != ihdr["expected_crc"]
    assert res.meta["pngcheck"]["errors"]


def test_detects_non_standard_compressed_text_and_idat_crc_errors(
    tmp_path: Path, monkeypatch
) -> None:
    ztxt_payload = b"Secret\x00\x00" + zlib.compress(b"TARTARUS{ztxt_hidden}")
    itxt_payload = b"Note\x00\x00\x00en\x00\x00utf8_flag_test"
    img = tmp_path / "custom_chunks.png"
    img.write_bytes(
        _build_minimal_png(
            extra_chunks=[
                (b"fLaG", b"TARTARUS{private_chunk}", None),
                (b"zTXt", ztxt_payload, None),
                (b"iTXt", itxt_payload, None),
                (b"pHYs", b"\x00\x00\x0b\x13\x00\x00\x0b\x13\x01", 0xDEADBEEF),
            ]
        )
    )
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )

    ctx = AnalyzerContext(file_path=img, result_dir=tmp_path / "res", mime="image/png")
    res = PngChunksAnalyzer().run(ctx)

    assert res.status == "found"
    assert res.meta["non_standard_chunks"] == ["fLaG"]
    assert res.meta["bad_crc_chunks"] == ["pHYs"]
    assert res.meta["ihdr_crc_mismatch"] is False
    assert len(res.meta["text_chunks"]) == 2
    assert res.meta["text_chunks"][0]["keyword"] == "Secret"
    assert "TARTARUS{ztxt_hidden}" in res.meta["text_chunks"][0]["text"]
    assert res.meta["text_chunks"][1]["text"] == "utf8_flag_test"
    assert res.meta["pngcheck"]["available"] is False
    assert "fLaG" in res.output


def test_clean_repo_sample_without_chunk_anomalies_returns_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    sample = SAMPLES_DIR / "lsb/kumarilakshita.png"
    ctx = AnalyzerContext(file_path=sample, result_dir=tmp_path / "clean_lsb", mime="image/png")
    res = PngChunksAnalyzer().run(ctx)

    assert res.status == "nothing"
    assert res.meta["bad_crc_chunks"] == []
    assert res.meta["non_standard_chunks"] == []
    assert res.meta["trailing_bytes"] == 0


def test_rejects_invalid_png_signature(tmp_path: Path) -> None:
    bad = tmp_path / "not_png.png"
    bad.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    ctx = AnalyzerContext(file_path=bad, result_dir=tmp_path / "res", mime="image/png")

    res = PngChunksAnalyzer().run(ctx)

    assert res.status == "error"
    assert "PNG signature" in res.summary


def test_parse_pngcheck_output_extracts_after_iend_and_errors() -> None:
    out = (
        "File: poly.png (200 bytes)\n"
        "  chunk IHDR at offset 0x0000c, length 13\n"
        "  chunk IEND at offset 0x00044, length 0\n"
        "  After IEND: 156 bytes\n"
        "ERRORS DETECTED in poly.png\n"
    )
    parsed = parse_pngcheck_output(out, "", 2)
    assert parsed["after_iend_bytes"] == 156
    assert len(parsed["chunks"]) == 2
    assert any("After IEND" in line for line in parsed["errors"])


def test_parse_png_chunks_marks_truncated_chunk() -> None:
    valid = _build_minimal_png()
    truncated = parse_png_chunks(valid[:20])
    assert truncated.truncated is True
    assert truncated.missing_iend is True


def test_detects_hidden_chunks_in_repo_png_chunk_samples(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    sample_dir = SAMPLES_DIR / "png-chunk"
    png_files = sorted(sample_dir.glob("*.png"))
    assert png_files

    analyzer = PngChunksAnalyzer()
    for sample in png_files:
        ctx = AnalyzerContext(
            file_path=sample, result_dir=tmp_path / sample.stem, mime="image/png"
        )
        res = analyzer.run(ctx)
        assert res.status == "found"
        assert res.meta["text_chunks"]
        assert any("TARTARUS{" in tc["text"] for tc in res.meta["text_chunks"])


def test_detects_trailing_data_after_iend_in_repo_zip_samples(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    analyzer = PngChunksAnalyzer()
    for rel in (
        "appended-zip/s4meer-dev.png",
        "zip/sauravkrsingh19.png",
        "zip/tejasv01.png",
    ):
        sample = SAMPLES_DIR / rel
        ctx = AnalyzerContext(
            file_path=sample, result_dir=tmp_path / sample.stem, mime="image/png"
        )
        res = analyzer.run(ctx)
        assert res.status == "found"
        assert res.meta["trailing_bytes"] > 0
        assert "trailing bytes after IEND" in res.summary


def test_ztxt_latin1_and_itxt_utf8_decoding(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    ztxt_latin1 = b"Label\x00\x00" + zlib.compress("café".encode("latin-1"))
    itxt_utf8 = b"Title\x00\x01\x00en\x00\x00" + zlib.compress("café".encode())
    img = tmp_path / "encodings.png"
    img.write_bytes(
        _build_minimal_png(
            extra_chunks=[
                (b"zTXt", ztxt_latin1, None),
                (b"iTXt", itxt_utf8, None),
            ]
        )
    )

    res = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img, result_dir=tmp_path / "res", mime="image/png")
    )
    assert res.status == "found"
    assert res.meta["text_chunks"][0]["text"] == "café"
    assert res.meta["text_chunks"][0]["incomplete_stream"] is False
    assert res.meta["text_chunks"][1]["text"] == "café"
    assert res.meta["text_chunks"][1]["incomplete_stream"] is False


def test_incomplete_compressed_stream_flagged_and_distinguished_from_size_limit(
    tmp_path: Path, monkeypatch
) -> None:
    from app.analyzers import png_chunks as pc_mod

    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )

    # Remove the last 4 bytes of a valid zlib stream so zlib outputs "hello" without eof=True.
    incomplete_zlib = zlib.compress(b"hello")[:-4]
    ztxt_incomplete = b"Trunc\x00\x00" + incomplete_zlib
    img_inc = tmp_path / "incomplete_zlib.png"
    img_inc.write_bytes(_build_minimal_png(extra_chunks=[(b"zTXt", ztxt_incomplete, None)]))

    res_inc = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img_inc, result_dir=tmp_path / "res_inc", mime="image/png")
    )
    assert res_inc.status == "found"
    assert res_inc.meta["text_chunks"][0]["incomplete_stream"] is True
    assert res_inc.meta["text_chunks"][0]["truncated"] is False
    assert "incomplete compressed stream" in res_inc.summary

    # Complete zlib stream larger than preview limit -> flagged as size-truncated, not incomplete.
    monkeypatch.setattr(pc_mod, "_MAX_TEXT_DECOMPRESS_BYTES", 32)
    ztxt_big = b"Large\x00\x00" + zlib.compress(b"A" * 128)
    img_big = tmp_path / "limit_zlib.png"
    img_big.write_bytes(_build_minimal_png(extra_chunks=[(b"zTXt", ztxt_big, None)]))

    res_big = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img_big, result_dir=tmp_path / "res_big", mime="image/png")
    )
    assert res_big.status == "found"
    assert res_big.meta["text_chunks"][0]["truncated"] is True
    assert res_big.meta["text_chunks"][0]["incomplete_stream"] is False
    assert "exceeded preview limit" in res_big.summary


def test_png_with_only_iend_reports_missing_mandatory_chunks_when_pngcheck_absent(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend_only = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    img = tmp_path / "only_iend.png"
    img.write_bytes(iend_only)

    res = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img, result_dir=tmp_path / "res_iend", mime="image/png")
    )
    assert res.status == "found"
    assert res.meta["missing_ihdr"] is True
    assert res.meta["missing_idat"] is True
    assert "missing mandatory IHDR chunk" in res.summary
    assert "missing mandatory IDAT chunk" in res.summary


def test_bounds_metadata_for_thousands_of_tiny_chunks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    # Build 1,200 tiny 0-byte IDAT chunks (> _MAX_STORED_CHUNKS=512).
    empty_idat = (b"IDAT", b"", None)
    png_bytes = _build_minimal_png(extra_chunks=[empty_idat] * 1200)
    img = tmp_path / "many_chunks.png"
    img.write_bytes(png_bytes)

    res = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img, result_dir=tmp_path / "res_many", mime="image/png")
    )
    assert res.status == "nothing"
    assert res.meta["chunk_count"] == 1203
    assert res.meta["chunks_truncated_in_meta"] is True
    assert len(res.meta["chunks"]) == 512
    assert "showing first 512 of 1203 chunks" in res.output


def test_text_keyword_length_1_to_79_bounds_and_flags_oversized_or_empty(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    huge_kw = b"K" * 102_400  # 100 KiB malformed keyword
    empty_kw = b""
    png_bytes = _build_minimal_png(
        extra_chunks=[
            (b"tEXt", huge_kw + b"\x00small_value", None),
            (b"zTXt", huge_kw + b"\x00\x00" + zlib.compress(b"z_val"), None),
            (b"iTXt", empty_kw + b"\x00\x00\x00\x00\x00i_val", None),
        ]
    )
    img = tmp_path / "bad_keywords.png"
    img.write_bytes(png_bytes)

    res = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img, result_dir=tmp_path / "res_kw", mime="image/png")
    )
    assert res.status == "found"
    assert "invalid text keyword length" in res.summary
    for tc in res.meta["text_chunks"]:
        assert tc["invalid_keyword"] is True
        assert len(tc["keyword"]) <= 79
    assert res.meta["text_chunks"][0]["keyword_length"] == 102_400
    assert res.meta["text_chunks"][1]["keyword_length"] == 102_400
    assert res.meta["text_chunks"][2]["keyword_length"] == 0


def test_duplicate_valid_ihdr_flagged_when_pngcheck_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        "app.analyzers.png_chunks.run_tool",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("pngcheck")),
    )
    ihdr_data = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    idat_data = zlib.compress(b"\x00" + b"\x00" * 12)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    dup_png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr_data)
        + _chunk(b"IHDR", ihdr_data)
        + _chunk(b"IDAT", idat_data)
        + _chunk(b"IEND", b"")
    )
    img = tmp_path / "dup_ihdr.png"
    img.write_bytes(dup_png)

    res = PngChunksAnalyzer().run(
        AnalyzerContext(file_path=img, result_dir=tmp_path / "res_dup", mime="image/png")
    )
    assert res.status == "found"
    assert res.meta["ihdr_count"] == 2
    assert res.meta["duplicate_ihdr"] is True
    assert "duplicate IHDR chunk (2 occurrences)" in res.summary
