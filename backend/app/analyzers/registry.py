"""Automatic discovery, validation, selection, and safe execution of analyzers."""

from __future__ import annotations

import atexit
import json
import logging
import math
import multiprocessing
import os
import pickle
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from inspect import isabstract, isclass
from multiprocessing.connection import Connection
from pkgutil import iter_modules

from app.analyzers.base import (
    AnalyzerContext,
    AnalyzerResult,
    BaseAnalyzer,
    normalize_mime,
)

logger = logging.getLogger(__name__)

# Matches ToolResult.tool so every registered analyzer name is storage-safe.
_ANALYZER_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
# Matches exact MIME types (image/png), top-level wildcards (image/*), or catch-all (*/*).
_MIME_PATTERN_RE = re.compile(
    r"^(\*/\*|[a-z0-9][a-z0-9.+-]*/(\*|[a-z0-9][a-z0-9.+-]*))$"
)
_INTERNAL_MODULES = frozenset({"base", "registry"})
_MAX_SUMMARY_LENGTH = 500
_TERMINATE_GRACE_SECONDS = 1.5
_WATCHDOG_SLACK_SECONDS = 3.0
_ORPHAN_DESCENDANT_GRACE_SECONDS = 0.2
_POLL_INTERVAL_SECONDS = 0.02
_CANCEL_POLL_SECONDS = 0.05
_MAX_IDLE_ZYGOTES = 4
_WORKER_BOOT_TIMEOUT_SECONDS = 15.0
_READ_CHUNK_SIZE = 65_536


class _AnalyzerTerminated(BaseException):
    """Raised inside an isolated analyzer child on SIGTERM so cleanup runs."""


def _handle_sigterm(_signum: int, _frame: object) -> None:
    raise _AnalyzerTerminated()


def _bounded_summary(label: str, suffix: str) -> str:
    """Build a summary guaranteed to stay within AnalyzerResult's 500-char limit."""
    clean_label = label.strip() or "Analyzer"
    max_label_len = _MAX_SUMMARY_LENGTH - len(suffix)
    if max_label_len <= 0:
        return suffix[:_MAX_SUMMARY_LENGTH]
    if len(clean_label) > max_label_len:
        if max_label_len > 3:
            clean_label = clean_label[: max_label_len - 3].rstrip() + "..."
        else:
            clean_label = clean_label[:max_label_len]
    return f"{clean_label}{suffix}"


@dataclass(frozen=True, slots=True)
class PlannedAnalyzer:
    """One analyzer in a submission plan, paired with an optional skip result."""

    analyzer: BaseAnalyzer
    skipped: AnalyzerResult | None = None

    @property
    def should_run(self) -> bool:
        """Return ``True`` when the analyzer is eligible to execute."""
        return self.skipped is None


def validate_analyzer_class(cls: type[BaseAnalyzer]) -> None:
    """Validate that *cls* satisfies the plugin contract.

    Raises ``TypeError`` or ``ValueError`` with an actionable message so broken
    plugins fail immediately at startup rather than silently disappearing.
    """
    if not isclass(cls) or not issubclass(cls, BaseAnalyzer):
        raise TypeError("Analyzer plugin must be a subclass of BaseAnalyzer")
    if isabstract(cls):
        raise TypeError(f"{cls.__name__} is abstract and cannot be registered")

    name = getattr(cls, "name", None)
    if (
        not isinstance(name, str)
        or name in {".", ".."}
        or not _ANALYZER_NAME_RE.fullmatch(name)
    ):
        raise ValueError(
            f"{cls.__name__}: invalid analyzer name {name!r}; "
            "must match ^[a-z0-9_.-]{1,64}$ and not be '.' or '..'"
        )

    label = getattr(cls, "label", None)
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{cls.__name__}: label must be a non-empty string")

    supported_mimes = getattr(cls, "supported_mimes", None)
    if (
        not supported_mimes
        or isinstance(supported_mimes, (str, bytes))
        or not all(isinstance(item, str) for item in supported_mimes)
    ):
        raise ValueError(
            f"{cls.__name__}: supported_mimes must be a non-empty collection of MIME strings"
        )
    for raw_mime in supported_mimes:
        normalized = normalize_mime(raw_mime)
        if not _MIME_PATTERN_RE.fullmatch(normalized):
            raise ValueError(
                f"{cls.__name__}: invalid MIME pattern {raw_mime!r} in supported_mimes"
            )

    for flag in ("needs_password", "deep_only"):
        if not isinstance(getattr(cls, flag, None), bool):
            raise TypeError(f"{cls.__name__}: {flag} must be a bool")

    timeout = getattr(cls, "timeout", None)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(f"{cls.__name__}: timeout must be a finite positive number")


class _AnalyzerMetadataValueError(ValueError):
    """Invalid analyzer metadata detected during import."""


class _AnalyzerMetadataTypeError(TypeError):
    """Invalid analyzer metadata type detected during import."""


def register_analyzer(cls: type[BaseAnalyzer]) -> type[BaseAnalyzer]:
    """Validate and mark a :class:`BaseAnalyzer` subclass for plugin discovery.

    Using ``@register_analyzer`` is optional because :meth:`AnalyzerRegistry.discover`
    automatically finds every concrete :class:`BaseAnalyzer` subclass in
    ``app/analyzers/``, but decorating a class gives immediate import-time
    validation and clearly signals plugin intent.
    """
    try:
        validate_analyzer_class(cls)
    except ValueError as exc:
        raise _AnalyzerMetadataValueError(str(exc)) from exc
    except TypeError as exc:
        raise _AnalyzerMetadataTypeError(str(exc)) from exc

    cls._tartarus_registered = True  # type: ignore[attr-defined]
    return cls


def _evaluate_eligibility(
    analyzer: BaseAnalyzer, ctx: AnalyzerContext
) -> AnalyzerResult | None:
    """Safely check ``analyzer.skip_reason(ctx)``, isolating broken plugin checks."""
    try:
        reason = analyzer.skip_reason(ctx)
    except Exception as exc:  # noqa: BLE001 - isolate broken supports_mime/skip_reason
        error_type = type(exc).__name__
        logger.error(
            "Analyzer %s failed eligibility check with %s",
            analyzer.name,
            error_type,
        )
        return AnalyzerResult(
            status="error",
            summary=_bounded_summary(
                analyzer.label, f" failed eligibility check ({error_type})"
            ),
        )
    if reason is not None:
        cleaned = reason.strip() if isinstance(reason, str) else str(reason).strip()
        return AnalyzerResult(
            status="skipped",
            summary=(cleaned or "Skipped")[:_MAX_SUMMARY_LENGTH],
        )
    return None


class AnalyzerRegistry:
    """In-memory registry of validated analyzer plugin instances."""

    def __init__(self) -> None:
        self._analyzers: dict[str, BaseAnalyzer] = {}

    def register(self, analyzer_cls: type[BaseAnalyzer]) -> BaseAnalyzer:
        """Validate, instantiate, and register *analyzer_cls*."""
        validate_analyzer_class(analyzer_cls)
        if analyzer_cls.name in self._analyzers:
            existing = self._analyzers[analyzer_cls.name]
            if type(existing) is analyzer_cls:
                return existing
            raise ValueError(f"Duplicate analyzer name: {analyzer_cls.name}")
        instance = analyzer_cls()
        self._analyzers[analyzer_cls.name] = instance
        return instance

    @classmethod
    def discover(cls, package_name: str = "app.analyzers") -> AnalyzerRegistry:
        """Import every plugin module in *package_name* and register its analyzers."""
        package = import_module(package_name)
        package_path = getattr(package, "__path__", None)
        if package_path is None:
            raise ValueError(f"{package_name!r} is not a package")

        registry = cls()
        discovered_classes: list[type[BaseAnalyzer]] = []

        for module_info in sorted(iter_modules(package_path), key=lambda m: m.name):
            if (
                module_info.ispkg
                or module_info.name.startswith("_")
                or module_info.name in _INTERNAL_MODULES
            ):
                continue

            module_name = f"{package_name}.{module_info.name}"

            try:
                module = import_module(module_name)
            except (_AnalyzerMetadataValueError, _AnalyzerMetadataTypeError):
                raise
            except Exception as exc:  # noqa: BLE001 - isolate broken plugins
                logger.warning(
                    "Skipping analyzer module %s: %s",
                    module_name,
                    type(exc).__name__,
                )
                continue
            # Deduplicate aliases inside the same module with a set.
            module_classes = {
                candidate
                for candidate in vars(module).values()
                if isclass(candidate)
                and candidate is not BaseAnalyzer
                and issubclass(candidate, BaseAnalyzer)
                and not isabstract(candidate)
                and candidate.__module__ == module.__name__
            }
            discovered_classes.extend(
                sorted(module_classes, key=lambda item: item.__name__)
            )

        for analyzer_cls in sorted(
            discovered_classes,
            key=lambda item: (str(getattr(item, "name", "")), item.__name__),
        ):
            registry.register(analyzer_cls)

        return registry

    def all(self) -> tuple[BaseAnalyzer, ...]:
        """Return all registered analyzers sorted deterministically by name."""
        return tuple(self._analyzers[name] for name in sorted(self._analyzers))

    def get(self, name: str) -> BaseAnalyzer:
        """Look up a single analyzer by its unique ``name``."""
        try:
            return self._analyzers[name]
        except KeyError as exc:
            raise KeyError(f"Unknown analyzer: {name!r}") from exc

    def __len__(self) -> int:
        return len(self._analyzers)

    def __contains__(self, name: object) -> bool:
        return name in self._analyzers

    def select(self, ctx: AnalyzerContext) -> tuple[BaseAnalyzer, ...]:
        """Return only the analyzers eligible to run for *ctx*."""
        return tuple(
            analyzer
            for analyzer in self.all()
            if _evaluate_eligibility(analyzer, ctx) is None
        )

    def plan(self, ctx: AnalyzerContext) -> tuple[PlannedAnalyzer, ...]:
        """Build a complete execution plan, pairing ineligible plugins with skip or error results."""
        return tuple(
            PlannedAnalyzer(
                analyzer=analyzer,
                skipped=_evaluate_eligibility(analyzer, ctx),
            )
            for analyzer in self.all()
        )


def _process_group_alive(pgid: int) -> bool:
    """Return True if any process in the POSIX process group still exists."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _reap_child_nonblocking(pid: int) -> int | None:
    """Try reaping *pid* once; return exit code if exited, or ``None`` if still running."""
    try:
        waited_pid, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return 0
    if waited_pid == 0:
        return None
    return os.waitstatus_to_exitcode(status)


def _wait_posix_group_exit(
    pid: int,
    timeout: float,
    orphan_grace: float | None = None,
) -> tuple[bool, int | None]:
    """Wait until *pid* is reaped and every descendant in its process group exits."""
    deadline = time.monotonic() + timeout
    orphan_deadline: float | None = None
    exitcode: int | None = None

    while True:
        if exitcode is None:
            exitcode = _reap_child_nonblocking(pid)
        child_alive = exitcode is None
        group_alive = _process_group_alive(pid)
        if not child_alive and not group_alive:
            return True, exitcode

        now = time.monotonic()
        if not child_alive and group_alive and orphan_grace is not None:
            if orphan_deadline is None:
                orphan_deadline = min(deadline, now + orphan_grace)
            effective_deadline = orphan_deadline
        else:
            effective_deadline = deadline

        if now >= effective_deadline:
            return False, exitcode
        time.sleep(min(_POLL_INTERVAL_SECONDS, max(0.0, effective_deadline - now)))


def _terminate_posix_pid_group(pid: int) -> None:
    """Gracefully terminate, then force-kill, a forked child's entire process group."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)

    done, _ = _wait_posix_group_exit(
        pid,
        _TERMINATE_GRACE_SECONDS,
        orphan_grace=_ORPHAN_DESCENDANT_GRACE_SECONDS,
    )
    if done:
        return

    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)
    _wait_posix_group_exit(pid, 2.0)


def _wait_for_group_exit(
    process: multiprocessing.Process,
    pgid: int,
    timeout: float,
    orphan_grace: float | None = None,
) -> bool:
    """Wait until both the child process and every descendant in its group exit."""
    deadline = time.monotonic() + timeout
    orphan_deadline: float | None = None
    while True:
        child_alive = process.is_alive()
        group_alive = _process_group_alive(pgid)
        if not child_alive and not group_alive:
            return True
        now = time.monotonic()
        if not child_alive and group_alive and orphan_grace is not None:
            if orphan_deadline is None:
                orphan_deadline = min(deadline, now + orphan_grace)
            effective_deadline = orphan_deadline
        else:
            effective_deadline = deadline
        if now >= effective_deadline:
            return False
        step = min(_POLL_INTERVAL_SECONDS, max(0.0, effective_deadline - now))
        if child_alive:
            process.join(timeout=step)
        else:
            time.sleep(step)


def _terminate_process_group(process: multiprocessing.Process) -> None:
    """Gracefully terminate, then force-kill, the child's entire process group."""
    pid = process.pid
    if pid is None:
        return

    if os.name == "posix":
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            if process.is_alive():
                process.terminate()

        if _wait_for_group_exit(
            process,
            pid,
            _TERMINATE_GRACE_SECONDS,
            orphan_grace=_ORPHAN_DESCENDANT_GRACE_SECONDS,
        ):
            return

        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        if process.is_alive():
            process.kill()
        _wait_for_group_exit(process, pid, 2.0)
    else:
        process.terminate()
        process.join(timeout=_TERMINATE_GRACE_SECONDS)
        if process.is_alive():
            process.kill()
            process.join(timeout=2.0)


def _execute_serialized_analyzer(payload_bytes: bytes) -> bytes:
    """Deserialize and run one analyzer, returning UTF-8 JSON result bytes."""
    try:
        analyzer, ctx = pickle.loads(payload_bytes)
        result = analyzer.run(ctx)
    except _AnalyzerTerminated:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(128 + signal.SIGTERM)
    except (TimeoutError, subprocess.TimeoutExpired):
        payload: dict[str, object] = {"kind": "timeout"}
    except Exception as exc:  # noqa: BLE001 - isolate arbitrary plugin failures
        payload = {"kind": "error", "error_type": type(exc).__name__}
    else:
        if isinstance(result, AnalyzerResult):
            payload = {"kind": "ok", "result": result.model_dump(mode="json")}
        else:
            payload = {"kind": "invalid", "result_type": type(result).__name__}

    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    """Write all *data* to *fd*, ignoring partial writes."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _preload_plugin_module(module_name: str, sys_path: list[str]) -> None:
    """Sync *sys.path* and warm-import *module_name* once inside the zygote."""
    for entry in reversed(sys_path):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    if module_name and module_name != "__main__" and module_name not in sys.modules:
        with suppress(Exception):
            import_module(module_name)


def _read_ack_byte(fd: int) -> bool:
    """Block until the parent writes a 1-byte ack or closes *fd*."""
    while True:
        try:
            data = os.read(fd, 1)
        except OSError:
            return False
        return data == b"\x01"


def _run_forked_in_zygote(
    payload_bytes: bytes,
    timeout: float,
    fds_to_close_in_child: tuple[int, ...],
    on_child_started: Callable[[int], bool] | None = None,
    on_timeout_started: Callable[[], None] | None = None,
) -> tuple[str, int | None, bytes]:
    """Fork a single-use isolated child process from the warm zygote."""
    read_fd, write_fd = os.pipe()
    ready_read, ready_write = os.pipe()
    ack_read, ack_write = os.pipe()
    child_pid = os.fork()
    if child_pid == 0:
        try:
            for fd in fds_to_close_in_child:
                with suppress(OSError):
                    os.close(fd)
            with suppress(OSError):
                os.close(read_fd)
            with suppress(OSError):
                os.close(ready_read)
            with suppress(OSError):
                os.close(ack_write)
            with suppress(OSError):
                os.setsid()
            signal.signal(signal.SIGTERM, _handle_sigterm)
            # Signal session/SIGTERM readiness, then wait for parent PID-record ACK.
            with suppress(OSError):
                os.close(ready_write)
            acked = _read_ack_byte(ack_read)
            with suppress(OSError):
                os.close(ack_read)
            if not acked:
                return
            try:
                encoded = _execute_serialized_analyzer(payload_bytes)
                with suppress(OSError):
                    _write_all(write_fd, encoded)
            finally:
                with suppress(OSError):
                    os.close(write_fd)
                with suppress(OSError):
                    sys.stdout.flush()
                    sys.stderr.flush()
        finally:
            with suppress(OSError):
                os.close(write_fd)
            with suppress(OSError):
                os.close(ack_read)
            os._exit(0)

    os.close(write_fd)
    os.close(ready_write)
    os.close(ack_read)
    with suppress(OSError):
        os.read(ready_read, 1)
    with suppress(OSError):
        os.close(ready_read)

    acknowledged = True if on_child_started is None else on_child_started(child_pid)
    if not acknowledged:
        with suppress(OSError):
            os.close(ack_write)
        with suppress(OSError):
            os.close(read_fd)
        _terminate_posix_pid_group(child_pid)
        return ("aborted", None, b"")

    try:
        _write_all(ack_write, b"\x01")
    except OSError:
        with suppress(OSError):
            os.close(ack_write)
        with suppress(OSError):
            os.close(read_fd)
        _terminate_posix_pid_group(child_pid)
        return ("aborted", None, b"")
    with suppress(OSError):
        os.close(ack_write)

    os.set_blocking(read_fd, False)
    selector = selectors.DefaultSelector()
    selector.register(read_fd, selectors.EVENT_READ)
    chunks: list[bytes] = []
    eof = False
    timed_out = False
    exitcode: int | None = None
    deadline = time.monotonic() + float(timeout)

    try:
        while not eof:
            if exitcode is None:
                exitcode = _reap_child_nonblocking(child_pid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            wait_for = min(remaining, _POLL_INTERVAL_SECONDS)
            events = selector.select(timeout=wait_for)
            if events:
                while True:
                    try:
                        chunk = os.read(read_fd, _READ_CHUNK_SIZE)
                    except BlockingIOError:
                        break
                    except OSError:
                        eof = True
                        break
                    if not chunk:
                        eof = True
                        break
                    chunks.append(chunk)
            elif exitcode is not None:
                # Child already exited; drain any remaining buffered pipe bytes once.
                while True:
                    try:
                        chunk = os.read(read_fd, _READ_CHUNK_SIZE)
                    except (BlockingIOError, OSError):
                        break
                    if not chunk:
                        break
                    chunks.append(chunk)
                break
    finally:
        selector.close()
        with suppress(OSError):
            os.close(read_fd)

    if timed_out:
        if on_timeout_started is not None:
            on_timeout_started()
        _terminate_posix_pid_group(child_pid)
        return ("timeout", None, b"")

    while exitcode is None:
        exitcode = _reap_child_nonblocking(child_pid)
        if exitcode is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if on_timeout_started is not None:
                on_timeout_started()
            _terminate_posix_pid_group(child_pid)
            return ("timeout", None, b"")
        time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
    return ("done", exitcode, b"".join(chunks))


def _zygote_worker_loop(req_conn: Connection, res_conn: Connection) -> None:
    """Persistent single-threaded zygote worker that forks one child per run."""
    with suppress(OSError, ValueError):
        res_conn.send(b"ready")

    def _notify_started(child_pid: int) -> bool:
        try:
            res_conn.send(("started", child_pid))
            ack = req_conn.recv()
        except (EOFError, OSError, ValueError):
            return False
        return ack == ("ack", child_pid)

    def _notify_timeout_started() -> None:
        with suppress(OSError, ValueError):
            res_conn.send(("timeout_started",))

    try:
        while True:
            try:
                request = req_conn.recv()
            except (EOFError, OSError):
                break
            if request is None:
                break
            module_name, payload_bytes, sys_path, timeout = request
            _preload_plugin_module(module_name, sys_path)
            status, exitcode, raw_payload = _run_forked_in_zygote(
                payload_bytes,
                timeout,
                (req_conn.fileno(), res_conn.fileno()),
                on_child_started=_notify_started,
                on_timeout_started=_notify_timeout_started,
            )
            with suppress(OSError, ValueError):
                res_conn.send(("result", status, exitcode, raw_payload))
    finally:
        with suppress(OSError, ValueError):
            req_conn.close()
        with suppress(OSError, ValueError):
            res_conn.close()


@dataclass(slots=True)
class _ZygoteWorker:
    process: multiprocessing.Process
    req_conn: Connection
    res_conn: Connection

    def is_healthy(self) -> bool:
        return self.process.is_alive()

    def close(self) -> None:
        with suppress(OSError, ValueError):
            self.req_conn.send(None)
        with suppress(OSError, ValueError):
            self.req_conn.close()
        with suppress(OSError, ValueError):
            self.res_conn.close()
        if self.process.pid is not None:
            if self.process.is_alive():
                self.process.join(timeout=0.5)
            if self.process.is_alive():
                _terminate_process_group(self.process)
            with suppress(ValueError):
                self.process.close()


_ZYGOTE_LOCK = threading.Lock()
_ZYGOTE_POOL: deque[_ZygoteWorker] = deque()


def _shutdown_zygote_pool() -> None:
    """Terminate all idle warm zygote workers on interpreter shutdown."""
    with _ZYGOTE_LOCK:
        workers = list(_ZYGOTE_POOL)
        _ZYGOTE_POOL.clear()
    for worker in workers:
        worker.close()


atexit.register(_shutdown_zygote_pool)


def _start_zygote_worker() -> _ZygoteWorker:
    """Spawn and handshake with a clean single-threaded zygote worker."""
    mp_ctx = multiprocessing.get_context("spawn")
    req_recv, req_send = mp_ctx.Pipe(duplex=False)
    res_recv, res_send = mp_ctx.Pipe(duplex=False)
    process = mp_ctx.Process(
        target=_zygote_worker_loop,
        args=(req_recv, res_send),
        daemon=True,
    )
    process.start()
    req_recv.close()
    res_send.close()
    if not res_recv.poll(_WORKER_BOOT_TIMEOUT_SECONDS) or res_recv.recv() != b"ready":
        _terminate_process_group(process)
        with suppress(ValueError):
            process.close()
        req_send.close()
        res_recv.close()
        raise RuntimeError("Zygote worker failed to initialize")
    return _ZygoteWorker(process=process, req_conn=req_send, res_conn=res_recv)


def _acquire_zygote_worker() -> _ZygoteWorker:
    """Pop a healthy idle zygote worker from the pool, or spawn a new one."""
    with _ZYGOTE_LOCK:
        while _ZYGOTE_POOL:
            worker = _ZYGOTE_POOL.pop()
            if worker.is_healthy():
                return worker
            worker.close()
    return _start_zygote_worker()


def _release_zygote_worker(worker: _ZygoteWorker) -> None:
    """Return *worker* to the idle pool if healthy and pool capacity allows."""
    if not worker.is_healthy():
        worker.close()
        return
    with _ZYGOTE_LOCK:
        if len(_ZYGOTE_POOL) < _MAX_IDLE_ZYGOTES:
            _ZYGOTE_POOL.append(worker)
            return
    worker.close()


def _poll_zygote_messages(
    res_conn: Connection,
    active_child_pid: int | None,
    timeout_cleanup_started: bool = False,
) -> tuple[int | None, tuple[str, int | None, bytes] | None, bool, bool]:
    """Drain queued zygote worker messages without blocking."""
    while res_conn.poll(0):
        try:
            message = res_conn.recv()
        except (EOFError, OSError):
            return active_child_pid, None, timeout_cleanup_started, True
        if not isinstance(message, tuple) or not message:
            raise RuntimeError("Unexpected zygote worker message")
        tag = message[0]
        if tag == "started":
            active_child_pid = int(message[1])
        elif tag == "timeout_started":
            timeout_cleanup_started = True
        elif tag == "result":
            _, status, exitcode, raw_bytes = message
            return active_child_pid, (status, exitcode, raw_bytes), timeout_cleanup_started, False
        else:
            raise RuntimeError(f"Unexpected zygote worker message: {tag!r}")
    return active_child_pid, None, timeout_cleanup_started, False


def _cleanup_failed_zygote_run(
    worker: _ZygoteWorker, active_child_pid: int | None
) -> None:
    """Terminate any active child process group before disposing *worker*."""
    with suppress(OSError, ValueError, RuntimeError):
        active_child_pid, _, _, _ = _poll_zygote_messages(
            worker.res_conn, active_child_pid
        )
    if active_child_pid is not None:
        _terminate_posix_pid_group(active_child_pid)
        worker.close()
        return

    with suppress(OSError, ValueError):
        worker.req_conn.send(None)
    with suppress(OSError, ValueError):
        worker.req_conn.close()
    if worker.process.pid is not None:
        if worker.process.is_alive():
            worker.process.join(timeout=0.5)
        if worker.process.is_alive():
            _terminate_process_group(worker.process)
    with suppress(OSError, ValueError, RuntimeError):
        active_child_pid, _, _, _ = _poll_zygote_messages(
            worker.res_conn, active_child_pid
        )
    with suppress(OSError, ValueError):
        worker.res_conn.close()
    if worker.process.pid is not None:
        with suppress(ValueError):
            worker.process.close()
    if active_child_pid is not None:
        _terminate_posix_pid_group(active_child_pid)


def _isolated_spawn_child(
    payload_bytes: bytes,
    sys_path: list[str],
    send_conn: Connection,
) -> None:
    """Execute one analyzer inside a spawned process and send JSON over IPC."""
    for entry in reversed(sys_path):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    try:
        encoded = _execute_serialized_analyzer(payload_bytes)
        with suppress(OSError, ValueError):
            send_conn.send_bytes(encoded)
    finally:
        with suppress(OSError, ValueError):
            send_conn.close()


def _recv_json_payload(recv_conn: Connection) -> dict[str, object] | None:
    """Read one JSON payload from *recv_conn*, returning ``None`` on EOF/decode errors."""
    try:
        raw = recv_conn.recv_bytes()
        parsed = json.loads(raw.decode("utf-8"))
    except (EOFError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _run_via_spawn(
    analyzer: BaseAnalyzer,
    payload_bytes: bytes,
    cancel_event: threading.Event | None = None,
) -> tuple[str, int | None, dict[str, object] | None]:
    """Fallback per-run isolated execution via ``spawn`` on non-POSIX hosts."""
    process: multiprocessing.Process | None = None
    mp_ctx = multiprocessing.get_context("spawn")
    recv_conn, send_conn = mp_ctx.Pipe(duplex=False)
    try:
        process = mp_ctx.Process(
            target=_isolated_spawn_child,
            args=(payload_bytes, list(sys.path), send_conn),
        )
        process.start()
        send_conn.close()

        deadline = time.monotonic() + float(analyzer.timeout)
        poll_cap = (
            _CANCEL_POLL_SECONDS
            if cancel_event is not None
            else _POLL_INTERVAL_SECONDS
        )
        payload: dict[str, object] | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                return ("timeout", None, None)
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_group(process)
                return ("cancelled", None, None)
            if recv_conn.poll(min(remaining, poll_cap)):
                payload = _recv_json_payload(recv_conn)
                break
            if not process.is_alive():
                if recv_conn.poll(0):
                    payload = _recv_json_payload(recv_conn)
                break

        if process.is_alive():
            process.join(timeout=max(0.0, deadline - time.monotonic()))
            if process.is_alive():
                _terminate_process_group(process)
                return ("timeout", None, None)
        return ("done", process.exitcode, payload)
    finally:
        with suppress(OSError, ValueError):
            send_conn.close()
        with suppress(OSError, ValueError):
            recv_conn.close()
        if process is not None and process.pid is not None:
            if process.is_alive():
                _terminate_process_group(process)
            with suppress(ValueError):
                process.close()


def run_analyzer(
    analyzer: BaseAnalyzer,
    ctx: AnalyzerContext,
    *,
    cancel_event: threading.Event | None = None,
) -> AnalyzerResult:
    """Skip or run one analyzer safely in an isolated subprocess with timeout enforcement.

    On POSIX, a warm single-threaded zygote worker caches imported modules and
    forks a dedicated session/process-group child for every run, keeping startup
    minimal while guaranteeing full per-run process isolation and complete
    SIGTERM -> SIGKILL cleanup of timed-out, cancelled, or orphaned plugins and
    CLI descendants.
    """
    precheck = _evaluate_eligibility(analyzer, ctx)
    if precheck is not None:
        return precheck

    if cancel_event is not None and cancel_event.is_set():
        logger.info("Analyzer %s cancelled before execution", analyzer.name)
        return AnalyzerResult(
            status="skipped",
            summary=_bounded_summary(analyzer.label, " cancelled before execution"),
        )

    try:
        payload_bytes = pickle.dumps((analyzer, ctx), protocol=pickle.HIGHEST_PROTOCOL)
        if hasattr(os, "fork"):
            worker = _acquire_zygote_worker()
            reusable = False
            active_child_pid: int | None = None
            acked_child_pid: int | None = None
            timeout_cleanup_started = False
            cancelled = False
            worker_error: Exception | None = None
            result_message: tuple[str, int | None, bytes] | None = None
            try:
                worker.req_conn.send(
                    (
                        type(analyzer).__module__,
                        payload_bytes,
                        list(sys.path),
                        float(analyzer.timeout),
                    )
                )
                outer_deadline = (
                    time.monotonic()
                    + float(analyzer.timeout)
                    + _TERMINATE_GRACE_SECONDS
                    + _WATCHDOG_SLACK_SECONDS
                )
                poll_cap = (
                    _CANCEL_POLL_SECONDS
                    if cancel_event is not None
                    else _POLL_INTERVAL_SECONDS
                )
                while result_message is None:
                    (
                        active_child_pid,
                        result_message,
                        timeout_cleanup_started,
                        pipe_eof,
                    ) = _poll_zygote_messages(
                        worker.res_conn,
                        active_child_pid,
                        timeout_cleanup_started,
                    )
                    if (
                        active_child_pid is not None
                        and acked_child_pid != active_child_pid
                        and not timeout_cleanup_started
                        and (cancel_event is None or not cancel_event.is_set())
                    ):
                        worker.req_conn.send(("ack", active_child_pid))
                        acked_child_pid = active_child_pid
                    if result_message is not None:
                        break
                    if pipe_eof:
                        raise EOFError("Analyzer worker pipe closed unexpectedly")
                    if (
                        not timeout_cleanup_started
                        and cancel_event is not None
                        and cancel_event.is_set()
                    ):
                        cancelled = True
                        break
                    remaining = outer_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Analyzer worker watchdog timed out")
                    if worker.res_conn.poll(min(remaining, poll_cap)):
                        continue
                    if not worker.process.is_alive():
                        (
                            active_child_pid,
                            result_message,
                            timeout_cleanup_started,
                            _,
                        ) = _poll_zygote_messages(
                            worker.res_conn,
                            active_child_pid,
                            timeout_cleanup_started,
                        )
                        if result_message is None:
                            raise EOFError("Analyzer worker exited unexpectedly")
                if not cancelled and result_message is not None:
                    reusable = True
            except Exception as exc:  # noqa: BLE001 - inspect timeout flag after cleanup
                worker_error = exc
            finally:
                if reusable:
                    _release_zygote_worker(worker)
                else:
                    _cleanup_failed_zygote_run(worker, active_child_pid)

            if worker_error is not None:
                if timeout_cleanup_started:
                    logger.warning(
                        "Analyzer %s timed out after %.1fs",
                        analyzer.name,
                        analyzer.timeout,
                    )
                    return AnalyzerResult(
                        status="timeout",
                        summary=_bounded_summary(
                            analyzer.label, f" timed out after {analyzer.timeout:g}s"
                        ),
                    )
                raise worker_error

            if cancelled:
                logger.info("Analyzer %s cancelled during execution", analyzer.name)
                return AnalyzerResult(
                    status="skipped",
                    summary=_bounded_summary(
                        analyzer.label, " cancelled during execution"
                    ),
                )

            assert result_message is not None
            status, exitcode, raw_bytes = result_message
            if status == "timeout":
                logger.warning(
                    "Analyzer %s timed out after %.1fs",
                    analyzer.name,
                    analyzer.timeout,
                )
                return AnalyzerResult(
                    status="timeout",
                    summary=_bounded_summary(
                        analyzer.label, f" timed out after {analyzer.timeout:g}s"
                    ),
                )

            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
                payload = parsed if isinstance(parsed, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
        else:
            status, exitcode, payload = _run_via_spawn(
                analyzer, payload_bytes, cancel_event=cancel_event
            )
            if status == "cancelled":
                logger.info("Analyzer %s cancelled during execution", analyzer.name)
                return AnalyzerResult(
                    status="skipped",
                    summary=_bounded_summary(
                        analyzer.label, " cancelled during execution"
                    ),
                )
            if status == "timeout":
                logger.warning(
                    "Analyzer %s timed out after %.1fs",
                    analyzer.name,
                    analyzer.timeout,
                )
                return AnalyzerResult(
                    status="timeout",
                    summary=_bounded_summary(
                        analyzer.label, f" timed out after {analyzer.timeout:g}s"
                    ),
                )

        if exitcode != 0 or payload is None:
            logger.error(
                "Analyzer %s crashed with exit code %s",
                analyzer.name,
                exitcode,
            )
            return AnalyzerResult(
                status="error",
                summary=_bounded_summary(
                    analyzer.label,
                    f" crashed unexpectedly (exit code {exitcode})",
                ),
            )
    except Exception as exc:  # noqa: BLE001 - process boundary guard
        logger.error("Analyzer %s failed with %s", analyzer.name, type(exc).__name__)
        return AnalyzerResult(
            status="error",
            summary=_bounded_summary(
                analyzer.label, f" failed unexpectedly ({type(exc).__name__})"
            ),
        )

    kind = payload.get("kind")
    if kind == "ok":
        return AnalyzerResult.model_validate(payload["result"])
    if kind == "timeout":
        logger.warning(
            "Analyzer %s timed out after %.1fs", analyzer.name, analyzer.timeout
        )
        return AnalyzerResult(
            status="timeout",
            summary=_bounded_summary(
                analyzer.label, f" timed out after {analyzer.timeout:g}s"
            ),
        )
    if kind == "invalid":
        result_type = str(payload.get("result_type", "unknown"))
        logger.error(
            "Analyzer %s returned invalid type %s", analyzer.name, result_type
        )
        return AnalyzerResult(
            status="error",
            summary=_bounded_summary(
                analyzer.label, " returned an invalid result object"
            ),
        )

    error_type = str(payload.get("error_type", "Exception"))
    logger.error("Analyzer %s failed with %s", analyzer.name, error_type)
    return AnalyzerResult(
        status="error",
        summary=_bounded_summary(
            analyzer.label, f" failed unexpectedly ({error_type})"
        ),
    )


@lru_cache(maxsize=1)
def get_default_registry() -> AnalyzerRegistry:
    """Return the cached default registry discovered from ``app.analyzers``."""
    return AnalyzerRegistry.discover("app.analyzers")


def discover_analyzers(package_name: str = "app.analyzers") -> tuple[BaseAnalyzer, ...]:
    """Convenience helper returning all discovered analyzers in *package_name*."""
    return AnalyzerRegistry.discover(package_name).all()
