"""Tests for the analyzer plugin contract, auto-discovery registry, and example plugin."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.analyzers import (
    AnalyzerContext,
    AnalyzerRegistry,
    AnalyzerResult,
    BaseAnalyzer,
    discover_analyzers,
    get_default_registry,
    register_analyzer,
    run_analyzer,
)
from app.analyzers.file_size import FileSizeAnalyzer
from app.utils.runner import run_tool


def _make_ctx(
    tmp_path: Path,
    *,
    mime: str = "image/png",
    deep: bool = False,
    password: str | None = None,
    content: bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
) -> AnalyzerContext:
    img = tmp_path / "sample.png"
    img.write_bytes(content)
    res_dir = tmp_path / "results"
    res_dir.mkdir(exist_ok=True)
    return AnalyzerContext(
        file_path=img,
        result_dir=res_dir,
        mime=mime,
        deep=deep,
        password=password,
        submission_id="sub-123",
    )


class _PngOnlyAnalyzer(BaseAnalyzer):
    name = "png_only"
    label = "PNG Only"
    supported_mimes = frozenset({"image/png"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="found", summary="PNG chunk detected")


class _DeepStegAnalyzer(BaseAnalyzer):
    name = "deep_steg"
    label = "Deep Steg"
    supported_mimes = frozenset({"image/png", "image/jpeg"})
    deep_only = True

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="nothing", summary="No hidden payload")


class _PasswordAnalyzer(BaseAnalyzer):
    name = "pass_tool"
    label = "Passphrase Tool"
    supported_mimes = frozenset({"image/*"})
    needs_password = True

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="found", summary="Extracted archive")


class _CatchAllAnalyzer(BaseAnalyzer):
    name = "catch_all"
    label = "Catch All"
    supported_mimes = frozenset({"*/*"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="nothing", summary="Checked")


@register_analyzer
class _CrashAnalyzer(BaseAnalyzer):
    name = "crasher"
    label = "Crasher"
    supported_mimes = frozenset({"image/*"})
    needs_password = True

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        raise RuntimeError(f"failed using {ctx.password}")


class _TimeoutAnalyzer(BaseAnalyzer):
    name = "slow_tool"
    label = "Slow Tool"
    supported_mimes = frozenset({"image/*"})
    timeout = 2.5

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        raise subprocess.TimeoutExpired(cmd=["tool"], timeout=2.5)


class _InfiniteLoopAnalyzer(BaseAnalyzer):
    name = "infinite_loop"
    label = "Infinite Loop"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.5

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        while True:
            pass


class _SlowCliAnalyzer(BaseAnalyzer):
    name = "slow_cli"
    label = "Slow CLI"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.8

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        (ctx.result_dir / "analyzer.pid").write_text(str(os.getpid()), encoding="utf-8")
        cli_pid_file = ctx.result_dir / "cli.pid"
        cli_script = (
            "import os, pathlib, time; "
            f"pathlib.Path({str(cli_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "time.sleep(30.0)"
        )
        run_tool([sys.executable, "-c", cli_script], timeout=30.0)
        return AnalyzerResult(status="nothing", summary="unreachable")


class _LongLabelCrashAnalyzer(BaseAnalyzer):
    name = "long_label_crash"
    label = "L" * 600
    supported_mimes = frozenset({"image/*"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        raise RuntimeError("boom")


class _LongLabelTimeoutAnalyzer(BaseAnalyzer):
    name = "long_label_timeout"
    label = "T" * 600
    supported_mimes = frozenset({"image/*"})
    timeout = 0.4

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        time.sleep(10.0)
        return AnalyzerResult(status="nothing", summary="unreachable")


class _LongLabelInvalidReturnAnalyzer(BaseAnalyzer):
    name = "long_label_invalid"
    label = "I" * 600
    supported_mimes = frozenset({"image/*"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return "not-an-analyzer-result"  # type: ignore[return-value]


def test_context_redacts_password_in_repr(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path, password="super-secret-passphrase")
    assert "super-secret-passphrase" not in repr(ctx)
    assert ctx.password == "super-secret-passphrase"


def test_analyzer_result_validation_and_tool_result_bridge() -> None:
    res = AnalyzerResult(
        status="found",
        summary="  Found hidden ZIP  ",
        output="offset 1024",
        files=["bitplanes/r0.png"],
        meta={"offset": 1024},
    )
    assert res.summary == "Found hidden ZIP"

    tool_res = res.to_tool_result(
        submission_id="sub-1",
        tool="binwalk",
        duration_ms=42,
    )
    assert tool_res.status == "ok"
    assert tool_res.output["analyzer_status"] == "found"
    assert tool_res.output["text"] == "offset 1024"
    assert tool_res.output["meta"] == {"offset": 1024}
    assert tool_res.files == ["bitplanes/r0.png"]

    timeout_tool = AnalyzerResult(
        status="timeout", summary="Timed out"
    ).to_tool_result(submission_id="sub-1", tool="zsteg", duration_ms=30000)
    assert timeout_tool.status == "error"
    assert timeout_tool.output["analyzer_status"] == "timeout"

    skipped_tool = AnalyzerResult(
        status="skipped", summary="Requires deep analysis mode"
    ).to_tool_result(submission_id="sub-1", tool="zsteg", duration_ms=0)
    assert skipped_tool.status == "skipped"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "unknown", "summary": "bad"},
        {"status": "found", "summary": "   "},
        {"status": "found", "summary": "ok", "files": [""]},
        {"status": "found", "summary": "ok", "files": ["../escape.png"]},
        {"status": "found", "summary": "ok", "files": ["/etc/passwd"]},
        {"status": "found", "summary": "ok", "files": ["."]},
        {"status": "found", "summary": "ok", "files": ["./"]},
        {"status": "found", "summary": "ok", "files": ["C:/windows/system32"]},
        {"status": "found", "summary": "ok", "files": ["./C:/out.png"]},
        {"status": "found", "summary": "ok", "files": ["././D:\\secret.txt"]},
        {"status": "found", "summary": "ok", "extra_field": 1},
    ],
)
def test_analyzer_result_rejects_invalid_payloads(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AnalyzerResult(**kwargs)  # type: ignore[arg-type]


def test_mime_matching_exact_wildcard_case_and_parameters() -> None:
    assert _PngOnlyAnalyzer.supports_mime("image/png")
    assert _PngOnlyAnalyzer.supports_mime("IMAGE/PNG; charset=binary")
    assert not _PngOnlyAnalyzer.supports_mime("image/jpeg")
    assert not _PngOnlyAnalyzer.supports_mime("not-a-mime")

    assert _PasswordAnalyzer.supports_mime("image/webp")
    assert not _PasswordAnalyzer.supports_mime("application/pdf")

    assert _CatchAllAnalyzer.supports_mime("application/octet-stream")


def test_skip_reason_respects_mime_deep_and_password(tmp_path: Path) -> None:
    png_ctx = _make_ctx(tmp_path, mime="image/png", deep=False, password=None)
    jpg_ctx = _make_ctx(tmp_path, mime="image/jpeg", deep=True, password="pw")
    deep_ctx = _make_ctx(tmp_path, mime="image/png", deep=True, password="pw")

    assert _PngOnlyAnalyzer().skip_reason(png_ctx) is None
    assert "Unsupported MIME" in (_PngOnlyAnalyzer().skip_reason(jpg_ctx) or "")

    assert "deep" in (_DeepStegAnalyzer().skip_reason(png_ctx) or "").lower()
    assert _DeepStegAnalyzer().skip_reason(deep_ctx) is None

    assert "passphrase" in (_PasswordAnalyzer().skip_reason(png_ctx) or "").lower()
    assert _PasswordAnalyzer().skip_reason(deep_ctx) is None


def test_registry_select_and_plan(tmp_path: Path) -> None:
    registry = AnalyzerRegistry()
    registry.register(_PngOnlyAnalyzer)
    registry.register(_DeepStegAnalyzer)
    registry.register(_PasswordAnalyzer)

    shallow_ctx = _make_ctx(tmp_path, mime="image/png", deep=False, password=None)
    assert [a.name for a in registry.select(shallow_ctx)] == ["png_only"]

    plan = {p.analyzer.name: p for p in registry.plan(shallow_ctx)}
    assert plan["png_only"].should_run
    assert plan["png_only"].skipped is None
    assert not plan["deep_steg"].should_run
    assert plan["deep_steg"].skipped is not None
    assert plan["deep_steg"].skipped.status == "skipped"
    assert not plan["pass_tool"].should_run
    assert plan["pass_tool"].skipped is not None
    assert plan["pass_tool"].skipped.status == "skipped"

    full_ctx = _make_ctx(tmp_path, mime="image/png", deep=True, password="secret")
    assert [a.name for a in registry.select(full_ctx)] == [
        "deep_steg",
        "pass_tool",
        "png_only",
    ]


def test_registry_rejects_invalid_and_duplicate_analyzers() -> None:
    class _BadName(BaseAnalyzer):
        name = "Bad Name!"
        label = "Bad"
        supported_mimes = frozenset({"image/png"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _DotName(BaseAnalyzer):
        name = ".."
        label = "Dot"
        supported_mimes = frozenset({"image/png"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _EmptyLabel(BaseAnalyzer):
        name = "empty_label"
        label = "   "
        supported_mimes = frozenset({"image/png"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _NoMimes(BaseAnalyzer):
        name = "no_mimes"
        label = "No Mimes"
        supported_mimes = frozenset()

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _BadMime(BaseAnalyzer):
        name = "bad_mime"
        label = "Bad Mime"
        supported_mimes = frozenset({"not_a_mime"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _UnsupportedWildcardMime(BaseAnalyzer):
        name = "wildcard_subtype"
        label = "Wildcard Subtype"
        supported_mimes = frozenset({"*/png"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _NanTimeout(BaseAnalyzer):
        name = "nan_timeout"
        label = "NaN Timeout"
        supported_mimes = frozenset({"image/png"})
        timeout = float("nan")

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _BoolTimeout(BaseAnalyzer):
        name = "bool_timeout"
        label = "Bool Timeout"
        supported_mimes = frozenset({"image/png"})
        timeout = True

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _StringNeedsPassword(BaseAnalyzer):
        name = "str_needs_pw"
        label = "Str Needs Password"
        supported_mimes = frozenset({"image/png"})
        needs_password = "false"  # type: ignore[assignment]

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _StringDeepOnly(BaseAnalyzer):
        name = "str_deep_only"
        label = "Str Deep Only"
        supported_mimes = frozenset({"image/png"})
        deep_only = "no"  # type: ignore[assignment]

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    class _AbstractIncomplete(BaseAnalyzer):
        name = "incomplete"
        label = "Incomplete"
        supported_mimes = frozenset({"image/png"})

    class _DuplicatePng(BaseAnalyzer):
        name = "png_only"
        label = "Duplicate PNG"
        supported_mimes = frozenset({"image/png"})

        def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
            return AnalyzerResult(status="nothing", summary="ok")

    registry = AnalyzerRegistry()
    for bad_cls in (
        _BadName,
        _DotName,
        _EmptyLabel,
        _NoMimes,
        _BadMime,
        _UnsupportedWildcardMime,
        _NanTimeout,
        _BoolTimeout,
    ):
        with pytest.raises(ValueError):
            registry.register(bad_cls)

    for bad_type_cls in (_AbstractIncomplete, _StringNeedsPassword, _StringDeepOnly):
        with pytest.raises(TypeError):
            registry.register(bad_type_cls)

    registry.register(_PngOnlyAnalyzer)
    # Re-registering the exact same class is idempotent.
    registry.register(_PngOnlyAnalyzer)
    # A different class with the same name fails fast.
    with pytest.raises(ValueError, match="Duplicate analyzer name"):
        registry.register(_DuplicatePng)


def test_auto_discovery_finds_new_plugin_file_without_core_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "demo_plugins"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "_helper.py").write_text(
        "from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer\n"
        "class _Ignored(BaseAnalyzer):\n"
        "    name = 'ignored'\n"
        "    label = 'Ignored'\n"
        "    supported_mimes = frozenset({'image/png'})\n"
        "    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:\n"
        "        return AnalyzerResult(status='nothing', summary='ignored')\n",
        encoding="utf-8",
    )
    (pkg_dir / "entropy.py").write_text(
        "from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer\n"
        "from app.analyzers.registry import register_analyzer\n"
        "@register_analyzer\n"
        "class EntropyAnalyzer(BaseAnalyzer):\n"
        "    name = 'entropy'\n"
        "    label = 'Entropy'\n"
        "    supported_mimes = frozenset({'image/*'})\n"
        "    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:\n"
        "        return AnalyzerResult(status='found', summary='High entropy')\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    discovered = discover_analyzers("demo_plugins")
    assert [a.name for a in discovered] == ["entropy"]

    # Adding a second file requires zero core changes.
    (pkg_dir / "strings_check.py").write_text(
        "from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer\n"
        "class StringsAnalyzer(BaseAnalyzer):\n"
        "    name = 'strings_check'\n"
        "    label = 'Strings'\n"
        "    supported_mimes = frozenset({'image/png'})\n"
        "    deep_only = True\n"
        "    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:\n"
        "        return AnalyzerResult(status='nothing', summary='None')\n",
        encoding="utf-8",
    )
    discovered_after = discover_analyzers("demo_plugins")
    assert [a.name for a in discovered_after] == ["entropy", "strings_check"]


def test_default_registry_discovers_file_size_analyzer() -> None:
    get_default_registry.cache_clear()
    registry = get_default_registry()
    assert "file_size" in registry
    assert isinstance(registry.get("file_size"), FileSizeAnalyzer)


def test_run_analyzer_handles_timeout_and_hides_password_on_crash(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = _make_ctx(tmp_path, password="top-secret-password-999")
    with caplog.at_level(logging.WARNING):
        crash_res = run_analyzer(_CrashAnalyzer(), ctx)
        timeout_res = run_analyzer(_TimeoutAnalyzer(), ctx)

    assert crash_res.status == "error"
    assert "top-secret-password-999" not in crash_res.summary
    assert "top-secret-password-999" not in caplog.text

    assert timeout_res.status == "timeout"
    assert "2.5s" in timeout_res.summary


def test_run_analyzer_enforces_timeout_on_hanging_python_analyzer(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    started = time.monotonic()
    res = run_analyzer(_InfiniteLoopAnalyzer(), ctx)
    elapsed = time.monotonic() - started

    assert res.status == "timeout"
    assert "0.5s" in res.summary
    assert elapsed < 5.0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_run_analyzer_timeout_terminates_actual_run_tool_cli_process(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    started = time.monotonic()
    res = run_analyzer(_SlowCliAnalyzer(), ctx)
    elapsed = time.monotonic() - started

    assert res.status == "timeout"
    assert "0.8s" in res.summary
    assert elapsed < 5.0

    analyzer_pid = int((ctx.result_dir / "analyzer.pid").read_text(encoding="utf-8"))
    cli_pid = int((ctx.result_dir / "cli.pid").read_text(encoding="utf-8"))
    assert analyzer_pid != cli_pid
    assert not _pid_alive(analyzer_pid)
    assert not _pid_alive(cli_pid)


def test_run_analyzer_bounds_generated_summaries_for_long_labels(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)

    crash_res = run_analyzer(_LongLabelCrashAnalyzer(), ctx)
    timeout_res = run_analyzer(_LongLabelTimeoutAnalyzer(), ctx)
    invalid_res = run_analyzer(_LongLabelInvalidReturnAnalyzer(), ctx)

    for res, expected_status in (
        (crash_res, "error"),
        (timeout_res, "timeout"),
        (invalid_res, "error"),
    ):
        assert res.status == expected_status
        assert 1 <= len(res.summary) <= 500


def test_file_size_analyzer_regular_empty_missing_and_directory(
    tmp_path: Path,
) -> None:
    analyzer = FileSizeAnalyzer()

    # Regular file
    ctx = _make_ctx(tmp_path, content=b"x" * 2048)
    result = analyzer.run(ctx)
    assert result.status == "nothing"
    assert result.meta["size_bytes"] == 2048
    assert result.meta["human_size"] == "2.00 KB"
    assert "2048 bytes" in result.summary

    # Empty file
    empty_ctx = _make_ctx(tmp_path, content=b"")
    empty_res = analyzer.run(empty_ctx)
    assert empty_res.status == "nothing"
    assert empty_res.meta["size_bytes"] == 0
    assert empty_res.meta["human_size"] == "0 B"

    # Missing file
    missing_ctx = AnalyzerContext(
        file_path=tmp_path / "does_not_exist.png",
        result_dir=tmp_path / "results",
        mime="image/png",
    )
    missing_res = analyzer.run(missing_ctx)
    assert missing_res.status == "error"

    # Directory instead of regular file
    dir_ctx = AnalyzerContext(
        file_path=tmp_path,
        result_dir=tmp_path / "results",
        mime="image/png",
    )
    dir_res = analyzer.run(dir_ctx)
    assert dir_res.status == "error"
