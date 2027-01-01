import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError, RedisError
from rq import Queue
from starlette.middleware.cors import CORSMiddleware

from app.config import Settings, settings
from app.middleware import ratelimit
from app.middleware.ratelimit import QueueCapacityMiddleware, RateLimitMiddleware
from app.workers import queue


@pytest.fixture
def config(monkeypatch):
    try:
        queue.connection.ping()
    except RedisError:
        if os.getenv("TARTARUS_REQUIRE_REDIS_TESTS") == "1":
            raise
        pytest.skip("Redis unavailable")
    prefix = uuid4().hex
    monkeypatch.setattr(ratelimit, "KEY_PREFIX", prefix)
    yield Settings(
        upload_rate_limit="2/minute",
        read_rate_limit="2/minute",
    )
    for key in queue.connection.scan_iter(match=f"*{prefix}*"):
        queue.connection.delete(key)


def client(config, host="192.0.2.1"):
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, config=config)
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"], expose_headers=["Retry-After"]
    )

    @app.post("/api/upload")
    @app.get("/api/{path:path}")
    def ok():
        return {"ok": True}

    return TestClient(app, client=(host, 1234))


def test_shared_quota_and_independent_buckets(config):
    a, b = client(config), client(config, "::ffff:192.0.2.1")
    upload = "/api/upload"
    read = "/api/submissions/example"
    assert a.post(upload).status_code == 200
    assert b.post(upload).status_code == 200
    response = a.post(
        upload, headers={"Origin": "http://localhost", "X-Forwarded-For": "192.0.2.3"}
    )
    assert response.status_code == 429
    assert response.json()["scope"] == "upload"
    assert response.json()["retry_after"] == int(response.headers["Retry-After"]) > 0
    assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]
    assert b.get(read).status_code == 200
    assert a.get(read + "/files/a.png").status_code == 200
    assert b.get(read).status_code == 429
    assert a.get("/api/health").status_code == 200
    other = client(config, "192.0.2.2")
    for _ in range(3):
        other.get(read)
    assert other.post(upload).status_code == 200


def test_expiry(config):
    config.upload_rate_limit = "1/second"
    api = client(config)
    assert api.post("/api/upload").status_code == 200
    blocked = api.post("/api/upload")
    assert blocked.status_code == 429
    time.sleep(int(blocked.headers["Retry-After"]) + 0.05)
    assert api.post("/api/upload").status_code == 200


def test_invalid_config():
    with pytest.raises(ValidationError):
        Settings(upload_rate_limit="bad")


def test_outage(monkeypatch):
    def fail(*args):
        raise ConnectionError()

    monkeypatch.setattr(RateLimitMiddleware, "check", fail)
    api = client(Settings())
    assert api.post("/api/upload").status_code == 503
    assert api.get("/api/submissions/example").status_code == 200


@pytest.mark.parametrize("status", [429, 503])
def test_rejected_without_receive(status, monkeypatch, config):
    def full():
        raise queue.QueueFullError

    async def unexpected(*args):
        pytest.fail("Read body or entered endpoint")

    messages = []

    async def send(message):
        messages.append(message)

    config.upload_rate_limit = "1/minute"
    if status == 429:
        client(config).post("/api/upload")
    monkeypatch.setattr(queue, "check_capacity", full)
    app = RateLimitMiddleware(QueueCapacityMiddleware(unexpected), config)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/upload",
        "headers": [],
        "client": ("192.0.2.1", 1234),
    }
    asyncio.run(app(scope, unexpected, send))
    assert messages[0]["status"] == status
    if status == 429:
        assert int(dict(messages[0]["headers"])[b"retry-after"]) > 0


def test_concurrent_enqueue(config, monkeypatch):
    monkeypatch.setattr(settings, "max_queue_length", 1)
    pending = Queue(ratelimit.KEY_PREFIX, connection=queue.connection)

    def enqueue(i):
        try:
            return queue.enqueue_submission(f"{pending.name}-{i}", queue=pending)
        except queue.QueueFullError:
            return None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(enqueue, range(2)))
        assert sum(job is not None for job in jobs) == pending.count == 1
        assert pending.jobs[0].func_name == queue.JOB_ENTRY_POINT
    finally:
        pending.delete(delete_jobs=True)
