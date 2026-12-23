"""Hardened subprocess runner for external CLI analysis tools."""

from __future__ import annotations

import logging
import os
import selectors
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field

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


@dataclass
class _PipeBuffer:
    """Bounded in-memory buffer for a single non-blocking child pipe."""

    fd: int
    max_bytes: int
    chunks: list[bytes] = field(default_factory=list)
    kept: int = 0
    truncated: bool = False

    def append(self, chunk: bytes) -> None:
        remaining = self.max_bytes - self.kept
        if remaining > 0:
            if len(chunk) > remaining:
                self.chunks.append(chunk[:remaining])
                self.kept += remaining
                self.truncated = True
            else:
                self.chunks.append(chunk)
                self.kept += len(chunk)
        else:
            self.truncated = True

    def decode(self) -> str:
        return b"".join(self.chunks).decode("utf-8", errors="replace")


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

        try:
            assert proc.stdout is not None
            assert proc.stderr is not None

            out_buf = _PipeBuffer(fd=proc.stdout.fileno(), max_bytes=max_output_bytes)
            err_buf = _PipeBuffer(fd=proc.stderr.fileno(), max_bytes=max_output_bytes)

            os.set_blocking(out_buf.fd, False)
            os.set_blocking(err_buf.fd, False)

            selector = selectors.DefaultSelector()
            selector.register(out_buf.fd, selectors.EVENT_READ, data=out_buf)
            selector.register(err_buf.fd, selectors.EVENT_READ, data=err_buf)

            deadline = time.monotonic() + timeout
            cleanup_deadline: float | None = None
            timed_out = False

            try:
                while selector.get_map() or proc.poll() is None:
                    now = time.monotonic()
                    if not timed_out and now >= deadline:
                        timed_out = True
                        _kill_process_group(pgid, proc)
                        logger.warning("Tool %s timed out after %.2fs", tool_name, timeout)
                        cleanup_deadline = time.monotonic() + _KILL_GRACE_SECONDS
                    elif cleanup_deadline is not None and now >= cleanup_deadline:
                        break

                    active_deadline = cleanup_deadline if cleanup_deadline is not None else deadline
                    wait_for = max(
                        0.0, min(active_deadline - time.monotonic(), _POLL_INTERVAL_SECONDS)
                    )

                    events = selector.select(timeout=wait_for)
                    for key, _ in events:
                        buf: _PipeBuffer = key.data
                        try:
                            chunk = os.read(buf.fd, _CHUNK_SIZE)
                        except BlockingIOError:
                            continue
                        except OSError:
                            selector.unregister(key.fileobj)
                            continue

                        if not chunk:
                            selector.unregister(key.fileobj)
                        else:
                            buf.append(chunk)
            finally:
                selector.close()
        except BaseException:
            if proc.poll() is None or _group_alive(pgid):
                _kill_process_group(pgid, proc)
            raise
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    truncated = out_buf.truncated or err_buf.truncated
    logger.debug(
        "Tool %s finished (returncode=%s, timed_out=%s, truncated=%s)",
        tool_name,
        proc.returncode,
        timed_out,
        truncated,
    )

    return RunResult(
        returncode=proc.returncode,
        stdout=out_buf.decode(),
        stderr=err_buf.decode(),
        truncated=truncated,
        timed_out=timed_out,
    )
