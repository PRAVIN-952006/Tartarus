"""RQ worker entrypoint and isolated analyzer execution engine."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import logging
import multiprocessing
import os
import re
import signal
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any
from uuid import uuid4

from bson.errors import InvalidDocument
from pydantic import BaseModel
from rq import Queue, get_current_job
from rq.job import Job

from app.config import settings
from app.db.client import connect, disconnect, get_database
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.models import Submission, ToolResult, ToolStatus
from app.services.events import (
    compute_submission_progress,
    publish_submission_event,
    publish_submission_event_sync,
)
from app.workers.analyzer_stub import load_stub_analyzers


def _default_decrypt_password(encrypted: str) -> str:
    from app.services.passwords import decrypt_password

    return decrypt_password(encrypted)

logger = logging.getLogger(__name__)

MAX_RESULT_BYTES = 2 * 1024 * 1024
TERMINATE_GRACE_SECONDS = 1.5
_TOOL_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")


class _AnalyzerTerminated(BaseException):
    """Raised inside an isolated analyzer child on SIGTERM so cleanup runs."""


def _handle_sigterm(_signum: int, _frame: object) -> None:
    raise _AnalyzerTerminated()
_VALID_ANALYZER_STATUSES = frozenset({"found", "nothing", "error", "timeout", "skipped"})
_STATUS_TO_TOOL_STATUS: dict[str, ToolStatus] = {
    "found": "ok",
    "nothing": "ok",
    "error": "error",
    "timeout": "error",
    "skipped": "skipped",
}


def _serialize_result(raw: Any) -> dict[str, Any]:
    """Normalize either a Pydantic BaseModel, dataclass, or mapping to a dict."""
    if isinstance(raw, BaseModel):
        return raw.model_dump(mode="json")
    if dataclasses.is_dataclass(raw) and not isinstance(raw, type):
        return dataclasses.asdict(raw)
    if isinstance(raw, dict):
        return dict(raw)
    raise TypeError(f"Unsupported analyzer result type: {type(raw).__name__}")


def _child_execute(analyzer: Any, context: Any, destination: str) -> None:
    """Execute one analyzer in a dedicated process group and write bounded JSON."""
    if os.name == "posix":
        os.setsid()
        signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        raw_result = analyzer.run(context)
        data = _serialize_result(raw_result)
        payload = json.dumps(data, ensure_ascii=False, default=str)
        if len(payload.encode("utf-8")) > MAX_RESULT_BYTES:
            payload = json.dumps(
                {"status": "error", "summary": "Analyzer output exceeded size limit."}
            )
    except _AnalyzerTerminated:
        sys.exit(128 + signal.SIGTERM)
    except Exception as exc:  # noqa: BLE001 - isolate arbitrary plugin crashes
        payload = json.dumps(
            {
                "status": "error",
                "summary": f"Analyzer failed unexpectedly ({type(exc).__name__}).",
            }
        )
    Path(destination).write_text(payload, encoding="utf-8")


def _process_group_alive(pgid: int) -> bool:
    """Return True if any process in the POSIX process group still exists."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_group_exit(
    process: multiprocessing.Process, pgid: int, timeout: float
) -> bool:
    """Wait until both the child process and every descendant in its group exit."""
    deadline = monotonic() + timeout
    remaining = deadline - monotonic()
    if remaining > 0 and process.is_alive():
        process.join(timeout=remaining)
    while True:
        if not process.is_alive() and not _process_group_alive(pgid):
            return True
        if monotonic() >= deadline:
            return False
        time_left = min(0.05, max(0.0, deadline - monotonic()))
        if process.is_alive():
            process.join(timeout=time_left)
        else:
            import time

            time.sleep(time_left)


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

        if _wait_for_group_exit(process, pid, TERMINATE_GRACE_SECONDS):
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
        process.join(timeout=TERMINATE_GRACE_SECONDS)
        if process.is_alive():
            process.kill()
            process.join(timeout=2.0)


def run_analyzer_isolated(
    analyzer: Any,
    context: Any,
    timeout: float,
) -> dict[str, Any]:
    """Run one analyzer in a spawned subprocess with strict wall-clock timeout."""
    if timeout <= 0:
        return {"status": "timeout", "summary": "Global job time limit reached."}

    result_dir = Path(context.result_dir)
    result_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=".tartarus-run-", dir=result_dir) as tmp:
        destination = Path(tmp) / "result.json"
        ctx = multiprocessing.get_context("spawn")
        process = ctx.Process(
            target=_child_execute,
            args=(analyzer, context, str(destination)),
        )
        try:
            process.start()
            process.join(timeout)
            if process.is_alive():
                _terminate_process_group(process)
                return {
                    "status": "timeout",
                    "summary": f"Analyzer timed out after {timeout:g}s.",
                }
            if process.exitcode != 0 or not destination.is_file():
                return {
                    "status": "error",
                    "summary": f"Analyzer crashed (exit code {process.exitcode}).",
                }
            if destination.stat().st_size > MAX_RESULT_BYTES:
                return {
                    "status": "error",
                    "summary": "Analyzer output exceeded size limit.",
                }
            parsed = json.loads(destination.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                return {"status": "error", "summary": "Analyzer returned invalid data."}
            return parsed
        except Exception as exc:  # noqa: BLE001 - process boundary guard
            if process.pid is not None and process.is_alive():
                _terminate_process_group(process)
            return {
                "status": "error",
                "summary": f"Analyzer execution failed ({type(exc).__name__}).",
            }
        finally:
            if process.pid is not None and not process.is_alive():
                process.close()


_STRUCTURAL_META_KEYS: frozenset[str] = frozenset(
    {
        "views",
        "full",
        "preview",
        "full_res_files",
        "preview_files",
        "previews_downscaled",
        "preview_dimensions",
        "plane_ones_ratio",
        "plane_entropy_bits",
        "channel_summaries",
        "contact_sheet_path",
        "manifest_path",
        "reconstruction",
        "sixteen_bit",
        "low_bit_planes",
        "total_output_bytes",
        "width",
        "height",
        "pixels",
        "source_mode",
        "frames",
    }
)

_CANONICAL_VIEW_KEYS: frozenset[str] = frozenset(
    {
        *(f"{ch}_bit_{bit}" for ch in ("r", "g", "b", "a") for bit in range(8)),
        *(f"{ch}_low_{bit}" for ch in ("r", "g", "b", "a") for bit in range(8)),
        "rgb_lsb",
        *(f"remap_{idx}" for idx in range(4)),
    }
)


def _safe_redaction_placeholder(secret: str, *, bracketed: bool) -> str:
    """Return a redaction token that never contains ``secret`` itself."""
    candidates = (
        ("[redacted]", "[xxxx]", "[____]")
        if bracketed
        else ("redacted", "xxxx", "____")
    )
    for token in candidates:
        if secret not in token:
            return token
    return "[*]" if bracketed else "x"


def _redact_secrets(value: Any, secret: str | None) -> Any:
    """Recursively scrub a decrypted passphrase before persisting results."""
    if not secret:
        return value
    token = _safe_redaction_placeholder(secret, bracketed=True)
    if isinstance(value, str):
        return value.replace(secret, token)
    if isinstance(value, list):
        return [_redact_secrets(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            _redact_secrets(k, secret): _redact_secrets(v, secret)
            for k, v in value.items()
        }
    return value


def _redact_path_segments(posix: PurePosixPath, secret: str) -> PurePosixPath:
    """Replace occurrences of ``secret`` across the full relative path and each segment."""
    token = _safe_redaction_placeholder(secret, bracketed=False)
    rel = posix.as_posix()
    for _ in range(5):
        if secret not in rel:
            break
        rel = rel.replace(secret, token)

    parts: list[str] = []
    for raw_part in rel.split("/"):
        if not raw_part:
            continue
        part = raw_part.replace(secret, token)
        if part in {"", ".", ".."}:
            part = token
        parts.append(part)

    if not parts:
        parts = [token]

    result = PurePosixPath(*parts)
    if secret in result.as_posix():
        flat = token.join(parts).replace(secret, token)
        result = PurePosixPath(flat if flat and flat not in {".", ".."} else token)
    return result


def _rename_secret_artifact(
    result_dir: Path,
    original: PurePosixPath,
    redacted: PurePosixPath,
) -> PurePosixPath:
    """Rename an artifact containing a secret on disk so its link stays valid."""
    root = result_dir.resolve()
    src = (root / original.as_posix()).resolve()
    if not src.is_relative_to(root) or not src.exists():
        return redacted

    candidate = redacted
    counter = 1
    while True:
        dst = (root / candidate.as_posix()).resolve()
        if not dst.is_relative_to(root):
            return redacted
        if not dst.exists() or dst == src:
            break
        stem = redacted.stem
        suffix = "".join(redacted.suffixes)
        base_name = stem[: -len(suffix)] if suffix and stem.endswith(suffix) else stem
        new_name = f"{base_name}_{counter}{suffix}"
        candidate = redacted.with_name(new_name)
        counter += 1

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst != src:
        src.rename(dst)
        # Prune now-empty secret-named parent directories under result_dir.
        parent = src.parent
        while parent != root and parent.is_relative_to(root):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return candidate


def _normalize_artifact_relpath(raw: str) -> str | None:
    """Return a clean relative POSIX path or None if invalid."""
    cleaned = raw.strip()
    if not cleaned or PureWindowsPath(cleaned).drive:
        return None
    posix = PurePosixPath(cleaned.replace("\\", "/"))
    if posix.is_absolute() or ".." in posix.parts or not posix.parts:
        return None
    return posix.as_posix()


def _sanitize_files_with_map(
    files: Any,
    *,
    result_dir: Path | None = None,
    secret: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Sanitize artifact paths and return (safe_files, original_to_sanitized_map).

    When ``secret`` appears in an artifact path, the file is renamed on disk
    under ``result_dir`` and the mapping records the exact final relative path
    so structured metadata (such as ``meta.views``) stays consistent with
    ``ToolResult.files`` without weakening password redaction.
    """
    if not isinstance(files, list):
        return [], {}
    safe: list[str] = []
    path_map: dict[str, str] = {}
    for raw in files:
        if not isinstance(raw, str):
            continue
        rel_str = _normalize_artifact_relpath(raw)
        if rel_str is None:
            continue
        if rel_str in path_map:
            safe.append(path_map[rel_str])
            continue
        posix = PurePosixPath(rel_str)
        if secret and secret in rel_str:
            redacted = _redact_path_segments(posix, secret)
            if result_dir is not None:
                redacted = _rename_secret_artifact(result_dir, posix, redacted)
            final_rel = redacted.as_posix()
        else:
            final_rel = rel_str
        path_map[rel_str] = final_rel
        safe.append(final_rel)
    return safe, path_map


def _sanitize_files(
    files: Any,
    *,
    result_dir: Path | None = None,
    secret: str | None = None,
) -> list[str]:
    """Keep only clean relative POSIX paths inside the submission result folder."""
    safe, _ = _sanitize_files_with_map(files, result_dir=result_dir, secret=secret)
    return safe


def _redact_meta_with_artifact_map(
    value: Any,
    secret: str | None,
    path_map: dict[str, str],
    *,
    preserve_canonical_keys: bool = False,
) -> Any:
    """Recursively redact sensitive meta values while preserving structural schema keys
    and mapping known artifact paths to their sanitized on-disk paths.
    """
    if isinstance(value, str):
        if path_map:
            norm = _normalize_artifact_relpath(value)
            if norm is not None and norm in path_map:
                return path_map[norm]
        return _redact_secrets(value, secret)
    if isinstance(value, list):
        return [
            _redact_meta_with_artifact_map(
                item,
                secret,
                path_map,
                preserve_canonical_keys=preserve_canonical_keys,
            )
            for item in value
        ]
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            keep_key = isinstance(k, str) and (
                k in _STRUCTURAL_META_KEYS
                or (preserve_canonical_keys and k in _CANONICAL_VIEW_KEYS)
            )
            new_key = k if keep_key else _redact_secrets(k, secret)
            child_preserve = preserve_canonical_keys or (
                isinstance(k, str)
                and k in {"views", "plane_ones_ratio", "plane_entropy_bits"}
            )
            out[new_key] = _redact_meta_with_artifact_map(
                v,
                secret,
                path_map,
                preserve_canonical_keys=child_preserve,
            )
        return out
    return value


def _build_context(
    context_factory: Callable[..., Any],
    *,
    file_path: Path,
    result_dir: Path,
    mime: str,
    deep: bool,
    password: str | None,
    submission_id: str,
) -> Any:
    """Instantiate AnalyzerContext across minor field-name differences in #159."""
    params = inspect.signature(context_factory).parameters
    kwargs: dict[str, Any] = {
        "mime": mime,
        "deep": deep,
        "password": password,
    }
    if "file_path" in params:
        kwargs["file_path"] = file_path
    elif "image_path" in params:
        kwargs["image_path"] = file_path
    elif "path" in params:
        kwargs["path"] = file_path
    if "result_dir" in params:
        kwargs["result_dir"] = result_dir
    if "submission_id" in params:
        kwargs["submission_id"] = submission_id
    return context_factory(**kwargs)


def _check_skip_reason(analyzer: Any, context: Any) -> str | None:
    """Check whether an analyzer should be skipped without invoking ``run``."""
    skip_fn = getattr(analyzer, "skip_reason", None)
    if callable(skip_fn):
        return skip_fn(context)
    supported = getattr(analyzer, "supported_mimes", ())
    if supported:
        mime = str(getattr(context, "mime", "")).split(";", 1)[0].strip().lower()
        mime_group = f"{mime.split('/', 1)[0]}/*" if "/" in mime else ""
        accepted = {str(m).strip().lower() for m in supported}
        if not ({mime, mime_group, "*/*"} & accepted):
            return f"Unsupported MIME type: {mime}"
    if getattr(analyzer, "deep_only", False) and not getattr(context, "deep", False):
        return "Requires deep analysis mode"
    if getattr(analyzer, "needs_password", False) and not getattr(
        context, "password", None
    ):
        return "Requires a passphrase"
    return None


def _to_tool_result(
    *,
    submission_id: str,
    tool_name: str,
    payload: dict[str, Any],
    duration_ms: int,
    password: str | None,
    result_dir: Path | None = None,
) -> ToolResult:
    """Convert raw analyzer output into a validated, password-redacted ToolResult."""
    raw_status = str(payload.get("status", "error"))
    analyzer_status = (
        raw_status if raw_status in _VALID_ANALYZER_STATUSES else "error"
    )
    tool_status = _STATUS_TO_TOOL_STATUS[analyzer_status]

    raw_summary = _redact_secrets(payload.get("summary"), password)
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        summary = "Analyzer completed." if tool_status == "ok" else "Analyzer failed."
    else:
        summary = raw_summary.strip()[:500]

    safe_files, path_map = _sanitize_files_with_map(
        payload.get("files", []),
        result_dir=result_dir,
        secret=password,
    )
    text_output = _redact_secrets(payload.get("output", ""), password)
    meta = _redact_meta_with_artifact_map(
        payload.get("meta", {}),
        password,
        path_map,
    )

    return ToolResult(
        submission_id=submission_id,
        tool=tool_name,
        status=tool_status,
        summary=summary,
        output={
            "analyzer_status": analyzer_status,
            "text": text_output if isinstance(text_output, str) else "",
            "meta": meta if isinstance(meta, dict) else {},
        },
        files=safe_files,
        duration_ms=max(0, duration_ms),
    )


def load_analyzers() -> tuple[Callable[..., Any], Sequence[Any]]:
    """Load registered analyzers from #159, falling back to the stub if unmerged."""
    try:
        from app.analyzers.base import AnalyzerContext
        from app.analyzers.registry import discover_analyzers
    except ModuleNotFoundError as exc:
        if exc.name not in {
            "app.analyzers",
            "app.analyzers.base",
            "app.analyzers.registry",
        }:
            raise
        return load_stub_analyzers()

    discovered = discover_analyzers()
    if isinstance(discovered, dict):
        analyzers = tuple(
            cls() if isinstance(cls, type) else cls
            for _, cls in sorted(discovered.items())
        )
    else:
        analyzers = tuple(
            cls() if isinstance(cls, type) else cls for cls in discovered
        )
    return AnalyzerContext, analyzers


def _resolve_results_root(upload_dir: Path) -> Path:
    if settings.results_dir:
        return Path(settings.results_dir)
    return upload_dir / "results"


async def _persist_result(
    tools: ToolResultRepository, result: ToolResult
) -> None:
    """Save or replace a tool result without creating duplicate rows."""
    upsert_fn = getattr(tools, "upsert", None)
    if callable(upsert_fn):
        await upsert_fn(result)
    else:
        await tools.add(result)


async def process_submission(
    submission_id: str,
    submissions: SubmissionRepository,
    tools: ToolResultRepository,
    *,
    context_factory: Callable[..., Any] | None = None,
    analyzers: Sequence[Any] | None = None,
    upload_dir: Path | None = None,
    results_root: Path | None = None,
    runner: Callable[[Any, Any, float], dict[str, Any]] = run_analyzer_isolated,
    global_time_limit: float | None = None,
    password_decryptor: Callable[[str], str] = _default_decrypt_password,
    attempt_id: str | None = None,
    event_publisher: Callable[..., Any] = publish_submission_event,
) -> Submission | None:
    """Claim a queued submission, run all analyzers safely, and persist each result."""
    submission = await submissions.get(submission_id)
    if submission is None:
        logger.warning("Submission %s not found; skipping job", submission_id)
        return None

    if submission.status != "queued":
        logger.info(
            "Submission %s already claimed or not queued (status=%s)",
            submission.id,
            submission.status,
        )
        return submission

    if context_factory is None or analyzers is None:
        try:
            loaded_factory, loaded_analyzers = load_analyzers()
        except Exception:
            logger.exception(
                "Analyzer discovery failed for submission %s", submission.id
            )
            await submissions.set_status(submission.id, "failed")
            raise
        context_factory = context_factory or loaded_factory
        analyzers = loaded_analyzers if analyzers is None else analyzers

    valid_analyzers = [
        a
        for a in analyzers
        if isinstance(getattr(a, "name", None), str)
        and _TOOL_NAME_RE.fullmatch(a.name)
    ]

    if attempt_id is not None:
        claimed = await submissions.claim_for_processing(
            submission.id, len(valid_analyzers), attempt_id=attempt_id
        )
    else:
        claimed = await submissions.claim_for_processing(
            submission.id, len(valid_analyzers)
        )
    if not claimed:
        logger.info(
            "Submission %s already claimed or not queued (status=%s)",
            submission.id,
            submission.status,
        )
        return submission

    total_planned = len(valid_analyzers)

    async def _emit(event_name: str, payload: dict[str, Any]) -> None:
        try:
            maybe_coro = event_publisher(submission.id, event_name, payload)
            if inspect.isawaitable(maybe_coro):
                await maybe_coro
        except Exception as exc:  # noqa: BLE001 - publishing never fails analysis
            logger.debug(
                "Event publish failed for %s (%s): %s",
                submission.id,
                event_name,
                exc,
            )

    try:
        resolved_upload_dir = (
            upload_dir if upload_dir is not None else Path(settings.upload_dir)
        )
        image_path = resolved_upload_dir / f"{submission.sha256}.bin"
        if not image_path.is_file():
            logger.error("Uploaded file missing for submission %s", submission.id)
            await submissions.set_status(submission.id, "failed")
            await _emit(
                "failed",
                {
                    "submission_id": submission.id,
                    "status": "failed",
                    "progress": 0,
                    "completed_tools": 0,
                    "total_tools": total_planned,
                },
            )
            return await submissions.get(submission.id)

        password: str | None = None
        if submission.encrypted_password:
            try:
                password = password_decryptor(submission.encrypted_password)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Failed to decrypt passphrase for submission %s (%s)",
                    submission.id,
                    type(exc).__name__,
                )
                await submissions.set_status(submission.id, "failed")
                await _emit(
                    "failed",
                    {
                        "submission_id": submission.id,
                        "status": "failed",
                        "progress": 0,
                        "completed_tools": 0,
                        "total_tools": total_planned,
                    },
                )
                return await submissions.get(submission.id)

        resolved_results_root = (
            results_root
            if results_root is not None
            else _resolve_results_root(resolved_upload_dir)
        )
        submission_result_dir = resolved_results_root / submission.id
        submission_result_dir.mkdir(parents=True, exist_ok=True)

        deep = bool(submission.options.get("deep", False))
        context = _build_context(
            context_factory,
            file_path=image_path,
            result_dir=submission_result_dir,
            mime=submission.mime,
            deep=deep,
            password=password,
            submission_id=submission.id,
        )

        saved_by_tool = {
            r.tool: r for r in await tools.list_for_submission(submission.id)
        }
        completed_tools = {
            tool_name
            for tool_name, saved in saved_by_tool.items()
            if saved.status in {"ok", "skipped"}
        }
        finished_tool_names: set[str] = set(saved_by_tool.keys())
        pub_status, init_progress, total_tools = compute_submission_progress(
            "running", len(finished_tool_names), total_planned
        )
        await _emit(
            "progress",
            {
                "submission_id": submission.id,
                "status": pub_status,
                "progress": init_progress,
                "completed_tools": len(finished_tool_names),
                "total_tools": total_tools,
            },
        )

        soft_limit = (
            global_time_limit
            if global_time_limit is not None
            else max(1.0, float(settings.job_timeout_seconds - 15))
        )
        deadline = monotonic() + soft_limit

        for analyzer in valid_analyzers:
            if analyzer.name in completed_tools:
                continue
            started = monotonic()
            skip_failed = False
            reason: str | None = None
            try:
                reason = _check_skip_reason(analyzer, context)
            except Exception as exc:  # noqa: BLE001 - isolate buggy skip_reason()
                logger.error(
                    "skip_reason() failed for %s on submission %s (%s)",
                    analyzer.name,
                    submission.id,
                    type(exc).__name__,
                )
                payload: dict[str, Any] = {
                    "status": "error",
                    "summary": f"Analyzer skip check failed ({type(exc).__name__}).",
                }
                duration_ms = int((monotonic() - started) * 1000)
                skip_failed = True

            if not skip_failed:
                if reason is not None:
                    payload = {"status": "skipped", "summary": reason}
                    duration_ms = 0
                else:
                    remaining = deadline - monotonic()
                    per_tool_timeout = float(
                        getattr(
                            analyzer, "timeout", settings.default_tool_timeout_seconds
                        )
                    )
                    effective_timeout = min(per_tool_timeout, remaining)
                    if effective_timeout <= 0:
                        payload = {
                            "status": "timeout",
                            "summary": "Global job time limit reached.",
                        }
                        duration_ms = 0
                    else:
                        try:
                            payload = await asyncio.to_thread(
                                runner, analyzer, context, effective_timeout
                            )
                        except Exception as exc:  # noqa: BLE001 - never let one tool kill the job
                            logger.error(
                                "Runner failed for %s on submission %s (%s)",
                                analyzer.name,
                                submission.id,
                                type(exc).__name__,
                            )
                            payload = {
                                "status": "error",
                                "summary": f"Analyzer failed unexpectedly ({type(exc).__name__}).",
                            }
                        duration_ms = int((monotonic() - started) * 1000)

            try:
                tool_result = _to_tool_result(
                    submission_id=submission.id,
                    tool_name=analyzer.name,
                    payload=payload,
                    duration_ms=duration_ms,
                    password=password,
                    result_dir=submission_result_dir,
                )
            except Exception as exc:  # noqa: BLE001 - isolate malformed output validation
                logger.error(
                    "Invalid result from %s on submission %s (%s)",
                    analyzer.name,
                    submission.id,
                    type(exc).__name__,
                )
                tool_result = ToolResult(
                    submission_id=submission.id,
                    tool=analyzer.name,
                    status="error",
                    summary=f"Analyzer returned invalid result ({type(exc).__name__}).",
                    output={"analyzer_status": "error", "text": "", "meta": {}},
                    files=[],
                    duration_ms=max(0, duration_ms),
                )
            persisted_result = tool_result
            try:
                await _persist_result(tools, tool_result)
            except (InvalidDocument, OverflowError, UnicodeEncodeError) as exc:
                logger.error(
                    "Could not serialize result for %s on submission %s (%s)",
                    analyzer.name,
                    submission.id,
                    type(exc).__name__,
                )
                fallback = ToolResult(
                    submission_id=submission.id,
                    tool=analyzer.name,
                    status="error",
                    summary="Could not serialize analyzer result.",
                    output={"analyzer_status": "error", "text": "", "meta": {}},
                    files=[],
                    duration_ms=max(0, duration_ms),
                )
                await _persist_result(tools, fallback)
                persisted_result = fallback

            finished_tool_names.add(persisted_result.tool)
            pub_status, progress_pct, total_tools = compute_submission_progress(
                "running", len(finished_tool_names), total_planned
            )
            await _emit(
                "tool_finished",
                {
                    "submission_id": submission.id,
                    "status": pub_status,
                    "progress": progress_pct,
                    "completed_tools": len(finished_tool_names),
                    "total_tools": total_tools,
                    "result": persisted_result.model_dump(mode="json"),
                },
            )

        await submissions.set_status(submission.id, "completed")
        done_status, done_progress, done_total = compute_submission_progress(
            "completed", len(finished_tool_names), total_planned
        )
        await _emit(
            "done",
            {
                "submission_id": submission.id,
                "status": done_status,
                "progress": done_progress,
                "completed_tools": len(finished_tool_names),
                "total_tools": done_total,
            },
        )
    except Exception:
        logger.exception("Fatal error while processing submission %s", submission.id)
        await submissions.set_status(submission.id, "failed")
        await _emit(
            "failed",
            {
                "submission_id": submission.id,
                "status": "failed",
                "progress": 0,
                "completed_tools": 0,
                "total_tools": total_planned,
            },
        )
        raise

    return await submissions.get(submission.id)


async def _run_job_async(submission_id: str, attempt_id: str) -> None:
    await connect()
    try:
        db = get_database()
        await process_submission(
            submission_id,
            SubmissionRepository(db),
            ToolResultRepository(db),
            attempt_id=attempt_id,
        )
    finally:
        await disconnect()


def analyze_submission(submission_id: str) -> None:
    """RQ worker entrypoint invoked by ``rq worker default``."""
    attempt_id = uuid4().hex
    current_job = get_current_job()
    if current_job is not None:
        current_job.meta["attempt_id"] = attempt_id
        current_job.save_meta()
    asyncio.run(_run_job_async(submission_id, attempt_id))


async def _mark_submission_failed_on_callback(
    submission_id: str, attempt_id: str | None = None
) -> bool:
    """Mark a still-running submission as failed when its RQ job fails or times out."""
    await connect()
    try:
        db = get_database()
        return await SubmissionRepository(db).mark_failed_if_running(
            submission_id, attempt_id=attempt_id
        )
    finally:
        await disconnect()


def handle_job_failure(
    job: Job,
    connection: Any,
    exc_type: Any,
    exc_value: Any,
    traceback: Any,
) -> None:
    """RQ ``on_failure`` callback: mark running submission failed without losing results.

    Guards against late callbacks overwriting a submission that has already
    completed, been requeued, or been superseded by a newer retry attempt.
    """
    if not job.args:
        return
    submission_id = str(job.args[0])
    meta = getattr(job, "meta", None)
    attempt_id = meta.get("attempt_id") if isinstance(meta, Mapping) else None
    if not isinstance(attempt_id, str) or not attempt_id:
        logger.info(
            "Ignoring failure callback for %s; job %s has no recorded attempt_id",
            submission_id,
            job.id,
        )
        return

    if connection is not None and job.id:
        try:
            current = Queue(job.origin or "default", connection=connection).fetch_job(
                job.id
            )
        except Exception:  # noqa: BLE001 - best-effort Redis check
            current = None
        if current is not None and (
            current.is_queued
            or (
                current.enqueued_at is not None
                and job.enqueued_at is not None
                and current.enqueued_at > job.enqueued_at
            )
        ):
            logger.info(
                "Ignoring late failure callback for %s; newer job %s is active or queued",
                submission_id,
                job.id,
            )
            return

    exc_name = getattr(exc_type, "__name__", str(exc_type))
    logger.error(
        "RQ job %s for submission %s (attempt=%s) failed (%s); marking running submission failed",
        job.id,
        submission_id,
        attempt_id,
        exc_name,
    )
    marked = asyncio.run(
        _mark_submission_failed_on_callback(submission_id, attempt_id=attempt_id)
    )
    if marked:
        publish_submission_event_sync(
            submission_id,
            "failed",
            {
                "submission_id": submission_id,
                "status": "failed",
                "progress": 0,
                "completed_tools": 0,
                "total_tools": 0,
            },
        )
