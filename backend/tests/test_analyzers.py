"""Tests for the analyzer plugin contract, auto-discovery registry, and example plugin."""

from __future__ import annotations

import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time
from multiprocessing.connection import Connection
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


class _BrokenSupportsMimeAnalyzer(BaseAnalyzer):
    name = "broken_mime_check"
    label = "Broken Mime Check"
    supported_mimes = frozenset({"image/*"})

    @classmethod
    def supports_mime(cls, mime: str) -> bool:
        raise RuntimeError(f"broken supports_mime for {mime}")

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="nothing", summary="unreachable")


class _BrokenSkipReasonAnalyzer(BaseAnalyzer):
    name = "broken_skip_reason"
    label = "Broken Skip Reason"
    supported_mimes = frozenset({"image/*"})

    def skip_reason(self, ctx: AnalyzerContext) -> str | None:
        raise ValueError(f"bad eligibility check: {ctx.password}")

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(status="nothing", summary="unreachable")


class _DelayedWriteDescendantAnalyzer(BaseAnalyzer):
    name = "delayed_write_descendant"
    label = "Delayed Write Descendant"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.25

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        pid_file = ctx.result_dir / "descendant.pid"
        late_file = ctx.result_dir / "late_write.txt"
        script = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8'); "
            "time.sleep(0.6); "
            f"pathlib.Path({str(late_file)!r}).write_text('should-not-exist', encoding='utf-8')"
        )
        subprocess.Popen([sys.executable, "-c", script], shell=False)
        time.sleep(5.0)
        return AnalyzerResult(status="nothing", summary="unreachable")


class _StatePolluterAnalyzer(BaseAnalyzer):
    name = "state_polluter"
    label = "State Polluter"
    supported_mimes = frozenset({"image/*"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        os.environ["TARTARUS_POLLUTED_ENV"] = "leaked"
        os.chdir(ctx.result_dir)
        return AnalyzerResult(status="found", summary="Mutated local process state")


class _StateObserverAnalyzer(BaseAnalyzer):
    name = "state_observer"
    label = "State Observer"
    supported_mimes = frozenset({"image/*"})

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        return AnalyzerResult(
            status="nothing",
            summary="Observed clean process state",
            meta={
                "env_leaked": "TARTARUS_POLLUTED_ENV" in os.environ,
                "cwd": os.getcwd(),
            },
        )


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


def test_eligibility_exception_is_isolated_across_select_plan_and_run_analyzer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    registry = AnalyzerRegistry()
    registry.register(_BrokenSupportsMimeAnalyzer)
    registry.register(_BrokenSkipReasonAnalyzer)
    registry.register(_PngOnlyAnalyzer)

    ctx = _make_ctx(tmp_path, mime="image/png", password="super-secret-value")

    with caplog.at_level(logging.ERROR):
        selected = registry.select(ctx)
        assert [a.name for a in selected] == ["png_only"]

        plan = {item.analyzer.name: item for item in registry.plan(ctx)}
        assert not plan["broken_mime_check"].should_run
        assert plan["broken_mime_check"].skipped is not None
        assert plan["broken_mime_check"].skipped.status == "error"
        assert "RuntimeError" in plan["broken_mime_check"].skipped.summary

        assert not plan["broken_skip_reason"].should_run
        assert plan["broken_skip_reason"].skipped is not None
        assert plan["broken_skip_reason"].skipped.status == "error"
        assert "ValueError" in plan["broken_skip_reason"].skipped.summary
        assert "super-secret-value" not in plan["broken_skip_reason"].skipped.summary

        assert plan["png_only"].should_run
        assert plan["png_only"].skipped is None

        broken_mime_res = run_analyzer(_BrokenSupportsMimeAnalyzer(), ctx)
        broken_skip_res = run_analyzer(_BrokenSkipReasonAnalyzer(), ctx)
        healthy_res = run_analyzer(selected[0], ctx)

    assert broken_mime_res.status == "error"
    assert "RuntimeError" in broken_mime_res.summary
    assert broken_skip_res.status == "error"
    assert "ValueError" in broken_skip_res.summary
    assert "super-secret-value" not in broken_skip_res.summary
    assert "super-secret-value" not in caplog.text
    assert healthy_res.status == "found"
    assert healthy_res.summary == "PNG chunk detected"


def test_run_analyzer_sigkills_surviving_descendant_and_stops_delayed_write(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    res = run_analyzer(_DelayedWriteDescendantAnalyzer(), ctx)
    time.sleep(0.6)

    assert res.status == "timeout"
    desc_pid = int((ctx.result_dir / "descendant.pid").read_text(encoding="utf-8"))
    assert not (ctx.result_dir / "late_write.txt").exists()
    assert not _pid_alive(desc_pid)


class _WorkerLossMarkerAnalyzer(BaseAnalyzer):
    name = "worker_loss_marker"
    label = "Worker Loss Marker"
    supported_mimes = frozenset({"image/*"})
    timeout = 5.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        (ctx.result_dir / "start.marker").write_text(
            str(os.getpid()), encoding="utf-8"
        )
        time.sleep(0.5)
        (ctx.result_dir / "delayed.txt").write_text(
            "late-write-should-not-happen", encoding="utf-8"
        )
        return AnalyzerResult(status="found", summary="Finished unexpectedly")


class _StallOnFlushStream:
    """Custom stream that writes a marker and stalls when flushed post-EOF."""

    def __init__(self, marker_path: Path) -> None:
        self._marker_path = marker_path

    def write(self, data: str) -> int:
        return len(data)

    def flush(self) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self._marker_path.write_text(str(os.getpid()), encoding="utf-8")
        time.sleep(15.0)


class _ClosePipeAndStallAnalyzer(BaseAnalyzer):
    name = "close_pipe_and_stall"
    label = "Close Pipe And Stall"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.4

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        sys.stdout = _StallOnFlushStream(ctx.result_dir / "flushing.marker")
        return AnalyzerResult(status="nothing", summary="Pipe writer closed")


def _wait_for_marker_pid(path: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return int(content)
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for marker {path}")


def test_run_analyzer_isolates_state_across_warm_runs(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    expected_cwd = os.getcwd()

    polluter_res = run_analyzer(_StatePolluterAnalyzer(), ctx)
    observer_res = run_analyzer(_StateObserverAnalyzer(), ctx)

    assert polluter_res.status == "found"
    assert observer_res.status == "nothing"
    assert observer_res.meta["env_leaked"] is False
    assert observer_res.meta["cwd"] == expected_cwd
    assert "TARTARUS_POLLUTED_ENV" not in os.environ


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork zygote")
def test_run_analyzer_kills_child_group_on_worker_loss_without_late_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.analyzers.registry as registry_mod

    ctx = _make_ctx(tmp_path)
    acquired_workers: list[object] = []
    real_acquire = registry_mod._acquire_zygote_worker

    def _tracking_acquire() -> object:
        worker = real_acquire()
        acquired_workers.append(worker)
        return worker

    monkeypatch.setattr(registry_mod, "_acquire_zygote_worker", _tracking_acquire)

    results: list[AnalyzerResult] = []
    runner = threading.Thread(
        target=lambda: results.append(run_analyzer(_WorkerLossMarkerAnalyzer(), ctx))
    )
    runner.start()

    child_pid = _wait_for_marker_pid(ctx.result_dir / "start.marker")
    assert len(acquired_workers) == 1
    worker_pid = acquired_workers[0].process.pid  # type: ignore[attr-defined]
    assert worker_pid is not None
    os.kill(worker_pid, signal.SIGKILL)

    runner.join(timeout=5.0)
    assert not runner.is_alive()
    time.sleep(0.7)

    assert len(results) == 1
    assert results[0].status == "error"
    assert not (ctx.result_dir / "delayed.txt").exists()
    assert not _pid_alive(child_pid)


class _WatchdogMarkerAnalyzer(BaseAnalyzer):
    name = "watchdog_marker"
    label = "Watchdog Marker"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.2

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        (ctx.result_dir / "watchdog.marker").write_text(
            str(os.getpid()), encoding="utf-8"
        )
        time.sleep(0.8)
        (ctx.result_dir / "watchdog_delayed.txt").write_text(
            "late-write-should-not-happen", encoding="utf-8"
        )
        return AnalyzerResult(status="found", summary="Finished unexpectedly")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork zygote")
def test_run_analyzer_kills_child_group_on_watchdog_expiry_without_late_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.analyzers.registry as registry_mod

    ctx = _make_ctx(tmp_path)
    # Warm a zygote before starting the short watchdog test budget.
    assert run_analyzer(_PngOnlyAnalyzer(), ctx).status == "found"

    monkeypatch.setattr(registry_mod, "_TERMINATE_GRACE_SECONDS", 0.15)
    monkeypatch.setattr(registry_mod, "_WATCHDOG_SLACK_SECONDS", 0.15)

    acquired_workers: list[object] = []
    real_acquire = registry_mod._acquire_zygote_worker

    def _tracking_acquire() -> object:
        worker = real_acquire()
        acquired_workers.append(worker)
        return worker

    monkeypatch.setattr(registry_mod, "_acquire_zygote_worker", _tracking_acquire)

    results: list[AnalyzerResult] = []
    runner = threading.Thread(
        target=lambda: results.append(run_analyzer(_WatchdogMarkerAnalyzer(), ctx))
    )
    runner.start()

    child_pid = _wait_for_marker_pid(ctx.result_dir / "watchdog.marker")
    assert len(acquired_workers) == 1
    worker_pid = acquired_workers[0].process.pid  # type: ignore[attr-defined]
    assert worker_pid is not None
    os.kill(worker_pid, signal.SIGSTOP)

    runner.join(timeout=5.0)
    assert not runner.is_alive()
    time.sleep(0.8)

    assert len(results) == 1
    assert results[0].status == "error"
    assert not (ctx.result_dir / "watchdog_delayed.txt").exists()
    assert not _pid_alive(child_pid)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork zygote")
def test_run_analyzer_bounds_reap_when_child_closes_result_pipe_and_stalls(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    # Ensure a warm zygote is ready so timing reflects reap bounds, not cold worker boot.
    assert run_analyzer(_PngOnlyAnalyzer(), ctx).status == "found"

    started = time.monotonic()
    res = run_analyzer(_ClosePipeAndStallAnalyzer(), ctx)
    elapsed = time.monotonic() - started

    assert res.status == "timeout"
    assert "0.4s" in res.summary
    assert elapsed < 4.5
    stalled_pid = _wait_for_marker_pid(ctx.result_dir / "flushing.marker", timeout=1.0)
    assert not _pid_alive(stalled_pid)


def test_run_analyzer_cancels_before_execution(tmp_path: Path) -> None:
    ctx = _make_ctx(tmp_path)
    cancel_event = threading.Event()
    cancel_event.set()

    res = run_analyzer(_WorkerLossMarkerAnalyzer(), ctx, cancel_event=cancel_event)

    assert res.status == "skipped"
    assert "cancelled" in res.summary.lower()
    assert not (ctx.result_dir / "start.marker").exists()


def test_run_analyzer_cancels_mid_execution_and_stops_child_group(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    cancel_event = threading.Event()
    results: list[AnalyzerResult] = []

    runner = threading.Thread(
        target=lambda: results.append(
            run_analyzer(_WorkerLossMarkerAnalyzer(), ctx, cancel_event=cancel_event)
        )
    )
    runner.start()

    child_pid = _wait_for_marker_pid(ctx.result_dir / "start.marker")
    cancel_event.set()

    runner.join(timeout=5.0)
    assert not runner.is_alive()
    time.sleep(0.7)

    assert len(results) == 1
    assert results[0].status == "skipped"
    assert "cancelled" in results[0].summary.lower()
    assert not (ctx.result_dir / "delayed.txt").exists()
    assert not _pid_alive(child_pid)


def _worker_drop_before_started_loop(
    req_conn: Connection,
    res_conn: Connection,
    child_pid_file: str,
) -> None:
    import app.analyzers.registry as registry_mod

    res_conn.send(b"ready")
    request = req_conn.recv()
    if request is None:
        return
    _module_name, payload_bytes, _sys_path, timeout = request

    def _kill_self_before_started(child_pid: int) -> bool:
        Path(child_pid_file).write_text(str(child_pid), encoding="utf-8")
        os.kill(os.getpid(), signal.SIGKILL)
        return True

    registry_mod._run_forked_in_zygote(
        payload_bytes,
        timeout,
        (req_conn.fileno(), res_conn.fileno()),
        on_child_started=_kill_self_before_started,
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork zygote")
def test_run_analyzer_exits_child_without_running_plugin_when_worker_lost_before_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.analyzers.registry as registry_mod

    ctx = _make_ctx(tmp_path)
    child_pid_file = ctx.result_dir / "child.pid"

    mp_ctx = multiprocessing.get_context("spawn")
    req_recv, req_send = mp_ctx.Pipe(duplex=False)
    res_recv, res_send = mp_ctx.Pipe(duplex=False)
    proc = mp_ctx.Process(
        target=_worker_drop_before_started_loop,
        args=(req_recv, res_send, str(child_pid_file)),
        daemon=True,
    )
    proc.start()
    req_recv.close()
    res_send.close()
    assert res_recv.poll(10.0) and res_recv.recv() == b"ready"

    custom_worker = registry_mod._ZygoteWorker(
        process=proc, req_conn=req_send, res_conn=res_recv
    )
    monkeypatch.setattr(registry_mod, "_acquire_zygote_worker", lambda: custom_worker)

    res = run_analyzer(_WorkerLossMarkerAnalyzer(), ctx)
    time.sleep(0.7)

    assert res.status == "error"
    assert child_pid_file.is_file()
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert not (ctx.result_dir / "start.marker").exists()
    assert not (ctx.result_dir / "delayed.txt").exists()
    assert not _pid_alive(child_pid)


class _SigtermSlowCleanupAnalyzer(BaseAnalyzer):
    name = "sigterm_slow_cleanup"
    label = "SIGTERM Slow Cleanup"
    supported_mimes = frozenset({"image/*"})
    timeout = 0.25

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        def _on_term(_signum: int, _frame: object) -> None:
            (ctx.result_dir / "sigterm.marker").write_text(
                str(os.getpid()), encoding="utf-8"
            )
            time.sleep(0.5)
            os._exit(128 + signal.SIGTERM)

        signal.signal(signal.SIGTERM, _on_term)
        time.sleep(5.0)
        return AnalyzerResult(status="nothing", summary="Should not finish")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Requires POSIX fork zygote")
def test_run_analyzer_preserves_timeout_when_cancelled_during_sigterm_cleanup(
    tmp_path: Path,
) -> None:
    ctx = _make_ctx(tmp_path)
    # Warm a zygote before running the short timeout + cancellation test.
    assert run_analyzer(_PngOnlyAnalyzer(), ctx).status == "found"

    cancel_event = threading.Event()
    results: list[AnalyzerResult] = []
    runner = threading.Thread(
        target=lambda: results.append(
            run_analyzer(
                _SigtermSlowCleanupAnalyzer(), ctx, cancel_event=cancel_event
            )
        )
    )
    runner.start()

    child_pid = _wait_for_marker_pid(ctx.result_dir / "sigterm.marker", timeout=5.0)
    # Cancel after SIGTERM was received during timeout cleanup.
    cancel_event.set()

    runner.join(timeout=5.0)
    assert not runner.is_alive()
    assert len(results) == 1
    assert results[0].status == "timeout"
    assert "0.25s" in results[0].summary
    assert not _pid_alive(child_pid)
