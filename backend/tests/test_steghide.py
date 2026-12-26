"""Tests for the steghide analyzer plugin."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import pytest

from app.analyzers import AnalyzerContext, get_default_registry
from app.analyzers.steghide import _MAX_PREVIEW_CHARS, SteghideAnalyzer
from app.utils.runner import RunResult

_SAMPLES_DIR = Path(__file__).resolve().parents[2] / "samples" / "steghide"


def _make_ctx(
    tmp_path: Path,
    *,
    mime: str = "image/jpeg",
    password: str | None = None,
    filename: str = "sample.jpg",
    content: bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32,
) -> AnalyzerContext:
    img = tmp_path / filename
    img.write_bytes(content)
    res_dir = tmp_path / "results"
    res_dir.mkdir(exist_ok=True)
    return AnalyzerContext(
        file_path=img,
        result_dir=res_dir,
        mime=mime,
        password=password,
        submission_id="sub-steghide-1",
    )


def _ok_result(stdout: str = "", stderr: str = "") -> RunResult:
    return RunResult(
        returncode=0,
        stdout=stdout,
        stderr=stderr,
        truncated=False,
        timed_out=False,
    )


def _fail_result(stderr: str = "steghide: could not extract any data with that passphrase!") -> RunResult:
    return RunResult(
        returncode=1,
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


def _discover_samples() -> list[tuple[Path, Path]]:
    pairs: list[tuple[Path, Path]] = []
    if not _SAMPLES_DIR.is_dir():
        return pairs
    for meta_path in sorted(_SAMPLES_DIR.glob("*.json")):
        for ext in (".jpg", ".jpeg", ".bmp"):
            image_path = meta_path.with_suffix(ext)
            if image_path.is_file():
                pairs.append((image_path, meta_path))
                break
    return pairs


def test_steghide_is_registered() -> None:
    registry = get_default_registry()
    assert "steghide" in registry
    analyzer = registry.get("steghide")
    assert isinstance(analyzer, SteghideAnalyzer)
    assert analyzer.needs_password is False


def test_supported_mimes_and_no_password_skip(tmp_path: Path) -> None:
    analyzer = SteghideAnalyzer()
    assert analyzer.skip_reason(_make_ctx(tmp_path, mime="image/jpeg", password=None)) is None
    assert analyzer.skip_reason(_make_ctx(tmp_path, mime="image/bmp", filename="a.bmp", password=None)) is None
    assert analyzer.skip_reason(_make_ctx(tmp_path, mime="image/png", filename="a.png", password="pw")) is not None


def test_extract_with_correct_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="secret value")
    calls: list[list[str]] = []

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        calls.append(argv)
        if argv[1] == "info":
            return _ok_result(stdout="embedded data info")
        if argv[1] == "extract":
            out_path = Path(argv[argv.index("-xf") + 1])
            out_path.write_text("TARTARUS{demo_flag}\n", encoding="utf-8")
            return _ok_result()
        raise AssertionError(f"Unexpected argv: {argv}")

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert result.files == ["steghide/payload"]
    assert "TARTARUS{demo_flag}" in result.output
    assert result.meta == {"size_bytes": len(b"TARTARUS{demo_flag}\n"), "preview_available": True}
    assert (ctx.result_dir / "steghide" / "payload").read_bytes() == b"TARTARUS{demo_flag}\n"

    # Passphrase must be passed intact as its own argv item.
    assert calls[0][:2] == ["steghide", "info"]
    assert calls[0][calls[0].index("-p") + 1] == "secret value"
    assert calls[1][:2] == ["steghide", "extract"]
    assert calls[1][calls[1].index("-p") + 1] == "secret value"
    assert Path(calls[0][2]).is_absolute()
    assert Path(calls[1][calls[1].index("-sf") + 1]).is_absolute()
    assert Path(calls[1][calls[1].index("-xf") + 1]).is_absolute()


def test_extract_with_empty_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password=None)
    tried_passwords: list[str] = []

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        tried_passwords.append(argv[argv.index("-p") + 1])
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text("empty-pass-payload", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert tried_passwords == ["", ""]
    assert "empty-pass-payload" in result.output


def test_fallback_to_empty_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="wrong-password")
    attempts: list[tuple[str, str]] = []

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        pw = argv[argv.index("-p") + 1]
        attempts.append((argv[1], pw))
        if pw == "wrong-password":
            return _fail_result()
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text("found-with-empty", encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert attempts == [("info", "wrong-password"), ("info", ""), ("extract", "")]
    assert "found-with-empty" in result.output


def test_wrong_password_returns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="bad-password")
    monkeypatch.setattr("app.analyzers.steghide.run_tool", lambda *args, **kwargs: _fail_result())

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "nothing"
    assert result.files == []
    assert not (ctx.result_dir / "steghide").exists()


def test_password_is_not_exposed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "SuperSecret!123"
    ctx = _make_ctx(tmp_path, password=secret)

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        if argv[1] == "info":
            return _ok_result(stdout=f"echo {secret}")
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text(f"payload leaked {secret} here", encoding="utf-8")
        return _ok_result(stderr=f"debug {secret}")

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    with caplog.at_level(logging.DEBUG):
        result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert secret not in result.summary
    assert secret not in result.output
    assert secret not in json.dumps(result.meta)
    assert secret not in caplog.text
    assert "[REDACTED]" in result.output


def test_binary_payload_has_no_text_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="pw")
    raw = b"\x89PNG\r\n\x1a\n\x00\x00\x00\xff\xfe"

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_bytes(raw)
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert result.meta == {"size_bytes": len(raw), "preview_available": False}
    assert "text preview unavailable" in result.output.lower()
    assert (ctx.result_dir / "steghide" / "payload").read_bytes() == raw


def test_long_preview_is_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="pw")
    long_text = "A" * (_MAX_PREVIEW_CHARS + 500)

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text(long_text, encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert "(truncated)" in result.output
    assert long_text not in result.output


def test_timeout_returns_timeout_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="pw")
    monkeypatch.setattr("app.analyzers.steghide.run_tool", lambda *args, **kwargs: _timeout_result())

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "timeout"


def test_password_redaction_across_preview_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "BOUNDARY_SECRET_TOKEN_98765"
    ctx = _make_ctx(tmp_path, password=secret)
    prefix = "A" * (_MAX_PREVIEW_CHARS - 5)
    payload = f"{prefix}{secret} trailing text"

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text(payload, encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert secret not in result.output
    assert "BOUNDARY" not in result.output
    assert "[REDA" in result.output
    assert "(truncated)" in result.output
    assert result.meta == {"size_bytes": len(payload.encode("utf-8")), "preview_available": True}


def test_truncated_utf8_preview_is_still_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _make_ctx(tmp_path, password="pw")
    # '€' is 3 bytes in UTF-8, so an 8000-byte bounded read cuts mid-character.
    payload = "€" * 3000

    def fake_run_tool(argv: list[str], cwd=None, timeout: float = 30.0) -> RunResult:
        if argv[1] == "info":
            return _ok_result()
        out_path = Path(argv[argv.index("-xf") + 1])
        out_path.write_text(payload, encoding="utf-8")
        return _ok_result()

    monkeypatch.setattr("app.analyzers.steghide.run_tool", fake_run_tool)

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert result.meta == {"size_bytes": len(payload.encode("utf-8")), "preview_available": True}
    assert "€" in result.output
    assert "(truncated)" in result.output


def test_missing_output_file_returns_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _make_ctx(tmp_path, password="pw")
    monkeypatch.setattr("app.analyzers.steghide.run_tool", lambda *args, **kwargs: _ok_result())

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "error"
    assert result.summary == "Steghide reported success but produced no output file"
    assert result.files == []
    assert not (ctx.result_dir / "steghide").exists()


def test_missing_file_and_corrupt_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    res_dir = tmp_path / "results"
    res_dir.mkdir()
    missing_ctx = AnalyzerContext(
        file_path=tmp_path / "does_not_exist.jpg",
        result_dir=res_dir,
        mime="image/jpeg",
    )
    assert SteghideAnalyzer().run(missing_ctx).status == "error"

    ctx = _make_ctx(tmp_path, password="secret")
    monkeypatch.setattr(
        "app.analyzers.steghide.run_tool",
        lambda *args, **kwargs: _fail_result(stderr="steghide: could not open the file"),
    )
    error_result = SteghideAnalyzer().run(ctx)
    assert error_result.status == "error"
    assert "secret" not in error_result.summary
    assert "secret" not in error_result.output


@pytest.mark.skipif(shutil.which("steghide") is None, reason="steghide is not installed")
@pytest.mark.parametrize(
    ("image_path", "meta_path"),
    _discover_samples(),
    ids=lambda path: path.name if isinstance(path, Path) else str(path),
)
def test_extracts_repo_samples(tmp_path: Path, image_path: Path, meta_path: Path) -> None:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    password = meta.get("password") or None
    expected_flag = meta.get("flag")
    mime = "image/bmp" if image_path.suffix.lower() == ".bmp" else "image/jpeg"

    res_dir = tmp_path / "results"
    res_dir.mkdir()
    ctx = AnalyzerContext(
        file_path=image_path,
        result_dir=res_dir,
        mime=mime,
        password=password,
        submission_id=f"sample-{image_path.stem}",
    )

    result = SteghideAnalyzer().run(ctx)

    assert result.status == "found"
    assert result.files == ["steghide/payload"]
    extracted_path = res_dir / result.files[0]
    assert extracted_path.is_file()
    if password:
        assert password not in result.summary
        assert password not in result.output
        assert password not in json.dumps(result.meta)
    if expected_flag:
        assert expected_flag in extracted_path.read_text(encoding="utf-8", errors="replace")
