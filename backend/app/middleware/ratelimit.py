"""Check quotas before FastAPI reads the multipart stream."""

import logging
import math
import re
import time
from ipaddress import ip_address

from limits import parse
from redis.exceptions import RedisError
from slowapi import Limiter
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.config import settings
from app.workers import queue

logger = logging.getLogger(__name__)
KEY_PREFIX = "tartarus:rl"
READ_PATH = re.compile(r"/api/submissions/[^/]+(?:/files/.*|/events)?")


def client_ip(request):
    # Uvicorn owns proxy trust. Never reinterpret X-Forwarded-For here.
    host = request.client.host if request.client else "unknown"
    try:
        address = ip_address(host)
    except ValueError:
        return host
    return str(getattr(address, "ipv4_mapped", None) or address)


def unavailable(full=False):
    detail = (
        "Analysis queue is full. Please try again later."
        if full
        else "Analysis service unavailable."
    )
    return JSONResponse({"detail": detail}, status_code=503)


class QueueCapacityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"] == "/api/upload"
        ):
            try:
                await run_in_threadpool(queue.check_capacity)
            except (queue.QueueFullError, RedisError) as exc:
                return await unavailable(isinstance(exc, queue.QueueFullError))(
                    scope, receive, send
                )
        await self.app(scope, receive, send)


class RateLimitMiddleware:
    def __init__(self, app, config=settings):
        self.app = app
        self.rules = {
            "upload": config.upload_rate_limit,
            "reads": config.read_rate_limit,
        }
        self.items = {name: parse(rule) for name, rule in self.rules.items()}
        self.strategy = Limiter(
            key_func=client_ip,
            storage_uri=config.redis_url,
            storage_options=queue.redis_options(),
            strategy="fixed-window",
        ).limiter

    def check(self, bucket, host):
        item = self.items[bucket]
        keys = (KEY_PREFIX, bucket, host)
        if self.strategy.hit(item, *keys):
            return None
        reset, _ = self.strategy.get_window_stats(item, *keys)
        delay = max(1, math.ceil(reset - time.time()))
        return JSONResponse(
            {
                "detail": "Too many requests. Please try again later.",
                "scope": bucket,
                "limit": self.rules[bucket],
                "retry_after": delay,
            },
            status_code=429,
            headers={"Retry-After": str(delay)},
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] == "POST" and scope["path"] == "/api/upload":
            bucket = "upload"
        elif scope["method"] == "GET" and READ_PATH.fullmatch(scope["path"]):
            bucket = "reads"
        else:
            return await self.app(scope, receive, send)

        try:
            rejection = await run_in_threadpool(
                self.check, bucket, client_ip(Request(scope))
            )
        except RedisError:
            if bucket == "upload":
                return await unavailable()(scope, receive, send)
            logger.warning("Redis unavailable, allowing read without quota")
            return await self.app(scope, receive, send)
        if rejection:
            return await rejection(scope, receive, send)

        await self.app(scope, receive, send)
