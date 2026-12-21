"""Hardened subprocess runner for external CLI analysis tools."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import BinaryIO

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_OUTPUT_BYTES = 1_048_576  # 1 MiB
_CHUNK_SIZE = 65_536
_KILL_GRACE_SECONDS = 0.5
_POLL_INTERVAL_SECONDS = 0.05


@dataclass(frozen=True)
class RunResult:
    """Output and status from a single tool execution."""

    returncode: int | None
    stdout: str
    stderr: str
    truncated: bool
    timed_out: bool


def _read_capped(stream: BinaryIO, max_bytes: int) -> tuple[bytes, bool]:
    """Read a stream completely so the child never blocks, keeping up to max_bytes."""
    chunks: list[bytes] = []
    kept = 0
    truncated = False

    while True:
        chunk = stream.read(_CHUNK_SIZE)
        if not chunk:
            break
        remaining = max_bytes - kept
        if remaining > 0:
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                kept += remaining
                truncated = True
            else:
                chunks.append(chunk)
                kept += len(chunk)
        else:
            truncated = True

    return b"".join(chunks), truncated


def _group_alive(pgid: int) -> bool:
    """Return True if any process in the given process group is still alive."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _kill_process_group(pgid: int, proc: subprocess.Popen[bytes]) -> None:
    """Terminate the entire process group, escalating to SIGKILL if any member remains."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    grace_deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while time.monotonic() < grace_deadline:
        if proc.poll() is not None and not _group_alive(pgid):
            return
        time.sleep(_POLL_INTERVAL_SECONDS)

    if proc.poll() is None or _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    if proc.poll() is None:
        try:
            proc.wait(timeout=_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def run_tool(
    argv: list[str],
    cwd: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
) -> RunResult:
    """Run an external CLI tool safely with shell=False, timeout kill, and output caps.

    Passwords and other secrets should be passed as separate items in ``argv``.
    Only the executable name (``argv[0]``) is logged, never the full argument list.
    """
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("argv must be a non-empty list of strings")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if max_output_bytes < 0:
        raise ValueError("max_output_bytes must be non-negative")

    tool_name = os.path.basename(argv[0])
    parent_dir = os.fspath(cwd) if cwd is not None else None

    with tempfile.TemporaryDirectory(prefix="tartarus-tool-", dir=parent_dir) as workdir:
        logger.debug("Running tool %s", tool_name)
        proc = subprocess.Popen(
            argv,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )
        pgid = proc.pid

        assert proc.stdout is not None
        assert proc.stderr is not None

        out_box: list[tuple[bytes, bool]] = [(b"", False)]
        err_box: list[tuple[bytes, bool]] = [(b"", False)]

        def _capture_stdout() -> None:
            out_box[0] = _read_capped(proc.stdout, max_output_bytes)  # type: ignore[arg-type]

        def _capture_stderr() -> None:
            err_box[0] = _read_capped(proc.stderr, max_output_bytes)  # type: ignore[arg-type]

        t_out = threading.Thread(target=_capture_stdout, daemon=True)
        t_err = threading.Thread(target=_capture_stderr, daemon=True)
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + timeout
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(pgid, proc)
            logger.warning("Tool %s timed out after %.2fs", tool_name, timeout)

        for thread in (t_out, t_err):
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)

        if t_out.is_alive() or t_err.is_alive():
            if not timed_out:
                timed_out = True
                logger.warning("Tool %s timed out waiting for pipes after %.2fs", tool_name, timeout)
            _kill_process_group(pgid, proc)
            for thread in (t_out, t_err):
                thread.join(timeout=_KILL_GRACE_SECONDS)

        if not t_out.is_alive():
            proc.stdout.close()
        if not t_err.is_alive():
            proc.stderr.close()

    stdout_bytes, out_trunc = out_box[0]
    stderr_bytes, err_trunc = err_box[0]

    logger.debug(
        "Tool %s finished (returncode=%s, timed_out=%s, truncated=%s)",
        tool_name,
        proc.returncode,
        timed_out,
        out_trunc or err_trunc,
    )

    return RunResult(
        returncode=proc.returncode,
        stdout=stdout_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_bytes.decode("utf-8", errors="replace"),
        truncated=out_trunc or err_trunc,
        timed_out=timed_out,
    )
