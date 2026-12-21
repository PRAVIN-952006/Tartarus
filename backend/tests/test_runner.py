"""Unit tests for the hardened subprocess runner."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from app.utils.runner import run_tool


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_success_and_temp_dir_cleanup() -> None:
    result = run_tool([sys.executable, "-c", "import os; print(os.getcwd())"])

    assert result.returncode == 0
    assert result.timed_out is False
    assert result.truncated is False
    assert result.stderr == ""

    workdir = result.stdout.strip()
    assert Path(workdir).name.startswith("tartarus-tool-")
    assert not Path(workdir).exists()


def test_explicit_cwd_uses_temp_subdir_and_cleans_up(tmp_path: Path) -> None:
    result = run_tool([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=tmp_path)

    assert result.returncode == 0
    workdir = Path(result.stdout.strip())
    assert workdir.parent == tmp_path
    assert workdir.name.startswith("tartarus-tool-")
    assert not workdir.exists()
    assert tmp_path.exists()


def test_timeout_kills_child_processes(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(30)"
    )

    result = run_tool([sys.executable, "-c", script], timeout=0.5)

    assert result.timed_out is True
    assert pid_file.exists()

    child_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    while _is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)

    assert not _is_pid_alive(child_pid)


def test_sigterm_resistant_child_is_sigkilled(tmp_path: Path) -> None:
    pid_file = tmp_path / "stubborn.pid"
    child_code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    parent_code = (
        "import signal, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
        "time.sleep(30)"
    )

    result = run_tool([sys.executable, "-c", parent_code], timeout=0.4)

    assert result.timed_out is True
    assert pid_file.exists()

    child_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    while _is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)

    assert not _is_pid_alive(child_pid)


def test_early_parent_exit_with_open_pipe_does_not_hang(tmp_path: Path) -> None:
    pid_file = tmp_path / "orphan.pid"
    parent_code = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
    )

    start = time.monotonic()
    result = run_tool([sys.executable, "-c", parent_code], timeout=0.5)
    elapsed = time.monotonic() - start

    assert result.timed_out is True
    assert elapsed < 3.0
    assert pid_file.exists()

    child_pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    while _is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)

    assert not _is_pid_alive(child_pid)


def test_detached_child_preserves_partial_output_and_no_leaked_threads(tmp_path: Path) -> None:
    pid_file = tmp_path / "detached.pid"
    parent_code = (
        "import subprocess, sys; "
        "p = subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(30)'], "
        "start_new_session=True, "
        "); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "print('ready', flush=True)"
    )

    threads_before = threading.active_count()
    start = time.monotonic()
    result = run_tool([sys.executable, "-c", parent_code], timeout=0.5)
    elapsed = time.monotonic() - start

    try:
        assert result.timed_out is True
        assert elapsed < 3.0
        assert "ready" in result.stdout
        assert threading.active_count() == threads_before
    finally:
        if pid_file.exists():
            detached_pid = int(pid_file.read_text().strip())
            try:
                os.kill(detached_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_huge_output_is_capped_and_marked_truncated() -> None:
    max_bytes = 1024
    script = "import sys; sys.stdout.write('A' * 50000); sys.stderr.write('B' * 50000)"

    result = run_tool([sys.executable, "-c", script], max_output_bytes=max_bytes)

    assert result.returncode == 0
    assert result.timed_out is False
    assert result.truncated is True
    assert len(result.stdout.encode("utf-8")) <= max_bytes
    assert len(result.stderr.encode("utf-8")) <= max_bytes


def test_nonzero_exit_code() -> None:
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"

    result = run_tool([sys.executable, "-c", script])

    assert result.returncode == 7
    assert result.timed_out is False
    assert result.truncated is False
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"


def test_missing_binary() -> None:
    with pytest.raises(FileNotFoundError):
        run_tool(["definitely-not-a-real-tartarus-binary-xyz"])


def test_rejects_string_argv() -> None:
    with pytest.raises(ValueError):
        run_tool("echo hello")  # type: ignore[arg-type]


def test_password_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    secret = "super-secret-passphrase-12345"
    with caplog.at_level(logging.DEBUG, logger="app.utils.runner"):
        result = run_tool([sys.executable, "-c", "print('ok')", "--password", secret])

    assert result.returncode == 0
    assert secret not in caplog.text
