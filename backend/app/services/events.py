"""Redis Pub/Sub event bus and SSE formatting helpers for live submission progress."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

import redis
import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app.config import settings
from app.models import Submission, ToolResult

logger = logging.getLogger(__name__)

CHANNEL_PREFIX = "tartarus:submission:"
CHANNEL_SUFFIX = ":events"
TERMINAL_EVENT_TYPES = frozenset({"done", "failed", "expired"})

_shared_async_redis: aioredis.Redis | None = None


def submission_events_channel(submission_id: str) -> str:
    """Return the Redis Pub/Sub channel scoped strictly to one submission."""
    return f"{CHANNEL_PREFIX}{submission_id}{CHANNEL_SUFFIX}"


def compute_submission_progress(
    status: str, completed_tools: int, planned_analyzers: int
) -> tuple[str, int, int]:
    """Normalize public status, progress percentage, and total tool count."""
    total_tools = max(planned_analyzers, completed_tools)
    if status == "completed" or status == "done":
        return "done", 100, total_tools
    if status == "expired":
        return "expired", 0, 0
    if status == "failed":
        progress = (
            min(99, (100 * completed_tools) // total_tools)
            if total_tools > 0
            else 0
        )
        return "failed", progress, total_tools
    progress = 0
    if status == "running" and planned_analyzers > 0:
        progress = min(99, (100 * completed_tools) // planned_analyzers)
    return status, progress, total_tools


def build_snapshot_payload(
    submission: Submission, results: Sequence[ToolResult]
) -> dict[str, Any]:
    """Build the initial/recovery snapshot payload for a submission."""
    finished_tools = len({result.tool for result in results})
    public_status, progress, total_tools = compute_submission_progress(
        submission.status, finished_tools, submission.planned_analyzers
    )
    return {
        "submission_id": submission.id,
        "status": public_status,
        "progress": progress,
        "completed_tools": finished_tools,
        "total_tools": total_tools,
        "results": [result.model_dump(mode="json") for result in results],
    }


def format_sse(
    event: str,
    data: Mapping[str, Any],
    *,
    event_id: str | None = None,
    retry_ms: int | None = None,
) -> str:
    """Serialize an event dictionary into a valid Server-Sent Events frame."""
    lines: list[str] = []
    if retry_ms is not None and retry_ms > 0:
        lines.append(f"retry: {retry_ms}")
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    encoded = json.dumps(data, separators=(",", ":"), default=str)
    for line in encoded.splitlines():
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def get_event_redis(redis_url: str | None = None) -> aioredis.Redis:
    """Return a shared async Redis client with bounded connection pooling."""
    global _shared_async_redis
    if redis_url is not None and redis_url != settings.redis_url:
        return aioredis.from_url(
            redis_url,
            decode_responses=True,
            max_connections=64,
            socket_connect_timeout=2.0,
        )
    if _shared_async_redis is None:
        _shared_async_redis = aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=128,
            socket_connect_timeout=2.0,
        )
    return _shared_async_redis


async def close_event_redis() -> None:
    """Close the shared async Redis connection pool on application shutdown."""
    global _shared_async_redis
    client = _shared_async_redis
    _shared_async_redis = None
    if client is not None:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 - best-effort shutdown cleanup
            logger.debug("Ignoring error while closing shared Redis event client")


async def publish_submission_event(
    submission_id: str,
    event: str,
    payload: Mapping[str, Any],
    *,
    redis_url: str | None = None,
) -> bool:
    """Publish one submission-scoped event to Redis Pub/Sub (best-effort)."""
    envelope = {"event": event, "data": dict(payload)}
    encoded = json.dumps(envelope, separators=(",", ":"), default=str)
    channel = submission_events_channel(submission_id)

    client: aioredis.Redis | None = None
    try:
        client = aioredis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        await client.publish(channel, encoded)
        return True
    except (RedisError, OSError) as exc:
        logger.debug(
            "Skipping Redis event publish for %s (%s): %s",
            submission_id,
            event,
            exc,
        )
        return False
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring Redis close error after publish: %s", exc)


def publish_submission_event_sync(
    submission_id: str,
    event: str,
    payload: Mapping[str, Any],
    *,
    redis_url: str | None = None,
) -> bool:
    """Synchronous Redis Pub/Sub publish helper for RQ failure callbacks."""
    envelope = {"event": event, "data": dict(payload)}
    encoded = json.dumps(envelope, separators=(",", ":"), default=str)
    channel = submission_events_channel(submission_id)

    client: redis.Redis[str] | None = None
    try:
        client = redis.Redis.from_url(
            redis_url or settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )
        client.publish(channel, encoded)
        return True
    except (RedisError, OSError) as exc:
        logger.debug(
            "Skipping sync Redis event publish for %s (%s): %s",
            submission_id,
            event,
            exc,
        )
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring sync Redis close error after publish: %s", exc)


@asynccontextmanager
async def subscribe_submission_events(
    submission_id: str,
    *,
    redis_client: aioredis.Redis | None = None,
) -> AsyncIterator[Any]:
    """Subscribe to a submission's Redis Pub/Sub channel and always clean up."""
    client = redis_client or get_event_redis()
    channel = submission_events_channel(submission_id)
    pubsub = client.pubsub(ignore_subscribe_messages=True)
    subscribed = False
    try:
        await pubsub.subscribe(channel)
        subscribed = True
        yield pubsub
    finally:
        if subscribed:
            try:
                await pubsub.unsubscribe(channel)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring Redis unsubscribe error for %s: %s", submission_id, exc)
        try:
            await pubsub.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ignoring Redis pubsub close error for %s: %s", submission_id, exc)
