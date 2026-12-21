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
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from time import monotonic
from typing import Any

from bson.errors import InvalidDocument
from pydantic import BaseModel

from app.config import settings
from app.db.client import connect, disconnect, get_database
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.models import Submission, ToolResult, ToolStatus
from app.workers.analyzer_stub import load_stub_analyzers


def _default_decrypt_password(encrypted: str) -> str:
    from app.services.passwords import decrypt_password

    return decrypt_password(encrypted)

logger = logging.getLogger(__name__)

MAX_RESULT_BYTES = 2 * 1024 * 1024
TERMINATE_GRACE_SECONDS = 1.5
_TOOL_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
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
    try:
        raw_result = analyzer.run(context)
        data = _serialize_result(raw_result)
        payload = json.dumps(data, ensure_ascii=False, default=str)
        if len(payload.encode("utf-8")) > MAX_RESULT_BYTES:
            payload = json.dumps(
                {"status": "error", "summary": "Analyzer output exceeded size limit."}
            )
    except Exception as exc:  # noqa: BLE001 - isolate arbitrary plugin crashes
        payload = json.dumps(
            {
                "status": "error",
                "summary": f"Analyzer failed unexpectedly ({type(exc).__name__}).",
            }
        )
    Path(destination).write_text(payload, encoding="utf-8")


def _terminate_process_group(process: multiprocessing.Process) -> None:
    """Gracefully terminate, then force-kill, the child's entire process group."""
    pid = process.pid
    if pid is None:
        return

    if os.name == "posix":
        for sig, wait_s in ((signal.SIGTERM, TERMINATE_GRACE_SECONDS), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                if process.is_alive():
                    process.kill()
            process.join(timeout=wait_s)
            if not process.is_alive():
                return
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


def _redact_secrets(value: Any, secret: str | None) -> Any:
    """Recursively scrub a decrypted passphrase before persisting results."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, list):
        return [_redact_secrets(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            _redact_secrets(k, secret): _redact_secrets(v, secret)
            for k, v in value.items()
        }
    return value


def _sanitize_files(files: Any) -> list[str]:
    """Keep only clean relative POSIX paths inside the submission result folder."""
    if not isinstance(files, list):
        return []
    safe: list[str] = []
    for raw in files:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or PureWindowsPath(cleaned).drive:
            continue
        posix = PurePosixPath(cleaned.replace("\\", "/"))
        if not posix.is_absolute() and ".." not in posix.parts and posix.parts:
            safe.append(posix.as_posix())
    return safe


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

    text_output = _redact_secrets(payload.get("output", ""), password)
    meta = _redact_secrets(payload.get("meta", {}), password)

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
        files=_sanitize_files(payload.get("files", [])),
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
) -> Submission | None:
    """Claim a queued submission, run all analyzers safely, and persist each result."""
    submission = await submissions.get(submission_id)
    if submission is None:
        logger.warning("Submission %s not found; skipping job", submission_id)
        return None

    if context_factory is None or analyzers is None:
        loaded_factory, loaded_analyzers = load_analyzers()
        context_factory = context_factory or loaded_factory
        analyzers = loaded_analyzers if analyzers is None else analyzers

    valid_analyzers = [
        a
        for a in analyzers
        if isinstance(getattr(a, "name", None), str)
        and _TOOL_NAME_RE.fullmatch(a.name)
    ]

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

    resolved_upload_dir = upload_dir if upload_dir is not None else Path(settings.upload_dir)
    image_path = resolved_upload_dir / f"{submission.sha256}.bin"
    if not image_path.is_file():
        logger.error("Uploaded file missing for submission %s", submission.id)
        await submissions.set_status(submission.id, "failed")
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

    soft_limit = (
        global_time_limit
        if global_time_limit is not None
        else max(1.0, float(settings.job_timeout_seconds - 15))
    )
    deadline = monotonic() + soft_limit

    try:
        for analyzer in valid_analyzers:
            started = monotonic()
            reason = _check_skip_reason(analyzer, context)
            if reason is not None:
                payload: dict[str, Any] = {"status": "skipped", "summary": reason}
                duration_ms = 0
            else:
                remaining = deadline - monotonic()
                per_tool_timeout = float(
                    getattr(analyzer, "timeout", settings.default_tool_timeout_seconds)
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

            tool_result = _to_tool_result(
                submission_id=submission.id,
                tool_name=analyzer.name,
                payload=payload,
                duration_ms=duration_ms,
                password=password,
            )
            try:
                await tools.add(tool_result)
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
                await tools.add(fallback)

        await submissions.set_status(submission.id, "completed")
    except Exception:
        logger.exception("Fatal error while processing submission %s", submission.id)
        await submissions.set_status(submission.id, "failed")
        raise

    return await submissions.get(submission.id)


async def _run_job_async(submission_id: str) -> None:
    await connect()
    try:
        db = get_database()
        await process_submission(
            submission_id,
            SubmissionRepository(db),
            ToolResultRepository(db),
        )
    finally:
        await disconnect()


def analyze_submission(submission_id: str) -> None:
    """RQ worker entrypoint invoked by ``rq worker default``."""
    asyncio.run(_run_job_async(submission_id))
