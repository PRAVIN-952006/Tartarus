"""Tests for the outguess JPEG steganography analyzer plugin."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import shutil
import struct
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.analyzers import AnalyzerContext, get_default_registry
from app.analyzers.outguess import (
    _MAX_PREVIEW_CHARS,
    MAX_EXTRACTED_BYTES,
    PRINTABLE_THRESHOLD,
    OutGuessAnalyzer,
    assess_extracted_bytes,
    detect_binary_signature,
)
from app.utils.runner import RunResult


def _make_ctx(
    tmp_path: Path,
    *,
    mime: str = "image/jpeg",
    password: str | None = None,
    filename: str = "sample.jpg",
    content: bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9",
) -> AnalyzerContext:
    tmp_path.mkdir(parents=True, exist_ok=True)
    img = tmp_path / filename
    img.write_bytes(content)
    res_dir = tmp_path / "results"
    res_dir.mkdir(exist_ok=True)
    return AnalyzerContext(
        file_path=img,
        result_dir=res_dir,
        mime=mime,
        password=password,
        submission_id="sub-outguess-1",
    )


def _ok_result(stdout: str = "", stderr: str = "") -> RunResult:
    return RunResult(
        returncode=0,
        stdout=stdout,
        stderr=stderr,
        truncated=False,
        timed_out=False,
    )


def _fail_result(
    returncode: int = 1,
    stderr: str = "Extracting usable bits: 0 bits\nExtracted datalen is too long: 7383 > 0\n",
) -> RunResult:
    return RunResult(
        returncode=returncode,
        stdout="",
        stderr=stderr,
        truncated=False,
        timed_out=False,
    )


def _timeout_result() -> RunResult:
    return RunResult(
        returncode=None,
        stdout="",
        stderr="",
        truncated=False,
        timed_out=True,
    )


def _build_valid_zip(name: str = "secret.txt", body: bytes = b"hello zip") -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, body)
    return buf.getvalue()


def _create_real_jpeg(path: Path, size: tuple[int, int] = (256, 256)) -> None:
    """Create a deterministic, textured RGB JPEG with enough DCT capacity for outguess."""
    img = Image.new("RGB", size)
    pixels = img.load()
    assert pixels is not None
    rng = random.Random(20261229)
    for y in range(size[1]):
        for x in range(size[0]):
            r = (x * 3 + y * 5 + rng.randint(0, 60)) % 256
            g = (x * 7 + y * 2 + rng.randint(0, 60)) % 256
            b = (x * 11 + y * 13 + rng.randint(0, 60)) % 256
            pixels[x, y] = (r, g, b)
    img.save(path, format="JPEG", quality=90)


def _temp_entries(result_dir: Path) -> list[Path]:
    return [p for p in result_dir.iterdir() if p.name.startswith("outguess-")]


# --- Discovery & MIME contract ---


def test_outguess_is_registered() -> None:
    registry = get_default_registry()
    assert "outguess" in registry
    analyzer = registry.get("outguess")
    assert isinstance(analyzer, OutGuessAnalyzer)
    assert analyzer.label == "OutGuess"
    assert analyzer.needs_password is False
    assert analyzer.supported_mimes == frozenset({"image/jpeg"})


@pytest.mark.parametrize(
    ("mime", "expected_supported"),
    [
        ("image/jpeg", True),
        ("IMAGE/JPEG", True),
        ("image/jpeg; charset=binary", True),
        ("image/png", False),
        ("image/webp", False),
        ("image/bmp", False),
        ("image/gif", False),
        ("application/pdf", False),
        ("", False),
    ],
)
def test_supported_mimes_jpeg_only(
    tmp_path: Path,
    mime: str,
    expected_supported: bool,
) -> None:
    analyzer = OutGuessAnalyzer()
    ctx = _make_ctx(tmp_path, mime=mime, password=None)
    if expected_supported:
        assert analyzer.supports_mime(mime) is True
        assert analyzer.skip_reason(ctx) is None
    else:
        assert analyzer.supports_mime(mime) is False
        assert analyzer.skip_reason(ctx) is not None


# --- Command construction & extraction with/without password ---


def test_extract_with_password_and_exact_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path, password="my secret key", filename="deadbeef.bin")
    captured_argv: list[str] = []
    staged_bytes: bytes | None = None

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        nonlocal staged_bytes
        captured_argv.extend(argv)
        staged_in = Path(argv[-2])
        staged_bytes = staged_in.read_bytes()
        out_path = Path(argv[-1])
        out_path.write_bytes(b"TARTARUS{outguess_pw_ok}\n")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    result = OutGuessAnalyzer().run(ctx)

    assert captured_argv[0] == "outguess"
    assert captured_argv[1:4] == ["-k", "my secret key", "-r"]
    staged_path = Path(captured_argv[4])
    out_path = Path(captured_argv[5])
    assert staged_path.suffix == ".jpg"
    assert staged_path.parent == out_path.parent
    assert out_path.parent.parent == ctx.result_dir
    assert staged_bytes == ctx.file_path.read_bytes()
    assert len(captured_argv) == 6

    assert result.status == "found"
    assert result.files == ["outguess/payload.txt"]
    assert "TARTARUS{outguess_pw_ok}" in result.output
    assert (ctx.result_dir / "outguess" / "payload.txt").read_bytes() == (
        b"TARTARUS{outguess_pw_ok}\n"
    )
    assert not _temp_entries(ctx.result_dir)


@pytest.mark.parametrize("password", [None, ""])
def test_extract_without_password_omits_k_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    password: str | None,
) -> None:
    ctx = _make_ctx(tmp_path, password=password)
    captured_argv: list[str] = []

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        captured_argv.extend(argv)
        Path(argv[-1]).write_text("Hidden note without password", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    result = OutGuessAnalyzer().run(ctx)

    assert "-k" not in captured_argv
    assert captured_argv[:2] == ["outguess", "-r"]
    assert Path(captured_argv[2]).suffix == ".jpg"
    assert Path(captured_argv[2]).parent == Path(captured_argv[3]).parent
    assert len(captured_argv) == 4
    assert result.status == "found"
    assert result.files == ["outguess/payload.txt"]
    assert not _temp_entries(ctx.result_dir)


# --- Printable, empty, and garbage detection ---


def test_empty_output_returns_nothing_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        Path(argv[-1]).write_bytes(b"")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "nothing"
    assert result.files == []
    assert result.meta["reason"] == "empty"
    assert not (ctx.result_dir / "outguess").exists()
    assert not _temp_entries(ctx.result_dir)


def test_random_garbage_output_returns_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)
    rng = random.Random(42)
    garbage = bytes(rng.randrange(256) for _ in range(2048))

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        Path(argv[-1]).write_bytes(garbage)
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "nothing"
    assert result.files == []
    assert result.meta["reason"] == "garbage"
    assert result.meta["printable_ratio"] < PRINTABLE_THRESHOLD
    assert not (ctx.result_dir / "outguess").exists()
    assert not _temp_entries(ctx.result_dir)


def test_meaningful_utf8_and_threshold_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # UTF-8 text with non-ASCII letters should count as meaningful printable text.
    utf8_payload = "Café résumé — TARTARUS{unicode_text}\n".encode()
    assert assess_extracted_bytes(utf8_payload).meaningful is True

    # Mixed bytes at 90% printable (> 85% threshold) passes; 70% fails; whitespace fails.
    above = b"A" * 18 + b"\xff\xfe"
    below = b"A" * 14 + b"\xff\xfe\x80\x81\x90\x91"
    whitespace_only = b"   \n\t\r  "
    tiny_noise = b"a!"
    assert assess_extracted_bytes(above).meaningful is True
    assert assess_extracted_bytes(below).meaningful is False
    assert assess_extracted_bytes(whitespace_only).meaningful is False
    assert assess_extracted_bytes(tiny_noise).meaningful is False

    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda argv, cwd=None, timeout=30.0: (
            Path(argv[-1]).write_bytes(utf8_payload),
            _ok_result(),
        )[1],
    )
    result = OutGuessAnalyzer().run(ctx)
    assert result.status == "found"
    assert result.files == ["outguess/payload.txt"]
    assert "Café résumé" in result.output


def test_multibyte_utf8_and_nul_terminator_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 3-character / 9-byte UTF-8 payload satisfies _MIN_TEXT_BYTES=4 byte floor.
    cjk_payload = "秘密鍵".encode()
    assert len(cjk_payload) == 9
    cjk_assessment = assess_extracted_bytes(cjk_payload)
    assert cjk_assessment.meaningful is True
    assert cjk_assessment.kind == "text"
    assert cjk_assessment.size_bytes == 9

    # Single trailing C NUL is accepted for text detection while embedded NULs fail.
    nul_terminated = b"flag{hello}\x00"
    nul_assessment = assess_extracted_bytes(nul_terminated)
    assert nul_assessment.meaningful is True
    assert nul_assessment.kind == "text"
    assert nul_assessment.size_bytes == len(nul_terminated)

    assert assess_extracted_bytes(b"flag\x00hello").meaningful is False
    assert assess_extracted_bytes(b"flag{hello}\x00\x00").meaningful is False
    assert assess_extracted_bytes(b"\x00").meaningful is False

    # Preserves original trailing-NUL file bytes on disk while still showing preview.
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda argv, cwd=None, timeout=30.0: (
            Path(argv[-1]).write_bytes(nul_terminated),
            _ok_result(),
        )[1],
    )
    res = OutGuessAnalyzer().run(ctx)
    assert res.status == "found"
    assert res.files == ["outguess/payload.txt"]
    assert "flag{hello}" in res.output
    assert (ctx.result_dir / "outguess" / "payload.txt").read_bytes() == nul_terminated


# --- Binary payload signatures ---


@pytest.mark.parametrize(
    ("expected_name", "expected_ext", "payload"),
    [
        ("PNG", ".png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"),
        ("JPEG", ".jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\xff\xd9"),
        ("GIF", ".gif", b"GIF89a\x01\x00\x01\x00\x80\x00\x00"),
        ("PDF", ".pdf", b"%PDF-1.7\n%demo\n%%EOF\n"),
        ("ZIP", ".zip", _build_valid_zip()),
        ("ZIP", ".zip", b"PK\x05\x06" + b"\x00" * 18),
        ("GZIP", ".gz", b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff" + b"\x00" * 10),
        ("7z", ".7z", b"7z\xbc\xaf\x27\x1c\x00\x04\x00\x00\x00\x00"),
        ("RAR", ".rar", b"Rar!\x1a\x07\x00\xcf\x90s\x00\x00"),
        ("RAR", ".rar", b"Rar!\x1a\x07\x01\x00\x00\x00\x00\x00"),
        (
            "ELF",
            ".elf",
            b"\x7fELF\x02\x01\x01\x00" + struct.pack("<Q", 0),
        ),
    ],
)
def test_recognizes_valid_binary_payloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_name: str,
    expected_ext: str,
    payload: bytes,
) -> None:
    sig = detect_binary_signature(payload)
    assert sig is not None
    assert sig.name == expected_name
    assert sig.extension == expected_ext

    ctx = _make_ctx(tmp_path)

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        Path(argv[-1]).write_bytes(payload)
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    result = OutGuessAnalyzer().run(ctx)

    expected_rel = f"outguess/payload{expected_ext}"
    assert result.status == "found"
    assert result.files == [expected_rel]
    assert result.meta["signature"] == expected_name
    assert (ctx.result_dir / expected_rel).read_bytes() == payload


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"\xff\xd8\xff\x01\x00\x00\x00\x00\x00\x00\x00\x00",  # invalid JPEG marker 0x01
        b"\x1f\x8b\x08\xe0" + b"\x00" * 20,  # GZIP reserved flag bits set
        b"\x1f\x8b\x08\x00\x01\x02",  # too short for GZIP frame
        b"\x7fELF\x09\x01\x01\x00" + b"\x00" * 16,  # invalid ELF class 0x09
        b"PK\x03\x04\x14\x00",  # truncated ZIP header
    ],
)
def test_rejects_false_binary_prefixes(bad_bytes: bytes) -> None:
    assert detect_binary_signature(bad_bytes) is None
    assert assess_extracted_bytes(bad_bytes).meaningful is False


# --- Errors, exit codes, timeout, missing files, and password redaction ---


def test_normal_nonzero_no_payload_returns_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path, password="wrong-password")
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda *args, **kwargs: _fail_result(),
    )

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "nothing"
    assert result.files == []
    assert "wrong-password" not in result.summary
    assert "wrong-password" not in result.output
    assert not (ctx.result_dir / "outguess").exists()


def test_corrupt_input_nonzero_exit_returns_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path, password="secret")
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda *args, **kwargs: _fail_result(
            returncode=1,
            stderr="Premature end of JPEG file\nJPEG datastream contains no image\n",
        ),
    )

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "error"
    assert result.files == []
    assert "secret" not in result.output
    assert not (ctx.result_dir / "outguess").exists()


def test_missing_or_non_regular_input_returns_error(tmp_path: Path) -> None:
    res_dir = tmp_path / "results"
    res_dir.mkdir()
    missing_ctx = AnalyzerContext(
        file_path=tmp_path / "missing.jpg",
        result_dir=res_dir,
        mime="image/jpeg",
    )
    assert OutGuessAnalyzer().run(missing_ctx).status == "error"

    dir_path = tmp_path / "not_a_file.jpg"
    dir_path.mkdir()
    dir_ctx = AnalyzerContext(
        file_path=dir_path,
        result_dir=res_dir,
        mime="image/jpeg",
    )
    assert OutGuessAnalyzer().run(dir_ctx).status == "error"


def test_missing_output_file_returns_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda *args, **kwargs: _ok_result(),
    )

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "error"
    assert result.files == []
    assert not (ctx.result_dir / "outguess").exists()


def test_symlink_output_rejected_via_lstat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import stat

    target = tmp_path / "sensitive.txt"
    target.write_text("TARTARUS{must_not_read_symlink_target}", encoding="utf-8")

    # 1. Non-regular directory output must be rejected before reading.
    ctx_dir = _make_ctx(tmp_path / "dir_case")
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda argv, cwd=None, timeout=30.0: (
            Path(argv[-1]).mkdir(),
            _ok_result(),
        )[1],
    )
    dir_result = OutGuessAnalyzer().run(ctx_dir)
    assert dir_result.status == "error"
    assert "symlink or non-regular" in dir_result.summary.lower()
    assert dir_result.files == []
    assert not (ctx_dir.result_dir / "outguess").exists()

    # 2. lstat() returning a symlink mode must reject before opening the target.
    ctx_lnk = _make_ctx(tmp_path / "lnk_case")
    extracted_paths: list[Path] = []
    opened_extracted = 0
    real_os_open = os.open

    def guarded_open(path_arg, *args, **kwargs):
        if Path(path_arg) in extracted_paths:
            nonlocal opened_extracted
            opened_extracted += 1
        return real_os_open(path_arg, *args, **kwargs)

    monkeypatch.setattr("app.analyzers.outguess.os.open", guarded_open)

    def fake_run_with_symlink(
        argv: list[str], cwd=None, timeout: float = 30.0
    ) -> RunResult:
        out_path = Path(argv[-1])
        extracted_paths.append(out_path)
        try:
            out_path.symlink_to(target)
        except OSError:
            # Windows without Developer Mode may disallow os.symlink; emulate symlink lstat.
            out_path.write_bytes(b"TARTARUS{should_never_be_read}")
            real_lstat = Path.lstat

            def fake_lstat(self: Path):
                st = real_lstat(self)
                if self == out_path:
                    return os.stat_result(
                        (
                            stat.S_IFLNK | 0o777,
                            st.st_ino,
                            st.st_dev,
                            st.st_nlink,
                            st.st_uid,
                            st.st_gid,
                            len(str(target)),
                            st.st_atime,
                            st.st_mtime,
                            st.st_ctime,
                        )
                    )
                return st

            monkeypatch.setattr(Path, "lstat", fake_lstat)
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_with_symlink)

    lnk_result = OutGuessAnalyzer().run(ctx_lnk)
    assert lnk_result.status == "error"
    assert "symlink" in lnk_result.summary.lower()
    assert lnk_result.files == []
    assert "must_not_read_symlink_target" not in lnk_result.output
    assert opened_extracted == 0
    assert not (ctx_lnk.result_dir / "outguess").exists()
    assert not _temp_entries(ctx_lnk.result_dir)


def test_oversized_output_rejected_before_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    assert MAX_EXTRACTED_BYTES == 16 * 1024 * 1024
    limit = 64
    monkeypatch.setattr("app.analyzers.outguess.MAX_EXTRACTED_BYTES", limit)

    # Exact limit succeeds.
    ctx_ok = _make_ctx(tmp_path / "exact_limit")
    exact_payload = b"A" * limit
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda argv, cwd=None, timeout=30.0: (
            Path(argv[-1]).write_bytes(exact_payload),
            _ok_result(),
        )[1],
    )
    ok_res = OutGuessAnalyzer().run(ctx_ok)
    assert ok_res.status == "found"
    assert ok_res.files == ["outguess/payload.txt"]
    assert ok_res.meta["size_bytes"] == limit

    # Over limit is rejected via lstat().st_size before opening/reading bytes.
    ctx_big = _make_ctx(tmp_path / "over_limit")
    extracted_paths: list[Path] = []
    opened_extracted = 0
    real_os_open = os.open

    def guarded_open(path_arg, *args, **kwargs):
        if Path(path_arg) in extracted_paths:
            nonlocal opened_extracted
            opened_extracted += 1
        return real_os_open(path_arg, *args, **kwargs)

    monkeypatch.setattr("app.analyzers.outguess.os.open", guarded_open)

    def fake_run_oversized(
        argv: list[str], cwd=None, timeout: float = 30.0
    ) -> RunResult:
        out_path = Path(argv[-1])
        out_path.write_bytes(b"B" * (limit + 1))
        extracted_paths.append(out_path)
        return _ok_result()

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_oversized)

    big_res = OutGuessAnalyzer().run(ctx_big)
    assert big_res.status == "error"
    assert "limit" in big_res.summary.lower()
    assert big_res.files == []
    assert big_res.meta["reason"] == "output_too_large"
    assert big_res.meta["size_bytes"] == limit + 1
    assert big_res.meta["max_bytes"] == limit
    assert opened_extracted == 0
    assert not (ctx_big.result_dir / "outguess").exists()
    assert not _temp_entries(ctx_big.result_dir)


def test_timeout_returns_timeout_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda *args, **kwargs: _timeout_result(),
    )

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "timeout"
    assert result.files == []
    assert not (ctx.result_dir / "outguess").exists()


def test_missing_binary_returns_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path)

    def raise_missing(*args, **kwargs):
        raise FileNotFoundError("outguess")

    monkeypatch.setattr("app.analyzers.outguess.run_tool", raise_missing)

    result = OutGuessAnalyzer().run(ctx)

    assert result.status == "error"
    assert "not installed" in result.summary.lower()
    assert result.files == []


def test_password_is_redacted_from_output_errors_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "UltraSecretPass!42"
    ctx = _make_ctx(tmp_path, password=secret)
    prefix = "A" * (_MAX_PREVIEW_CHARS - 5)
    payload = f"{prefix}{secret} tail"

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        Path(argv[-1]).write_text(payload, encoding="utf-8")
        return _ok_result(stderr=f"debug {secret}")

    monkeypatch.setattr("app.analyzers.outguess.run_tool", fake_run_tool)

    with caplog.at_level(logging.DEBUG):
        result = OutGuessAnalyzer().run(ctx)

    assert result.status == "found"
    assert secret not in result.summary
    assert secret not in result.output
    assert "UltraSecret" not in result.output
    assert secret not in json.dumps(result.meta)
    assert secret not in caplog.text
    assert "[REDA" in result.output
    assert "(truncated)" in result.output

    # Error stderr redaction check
    monkeypatch.setattr(
        "app.analyzers.outguess.run_tool",
        lambda *args, **kwargs: _fail_result(
            returncode=2,
            stderr=f"fatal reading with {secret}",
        ),
    )
    with caplog.at_level(logging.DEBUG):
        err_result = OutGuessAnalyzer().run(ctx)
    assert err_result.status == "error"
    assert secret not in err_result.summary
    assert secret not in err_result.output
    assert secret not in caplog.text


# --- Real outguess binary integration tests (runs when outguess is installed) ---


@pytest.mark.skipif(
    shutil.which("outguess") is None, reason="outguess is not installed"
)
def test_real_outguess_text_with_and_without_password(tmp_path: Path) -> None:
    import subprocess

    cover = tmp_path / "cover.jpg"
    _create_real_jpeg(cover)

    payload_file = tmp_path / "secret.txt"
    secret_text = b"TARTARUS{real_outguess_text_verified}\n"
    payload_file.write_bytes(secret_text)

    stego_pw = tmp_path / "stego_pw.jpg"
    proc_pw = subprocess.run(
        [
            "outguess",
            "-k",
            "hunter2",
            "-d",
            str(payload_file),
            str(cover),
            str(stego_pw),
        ],
        capture_output=True,
        check=True,
    )
    assert proc_pw.returncode == 0

    stego_nopw = tmp_path / "stego_nopw.jpg"
    proc_nopw = subprocess.run(
        ["outguess", "-d", str(payload_file), str(cover), str(stego_nopw)],
        capture_output=True,
        check=True,
    )
    assert proc_nopw.returncode == 0

    res_pw = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_pw,
            result_dir=tmp_path / "res_pw",
            mime="image/jpeg",
            password="hunter2",
        )
    )
    assert res_pw.status == "found"
    assert res_pw.files == ["outguess/payload.txt"]
    assert "hunter2" not in res_pw.summary
    assert "hunter2" not in res_pw.output
    assert (
        tmp_path / "res_pw" / "outguess" / "payload.txt"
    ).read_bytes() == secret_text

    res_nopw = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_nopw,
            result_dir=tmp_path / "res_nopw",
            mime="image/jpeg",
            password=None,
        )
    )
    assert res_nopw.status == "found"
    assert res_nopw.files == ["outguess/payload.txt"]
    assert (
        tmp_path / "res_nopw" / "outguess" / "payload.txt"
    ).read_bytes() == secret_text

    # Wrong passwords or missing password against password-protected stego image.
    for wrong_pw in (None, "wrong-key-1", "wrong-key-2"):
        res_dir = tmp_path / f"res_stego_wrong_{wrong_pw or 'none'}"
        res_wrong = OutGuessAnalyzer().run(
            AnalyzerContext(
                file_path=stego_pw,
                result_dir=res_dir,
                mime="image/jpeg",
                password=wrong_pw,
            )
        )
        assert res_wrong.status == "nothing"
        assert res_wrong.files == []
        assert "TARTARUS{real_outguess_text_verified}" not in res_wrong.output
        assert not _temp_entries(res_dir)

    # Clean cover image with and without passwords must also report nothing.
    for cover_pw in (None, "wrong-key-1"):
        res_dir = tmp_path / f"res_cover_{cover_pw or 'none'}"
        res_clean = OutGuessAnalyzer().run(
            AnalyzerContext(
                file_path=cover,
                result_dir=res_dir,
                mime="image/jpeg",
                password=cover_pw,
            )
        )
        assert res_clean.status == "nothing"
        assert res_clean.files == []
        assert not _temp_entries(res_dir)


@pytest.mark.skipif(
    shutil.which("outguess") is None, reason="outguess is not installed"
)
def test_real_outguess_extracts_worker_sha256_bin_uploads(tmp_path: Path) -> None:
    import subprocess

    cover = tmp_path / "cover.jpg"
    _create_real_jpeg(cover)

    secret_text = b"TARTARUS{worker_bin_upload_verified}\n"
    payload_file = tmp_path / "secret.txt"
    payload_file.write_bytes(secret_text)

    stego_pw_jpg = tmp_path / "stego_pw.jpg"
    subprocess.run(
        [
            "outguess",
            "-k",
            "hunter2",
            "-d",
            str(payload_file),
            str(cover),
            str(stego_pw_jpg),
        ],
        capture_output=True,
        check=True,
    )
    stego_pw_bytes = stego_pw_jpg.read_bytes()
    stego_pw_bin = tmp_path / f"{hashlib.sha256(stego_pw_bytes).hexdigest()}.bin"
    stego_pw_bin.write_bytes(stego_pw_bytes)

    res_pw_dir = tmp_path / "res_pw_bin"
    res_pw = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_pw_bin,
            result_dir=res_pw_dir,
            mime="image/jpeg",
            password="hunter2",
        )
    )
    assert res_pw.status == "found"
    assert res_pw.files == ["outguess/payload.txt"]
    assert (res_pw_dir / "outguess" / "payload.txt").read_bytes() == secret_text
    assert not _temp_entries(res_pw_dir)

    stego_nopw_jpg = tmp_path / "stego_nopw.jpg"
    subprocess.run(
        ["outguess", "-d", str(payload_file), str(cover), str(stego_nopw_jpg)],
        capture_output=True,
        check=True,
    )
    stego_nopw_bytes = stego_nopw_jpg.read_bytes()
    stego_nopw_bin = tmp_path / f"{hashlib.sha256(stego_nopw_bytes).hexdigest()}.bin"
    stego_nopw_bin.write_bytes(stego_nopw_bytes)

    res_nopw_dir = tmp_path / "res_nopw_bin"
    res_nopw = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_nopw_bin,
            result_dir=res_nopw_dir,
            mime="image/jpeg",
            password=None,
        )
    )
    assert res_nopw.status == "found"
    assert res_nopw.files == ["outguess/payload.txt"]
    assert (res_nopw_dir / "outguess" / "payload.txt").read_bytes() == secret_text
    assert not _temp_entries(res_nopw_dir)

    # Wrong password on passworded .bin upload must return nothing cleanly.
    res_wrong_dir = tmp_path / "res_wrong_bin"
    res_wrong = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_pw_bin,
            result_dir=res_wrong_dir,
            mime="image/jpeg",
            password="wrong-key",
        )
    )
    assert res_wrong.status == "nothing"
    assert res_wrong.files == []
    assert not _temp_entries(res_wrong_dir)


@pytest.mark.skipif(
    shutil.which("outguess") is None, reason="outguess is not installed"
)
def test_real_outguess_binary_zip_and_corrupt_jpeg(tmp_path: Path) -> None:
    import subprocess

    cover = tmp_path / "cover.jpg"
    _create_real_jpeg(cover)

    zip_bytes = _build_valid_zip("clue.txt", b"TARTARUS{real_outguess_zip}")
    zip_in = tmp_path / "clue.zip"
    zip_in.write_bytes(zip_bytes)

    stego_zip = tmp_path / "stego_zip.jpg"
    subprocess.run(
        ["outguess", "-k", "zippass", "-d", str(zip_in), str(cover), str(stego_zip)],
        capture_output=True,
        check=True,
    )

    res_zip = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=stego_zip,
            result_dir=tmp_path / "res_zip",
            mime="image/jpeg",
            password="zippass",
        )
    )
    assert res_zip.status == "found"
    assert res_zip.files == ["outguess/payload.zip"]
    assert res_zip.meta["signature"] == "ZIP"
    assert (tmp_path / "res_zip" / "outguess" / "payload.zip").read_bytes() == zip_bytes

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"\xff\xd8\xff\xe0broken_jpeg_data")
    res_corrupt = OutGuessAnalyzer().run(
        AnalyzerContext(
            file_path=corrupt,
            result_dir=tmp_path / "res_corrupt",
            mime="image/jpeg",
        )
    )
    assert res_corrupt.status == "error"
    assert res_corrupt.files == []
