"""Server-Sent Events (SSE) endpoint for live submission progress and tool results."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from app.api.deps import get_submission_repository, get_tool_result_repository
from app.db.repository import SubmissionRepository, ToolResultRepository
from app.services.events import (
    TERMINAL_EVENT_TYPES,
    build_snapshot_payload,
    format_sse,
    subscribe_submission_events,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])

SSE_RETRY_MS = 2000
PUBSUB_POLL_TIMEOUT_SECONDS = 0.5
KEEPALIVE_INTERVAL_SECONDS = 15.0
DB_TERMINAL_CHECK_INTERVAL_SECONDS = 5.0

EventSubscriberFactory = Callable[[str], AbstractAsyncContextManager[Any]]


def _is_terminal_submission_status(status: str) -> bool:
    normalized = "done" if status == "completed" else status
    return normalized in TERMINAL_EVENT_TYPES


def get_event_subscriber() -> EventSubscriberFactory:
    """Return the async context manager factory used to subscribe to submission events."""
    return subscribe_submission_events


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _is_expired(status: str, expires_at: datetime) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return status == "expired" or expires_at <= _utcnow()


def _expired_payload(submission_id: str) -> dict[str, Any]:
    return {
        "submission_id": submission_id,
        "status": "expired",
        "progress": 0,
        "completed_tools": 0,
        "total_tools": 0,
    }


async def _load_snapshot_or_expired(
    submission: Any,
    tools: ToolResultRepository,
    *,
    snapshot_event_id: str,
    expired_event_id: str,
    retry_ms: int | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Fetch tool results and recheck expiry immediately before formatting a snapshot."""
    if _is_expired(submission.status, submission.expires_at):
        return (
            True,
            None,
            format_sse(
                "expired",
                _expired_payload(submission.id),
                event_id=expired_event_id,
            ),
        )
    results = await tools.list_for_submission(submission.id)
    if _is_expired(submission.status, submission.expires_at):
        return (
            True,
            None,
            format_sse(
                "expired",
                _expired_payload(submission.id),
                event_id=expired_event_id,
            ),
        )
    snapshot = build_snapshot_payload(submission, results)
    return (
        False,
        snapshot,
        format_sse(
            "snapshot",
            snapshot,
            event_id=snapshot_event_id,
            retry_ms=retry_ms,
        ),
    )


def _tool_result_fingerprint(result: dict[str, Any]) -> str:
    """Return a canonical fingerprint for a tool result so identical duplicates are filtered while updates pass through."""
    return json.dumps(result, sort_keys=True, separators=(",", ":"), default=str)


def _parse_pubsub_message(raw_message: Any) -> tuple[str, dict[str, Any]] | None:
    """Extract (event_name, data_dict) from a Redis Pub/Sub message."""
    if not isinstance(raw_message, dict):
        return None
    if raw_message.get("type") not in {"message", None}:
        return None
    raw_data = raw_message.get("data")
    if isinstance(raw_data, (bytes, bytearray)):
        raw_data = raw_data.decode("utf-8", errors="replace")
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            return None
    elif isinstance(raw_data, dict):
        parsed = raw_data
    else:
        return None

    if not isinstance(parsed, dict):
        return None
    event_name = parsed.get("event")
    payload = parsed.get("data")
    if not isinstance(event_name, str) or not isinstance(payload, dict):
        return None
    return event_name, payload


@router.get("/submissions/{submission_id}/events")
async def stream_submission_events(
    submission_id: str,
    request: Request,
    submissions: Annotated[SubmissionRepository, Depends(get_submission_repository)],
    tools: Annotated[ToolResultRepository, Depends(get_tool_result_repository)],
    subscriber_factory: Annotated[
        EventSubscriberFactory, Depends(get_event_subscriber)
    ],
) -> StreamingResponse:
    """Stream live submission progress and tool-finished events over SSE."""
    initial_submission = await submissions.get(submission_id)
    if initial_submission is None:
        raise HTTPException(status_code=404, detail="Submission not found")

    if _is_expired(initial_submission.status, initial_submission.expires_at):
        async def expired_stream() -> AsyncIterator[str]:
            yield format_sse(
                "expired",
                _expired_payload(initial_submission.id),
                event_id=f"{initial_submission.id}:expired",
            )

        return StreamingResponse(
            expired_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def event_generator() -> AsyncIterator[str]:
        sent_tools: dict[str, str] = {}
        seq = 0

        try:
            async with subscriber_factory(submission_id) as pubsub:
                # Read DB snapshot AFTER subscribing so no event can be missed
                # in the window between the snapshot query and Redis SUBSCRIBE.
                current = await submissions.get(submission_id)
                if current is None:
                    return
                current_expires_at = current.expires_at
                seq += 1
                expired, snapshot, frame = await _load_snapshot_or_expired(
                    current,
                    tools,
                    snapshot_event_id=f"{submission_id}:snapshot:{seq}",
                    expired_event_id=f"{submission_id}:expired:{seq}",
                    retry_ms=SSE_RETRY_MS,
                )
                if expired or snapshot is None:
                    yield frame
                    return

                for item in snapshot["results"]:
                    if isinstance(item, dict):
                        tool_name = item.get("tool")
                        if isinstance(tool_name, str):
                            sent_tools[tool_name] = _tool_result_fingerprint(item)

                yield frame

                if snapshot["status"] in TERMINAL_EVENT_TYPES:
                    seq += 1
                    yield format_sse(
                        snapshot["status"],
                        {
                            "submission_id": snapshot["submission_id"],
                            "status": snapshot["status"],
                            "progress": snapshot["progress"],
                            "completed_tools": snapshot["completed_tools"],
                            "total_tools": snapshot["total_tools"],
                        },
                        event_id=f"{submission_id}:{snapshot['status']}:{seq}",
                    )
                    return

                last_activity = monotonic()
                last_db_check = last_activity

                while True:
                    if await request.is_disconnected():
                        break

                    try:
                        raw_msg = await pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=PUBSUB_POLL_TIMEOUT_SECONDS,
                        )
                    except asyncio.CancelledError:
                        raise
                    except (RedisError, OSError) as exc:
                        logger.warning(
                            "Redis Pub/Sub read failed for submission %s: %s",
                            submission_id,
                            exc,
                        )
                        break

                    if raw_msg is None:
                        if _is_expired("running", current_expires_at):
                            seq += 1
                            yield format_sse(
                                "expired",
                                _expired_payload(submission_id),
                                event_id=f"{submission_id}:expired:{seq}",
                            )
                            break
                        now = monotonic()
                        if now - last_db_check >= DB_TERMINAL_CHECK_INTERVAL_SECONDS:
                            last_db_check = now
                            latest = await submissions.get(submission_id)
                            if latest is None:
                                break
                            current_expires_at = latest.expires_at
                            if _is_expired(latest.status, latest.expires_at):
                                seq += 1
                                yield format_sse(
                                    "expired",
                                    _expired_payload(latest.id),
                                    event_id=f"{submission_id}:expired:{seq}",
                                )
                                break
                            if _is_terminal_submission_status(latest.status):
                                seq += 1
                                expired, latest_snapshot, frame = (
                                    await _load_snapshot_or_expired(
                                        latest,
                                        tools,
                                        snapshot_event_id=f"{submission_id}:snapshot:{seq}",
                                        expired_event_id=f"{submission_id}:expired:{seq}",
                                    )
                                )
                                if expired or latest_snapshot is None:
                                    yield frame
                                    break
                                yield frame
                                seq += 1
                                yield format_sse(
                                    latest_snapshot["status"],
                                    {
                                        "submission_id": latest_snapshot[
                                            "submission_id"
                                        ],
                                        "status": latest_snapshot["status"],
                                        "progress": latest_snapshot["progress"],
                                        "completed_tools": latest_snapshot[
                                            "completed_tools"
                                        ],
                                        "total_tools": latest_snapshot["total_tools"],
                                    },
                                    event_id=f"{submission_id}:{latest_snapshot['status']}:{seq}",
                                )
                                break

                        if now - last_activity >= KEEPALIVE_INTERVAL_SECONDS:
                            last_activity = now
                            yield ": keepalive\n\n"
                        continue

                    if _is_expired("running", current_expires_at):
                        seq += 1
                        yield format_sse(
                            "expired",
                            _expired_payload(submission_id),
                            event_id=f"{submission_id}:expired:{seq}",
                        )
                        break

                    parsed = _parse_pubsub_message(raw_msg)
                    if parsed is None:
                        continue

                    event_name, payload = parsed
                    if payload.get("submission_id") not in {None, submission_id}:
                        continue

                    if event_name == "tool_finished":
                        result_obj = payload.get("result")
                        tool_name = (
                            result_obj.get("tool")
                            if isinstance(result_obj, dict)
                            else None
                        )
                        if isinstance(tool_name, str) and isinstance(result_obj, dict):
                            fingerprint = _tool_result_fingerprint(result_obj)
                            if sent_tools.get(tool_name) == fingerprint:
                                continue
                            sent_tools[tool_name] = fingerprint

                    if event_name in TERMINAL_EVENT_TYPES:
                        latest = await submissions.get(submission_id)
                        if latest is None:
                            break
                        current_expires_at = latest.expires_at
                        if _is_expired(latest.status, latest.expires_at):
                            seq += 1
                            yield format_sse(
                                "expired",
                                _expired_payload(latest.id),
                                event_id=f"{submission_id}:expired:{seq}",
                            )
                            break
                        if not _is_terminal_submission_status(latest.status):
                            # Ignore stale terminal events from an earlier attempt while a retry is active.
                            continue
                        seq += 1
                        expired, latest_snapshot, frame = (
                            await _load_snapshot_or_expired(
                                latest,
                                tools,
                                snapshot_event_id=f"{submission_id}:snapshot:{seq}",
                                expired_event_id=f"{submission_id}:expired:{seq}",
                            )
                        )
                        if expired or latest_snapshot is None:
                            yield frame
                            break
                        yield frame
                        seq += 1
                        last_activity = monotonic()
                        yield format_sse(
                            latest_snapshot["status"],
                            {
                                "submission_id": latest_snapshot["submission_id"],
                                "status": latest_snapshot["status"],
                                "progress": latest_snapshot["progress"],
                                "completed_tools": latest_snapshot["completed_tools"],
                                "total_tools": latest_snapshot["total_tools"],
                            },
                            event_id=f"{submission_id}:{latest_snapshot['status']}:{seq}",
                        )
                        break

                    seq += 1
                    last_activity = monotonic()
                    yield format_sse(
                        event_name,
                        payload,
                        event_id=f"{submission_id}:{event_name}:{seq}",
                    )
        except asyncio.CancelledError:
            raise
        except (RedisError, OSError) as exc:
            logger.warning(
                "Could not open Redis Pub/Sub stream for submission %s: %s",
                submission_id,
                exc,
            )
            current = await submissions.get(submission_id)
            if current is not None:
                _expired, _snapshot, frame = await _load_snapshot_or_expired(
                    current,
                    tools,
                    snapshot_event_id=f"{submission_id}:snapshot:fallback",
                    expired_event_id=f"{submission_id}:expired:fallback",
                    retry_ms=SSE_RETRY_MS,
                )
                yield frame

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
