"""Hardened subprocess runner for external CLI analysis tools."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import BinaryIO

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_OUTPUT_BYTES = 1_048_576  # 1 MiB
_CHUNK_SIZE = 65_536
_KILL_GRACE_SECONDS = 0.5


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


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Terminate the entire process group, escalating to SIGKILL if needed."""
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return

    try:
        proc.wait(timeout=_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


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
    dir_ctx: contextlib.AbstractContextManager[str]
    if cwd is None:
        dir_ctx = tempfile.TemporaryDirectory(prefix="tartarus-tool-")
    else:
        dir_ctx = contextlib.nullcontext(os.fspath(cwd))

    with dir_ctx as workdir:
        logger.debug("Running tool %s", tool_name)
        proc = subprocess.Popen(
            argv,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )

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

        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(proc)
            logger.warning("Tool %s timed out after %.2fs", tool_name, timeout)

        t_out.join()
        t_err.join()
        proc.stdout.close()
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
