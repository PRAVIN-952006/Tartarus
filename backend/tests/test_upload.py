import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.api.deps import (
    get_job_enqueuer,
    get_submission_repository,
    get_tool_result_repository,
)
from app.config import settings
from app.db.repository import SUBMISSIONS, SubmissionRepository
from app.main import app
from app.services.passwords import decrypt_password
from app.services.storage import safe_filename
from app.services.upload_cleanup import reconcile_orphaned_uploads


class FakeRepository:
    def __init__(self):
        self.submissions = {}

    async def find_by_fingerprint(self, sha256, options_hash):
        return self.submissions.get((sha256, options_hash))

    async def get(self, submission_id):
        for item in self.submissions.values():
            if item.id == submission_id:
                return item
        return None

    async def has_image_reference(self, sha256):
        return any(
            item.sha256 == sha256
            for item in self.submissions.values()
        )

    async def add(self, submission):
        key = (submission.sha256, submission.options_hash)
        return self.submissions.setdefault(key, submission)

    async def set_status(self, submission_id, status):
        item = await self.get(submission_id)
        if item is None:
            return False
        item.status = status
        return True

    async def requeue_failed(self, submission_id):
        item = await self.get(submission_id)
        if item is None or item.status != "failed":
            return False
        item.status = "queued"
        return True


@pytest.fixture
def upload_client(tmp_path, monkeypatch):
    repository = FakeRepository()

    monkeypatch.setattr(
        settings, "upload_password_key",
        SecretStr(Fernet.generate_key().decode())
    )
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    monkeypatch.setattr(settings, "max_upload_size", 1024 * 1024)

    app.dependency_overrides[get_submission_repository] = lambda: repository
    app.dependency_overrides[get_job_enqueuer] = lambda: (
        lambda submission_id: None
    )

    try:
        yield TestClient(app), repository, tmp_path
    finally:
        app.dependency_overrides.pop(get_submission_repository, None)
        app.dependency_overrides.pop(get_job_enqueuer, None)


def image_bytes(image_format="PNG"):
    buffer = BytesIO()
    Image.new("RGB", (10, 10), "red").save(
        buffer, format=image_format
    )
    return buffer.getvalue()


def send_image(client, content, filename="test.png", data=None):
    return client.post(
        "/api/upload",
        files={"file": (filename, content, "image/png")},
        data=data or {},
    )


@pytest.mark.parametrize(
    ("image_format", "mime"),
    [
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("BMP", "image/bmp"),
        ("GIF", "image/gif"),
        ("WEBP", "image/webp"),
        ("TIFF", "image/tiff"),
    ],
)
def test_supported_images(upload_client, image_format, mime):
    client, repository, directory = upload_client
    content = image_bytes(image_format)

    response = send_image(client, content)
    assert response.status_code == 200

    result = response.json()
    sha256 = hashlib.sha256(content).hexdigest()

    assert result["sha256"] == sha256
    assert result["status"] == "queued"
    assert result["submission_id"]
    assert (directory / f"{sha256}.bin").read_bytes() == content

    submission = next(iter(repository.submissions.values()))
    assert submission.mime == mime
    assert submission.size == len(content)


def test_disguised_executable_rejected(upload_client):
    client, repository, directory = upload_client

    response = send_image(client, b"MZ" + b"\x00" * 100)

    assert response.status_code == 415
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_empty_file_rejected(upload_client):
    client, repository, directory = upload_client

    response = send_image(client, b"")

    assert response.status_code == 415
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_oversized_file_rejected(upload_client, monkeypatch):
    client, repository, directory = upload_client
    monkeypatch.setattr(settings, "max_upload_size", 64)

    response = send_image(client, image_bytes())

    assert response.status_code == 413
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_oversized_request_rejected(upload_client, monkeypatch):
    client, repository, directory = upload_client
    monkeypatch.setattr(settings, "max_upload_size", 64)

    response = send_image(client, b"x" * (2 * 1024 * 1024))

    assert response.status_code == 413
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_path_traversal_is_harmless(upload_client):
    client, repository, directory = upload_client
    content = image_bytes()

    response = send_image(client, content, "../../x.png")

    assert response.status_code == 200

    sha256 = hashlib.sha256(content).hexdigest()
    assert [p for p in directory.iterdir() if p.name != ".locks"] == [
        directory / f"{sha256}.bin"
    ]

    submission = next(iter(repository.submissions.values()))
    assert submission.filename == "x.png"


def test_identical_upload_is_deduplicated(upload_client, monkeypatch):
    client, repository, directory = upload_client
    content = image_bytes()
    queued = []
    tools = SimpleNamespace(list_for_submission=AsyncMock(return_value=[]))
    app.dependency_overrides[get_job_enqueuer] = lambda: queued.append
    monkeypatch.setitem(app.dependency_overrides, get_tool_result_repository, lambda: tools)

    first = send_image(client, content, "alice-private.png")
    second = send_image(client, content, "bob-private.png")

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(repository.submissions) == 1
    assert len([p for p in directory.iterdir() if p.name != ".locks"]) == 1
    submission_id = second.json()["submission_id"]
    assert queued == [submission_id]

    # Both uploaders and anyone opening the shared link download this same report.
    report = client.get(f"/api/submissions/{submission_id}")
    assert report.status_code == 200
    assert report.json()["sha256"] == second.json()["sha256"]
    for response in (first, second, report):
        assert "alice-private.png" not in response.text
        assert "bob-private.png" not in response.text
        assert "filename" not in response.json()


def test_different_options_create_new_submission(upload_client):
    client, repository, directory = upload_client
    content = image_bytes()

    first = send_image(client, content)
    second = send_image(client, content, data={"deep": "true"})

    assert first.status_code == second.status_code == 200
    assert first.json()["sha256"] == second.json()["sha256"]
    assert first.json()["submission_id"] != second.json()["submission_id"]
    assert len(repository.submissions) == 2
    assert len([p for p in directory.iterdir() if p.name != ".locks"]) == 1


def test_password_not_logged_or_returned(upload_client, caplog):
    client, repository, _ = upload_client
    password = "test-secret-password-123"

    response = send_image(
        client,
        image_bytes(),
        data={"password": password},
    )

    assert response.status_code == 200
    assert password not in response.text
    assert password not in caplog.text
    assert len(repository.submissions) == 1


def test_different_passwords_create_new_submission(upload_client):
    client, repository, _ = upload_client
    content = image_bytes()

    first = send_image(client, content, data={"password": "first"})
    second = send_image(client, content, data={"password": "second"})

    assert first.status_code == second.status_code == 200
    assert first.json()["submission_id"] != second.json()["submission_id"]
    assert len(repository.submissions) == 2


def test_chunked_request_limit(upload_client, monkeypatch):
    client, repository, directory = upload_client
    monkeypatch.setattr(settings, "max_upload_size", 64)

    def chunks():
        yield (
            b"--boundary\r\n"
            b'Content-Disposition: form-data; name="file"; '
            b'filename="test.png"\r\n'
            b"Content-Type: image/png\r\n\r\n"
        )
        for _ in range(32):
            yield b"x" * 65536
        yield b"\r\n--boundary--\r\n"

    response = client.post(
        "/api/upload",
        content=chunks(),
        headers={
            "Content-Type": "multipart/form-data; boundary=boundary"
        },
    )

    assert response.status_code == 413
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_same_password_deduplicates(upload_client):
    client, repository, _ = upload_client
    content = image_bytes()
    options = {"password": "sample-password", "deep": "true"}

    first = send_image(client, content, data=options)
    second = send_image(client, content, data=options)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(repository.submissions) == 1


def test_invalid_deep_option(upload_client):
    client, repository, directory = upload_client

    response = send_image(
        client,
        image_bytes(),
        data={"deep": "invalid"},
    )

    assert response.status_code == 422
    assert not repository.submissions
    assert not [p for p in directory.iterdir() if p.name != ".locks"]


def test_password_encrypted_at_rest(upload_client):
    client, repository, _ = upload_client
    password = "private-password-123"

    response = send_image(
        client, image_bytes(), data={"password": password}
    )

    assert response.status_code == 200
    submission = next(iter(repository.submissions.values()))
    document = submission.to_document()

    assert password not in repr(document)
    assert "password" not in document["options"]
    assert document["encrypted_password"] != password
    assert decrypt_password(document["encrypted_password"]) == password
    assert len(document["options"]["password_fingerprint"]) == 64


def test_password_requires_encryption_key(upload_client, monkeypatch):
    client, repository, directory = upload_client
    monkeypatch.setattr(settings, "upload_password_key", None)

    response = send_image(
        client, image_bytes(), data={"password": "secret"}
    )

    assert response.status_code == 503
    assert not repository.submissions
    assert not list(directory.glob("*.bin"))


def test_duplicate_preserves_existing_file(upload_client):
    client, _, directory = upload_client
    content = image_bytes()

    first = send_image(client, content)
    assert first.status_code == 200

    path = directory / f"{first.json()['sha256']}.bin"
    os.utime(path, (1000000000, 1000000000))
    original_mtime = path.stat().st_mtime_ns

    second = send_image(client, content)

    assert second.status_code == 200
    assert first.json() == second.json()
    assert path.stat().st_mtime_ns == original_mtime
    assert path.read_bytes() == content


def test_database_failure_removes_new_file(upload_client, monkeypatch):
    client, repository, directory = upload_client

    async def fail(submission):
        raise PyMongoError("Database write failed")

    monkeypatch.setattr(repository, "add", fail)

    response = send_image(client, image_bytes())

    assert response.status_code == 503
    assert not repository.submissions
    assert not list(directory.glob("*.bin"))
    assert not list(directory.glob(".upload-*.tmp"))


def test_database_failure_preserves_shared_file(upload_client, monkeypatch):
    client, repository, directory = upload_client
    content = image_bytes()

    first = send_image(client, content)
    assert first.status_code == 200

    async def fail(submission):
        raise PyMongoError("Database write failed")

    monkeypatch.setattr(repository, "add", fail)

    response = send_image(client, content, data={"deep": "true"})

    assert response.status_code == 503
    path = directory / f"{first.json()['sha256']}.bin"
    assert path.read_bytes() == content
    assert len(repository.submissions) == 1


def test_uncertain_database_failure_preserves_file(
    upload_client, monkeypatch
):
    client, repository, directory = upload_client

    async def fail(*args):
        raise PyMongoError("Database unavailable")

    monkeypatch.setattr(repository, "add", fail)
    monkeypatch.setattr(repository, "has_image_reference", fail)

    response = send_image(client, image_bytes())

    assert response.status_code == 503
    assert len(list(directory.glob("*.bin"))) == 1


def test_no_redundant_fingerprint_lookup(upload_client, monkeypatch):
    client, repository, _ = upload_client

    async def unexpected_lookup(*args):
        pytest.fail("Endpoint should delegate deduplication to repository.add")

    monkeypatch.setattr(
        repository, "find_by_fingerprint", unexpected_lookup
    )

    content = image_bytes()
    first = send_image(client, content)
    second = send_image(client, content)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()



def test_long_filename_truncation_falls_back(upload_client):
    client, repository, directory = upload_client
    # The first 255 characters become '.' followed by spaces.
    strange_name = "." + " " * 254 + "valid.png"
    assert safe_filename(strange_name) == "upload.bin"

    response = send_image(client, image_bytes(), filename=strange_name)

    assert response.status_code == 200
    submission = next(iter(repository.submissions.values()))
    assert submission.filename == "upload.bin"
    assert len(list(directory.glob("*.bin"))) == 1


def test_concurrent_different_images_not_serialized(upload_client, monkeypatch):
    _, repository, directory = upload_client
    original_add = repository.add
    both_in_add = asyncio.Event()
    active = 0

    async def synchronized_add(submission):
        nonlocal active
        active += 1
        if active == 2:
            both_in_add.set()
        await asyncio.wait_for(both_in_add.wait(), timeout=5)
        return await original_add(submission)

    monkeypatch.setattr(repository, "add", synchronized_add)

    async def upload_both():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await asyncio.gather(
                client.post(
                    "/api/upload",
                    files={"file": ("one.png", image_bytes("PNG"), "image/png")},
                ),
                client.post(
                    "/api/upload",
                    files={"file": ("two.jpg", image_bytes("JPEG"), "image/jpeg")},
                ),
            )

    first, second = asyncio.run(upload_both())
    assert first.status_code == second.status_code == 200
    assert first.json()["sha256"] != second.json()["sha256"]
    assert len(repository.submissions) == 2
    assert len(list(directory.glob("*.bin"))) == 2


def test_concurrent_same_image_is_serialized(upload_client, monkeypatch):
    _, repository, directory = upload_client
    original_add = repository.add
    active = 0
    maximum_active = 0

    async def slow_add(submission):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        try:
            await asyncio.sleep(0.05)
            return await original_add(submission)
        finally:
            active -= 1

    monkeypatch.setattr(repository, "add", slow_add)
    content = image_bytes()

    async def upload_both():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await asyncio.gather(
                client.post(
                    "/api/upload",
                    files={"file": ("one.png", content, "image/png")},
                ),
                client.post(
                    "/api/upload",
                    files={"file": ("two.png", content, "image/png")},
                ),
            )

    first, second = asyncio.run(upload_both())
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert maximum_active == 1
    assert len(repository.submissions) == 1
    assert len(list(directory.glob("*.bin"))) == 1


def test_reconciliation_retries_after_database_recovery(upload_client, monkeypatch):
    client, repository, directory = upload_client
    real_add = repository.add
    real_check = repository.has_image_reference

    async def fail(*args):
        raise PyMongoError("DB unavailable")

    monkeypatch.setattr(repository, "add", fail)
    monkeypatch.setattr(repository, "has_image_reference", fail)

    response = send_image(client, image_bytes())
    assert response.status_code == 503
    assert len(list(directory.glob("*.bin"))) == 1

    # DB is back: the reconciler checks references before deleting.
    monkeypatch.setattr(repository, "add", real_add)
    monkeypatch.setattr(repository, "has_image_reference", real_check)
    assert asyncio.run(reconcile_orphaned_uploads(directory, repository)) == 1
    assert not list(directory.glob("*.bin"))


def test_reconciliation_preserves_referenced_file(upload_client):
    client, repository, directory = upload_client
    response = send_image(client, image_bytes())
    assert response.status_code == 200
    assert asyncio.run(reconcile_orphaned_uploads(directory, repository)) == 0
    assert len(list(directory.glob("*.bin"))) == 1


def test_reconciliation_retains_on_database_error(upload_client, monkeypatch):
    client, repository, directory = upload_client
    response = send_image(client, image_bytes())
    assert response.status_code == 200

    async def fail(*args):
        raise PyMongoError("DB unavailable")

    monkeypatch.setattr(repository, "has_image_reference", fail)
    assert asyncio.run(reconcile_orphaned_uploads(directory, repository)) == 0
    assert len(list(directory.glob("*.bin"))) == 1



def test_lock_directory_failure_removes_staged_file(
    upload_client, monkeypatch
):
    from pathlib import Path

    client, repository, directory = upload_client
    original_mkdir = Path.mkdir

    def failing_mkdir(path, *args, **kwargs):
        if path.name == ".locks":
            raise OSError("Permission denied")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", failing_mkdir)

    with pytest.raises(OSError, match="Permission denied"):
        send_image(client, image_bytes())

    assert not list(directory.glob(".upload-*.tmp"))
    assert not list(directory.glob("*.bin"))
    assert not repository.submissions


def test_capacity_lost_after_staging(upload_client):
    from app.workers.queue import QueueFullError

    client, repository, _ = upload_client

    def full(submission_id):
        raise QueueFullError

    app.dependency_overrides[get_job_enqueuer] = lambda: full
    response = send_image(client, image_bytes())
    assert response.status_code == 503
    assert "queue is full" in response.json()["detail"]
    assert next(iter(repository.submissions.values())).status == "failed"


def test_failed_enqueue_recovers_on_identical_reupload(upload_client):
    client, repository, _ = upload_client
    enqueued_ids = []
    should_fail = {"value": True}

    def flaky_enqueuer(submission_id):
        if should_fail["value"]:
            raise RuntimeError("redis temporarily down")
        enqueued_ids.append(submission_id)

    app.dependency_overrides[get_job_enqueuer] = lambda: flaky_enqueuer
    content = image_bytes()

    first = send_image(client, content)
    assert first.status_code == 503
    stored = next(iter(repository.submissions.values()))
    assert stored.status == "failed"
    assert enqueued_ids == []

    should_fail["value"] = False
    second = send_image(client, content)
    assert second.status_code == 200
    assert second.json()["submission_id"] == stored.id
    assert second.json()["status"] == "queued"
    assert stored.status == "queued"
    assert enqueued_ids == [stored.id]


@pytest.fixture(autouse=True)
def isolate_http_tests(monkeypatch):
    monkeypatch.setattr("app.middleware.ratelimit.RateLimitMiddleware.check", lambda *_: None)
    monkeypatch.setattr("app.workers.queue.check_capacity", lambda: None)


class UniqueCollection:
    """Just enough of a MongoDB collection to enforce the unique fingerprint."""

    def __init__(self):
        self.documents = []

    def _find(self, query):
        for document in self.documents:
            if all(
                document[key] <= value["$lte"]
                if isinstance(value, dict)
                else document[key] == value
                for key, value in query.items()
            ):
                return document
        return None

    async def insert_one(self, document):
        fingerprint = {key: document[key] for key in ("sha256", "options_hash")}
        if self._find(fingerprint):
            raise DuplicateKeyError("duplicate fingerprint")
        self.documents.append(dict(document))

    async def find_one(self, query, projection=None):
        return self._find(query)

    async def delete_one(self, query):
        document = self._find(query)
        if document:
            self.documents.remove(document)
        return SimpleNamespace(deleted_count=1 if document else 0)


def test_reupload_after_expiry_creates_a_fresh_submission(upload_client, monkeypatch):
    client, _, _ = upload_client
    collection = UniqueCollection()
    repository = SubmissionRepository({SUBMISSIONS: collection})
    queued = []
    app.dependency_overrides[get_submission_repository] = lambda: repository
    app.dependency_overrides[get_job_enqueuer] = lambda: queued.append
    monkeypatch.setattr(settings, "submission_ttl_seconds", 60)

    first = send_image(client, image_bytes()).json()["submission_id"]
    collection.documents[0].update(
        status="completed", expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    queued.clear()

    response = send_image(client, image_bytes()).json()

    assert response["submission_id"] != first
    assert response["status"] == "queued"
    assert queued == [response["submission_id"]]
    (record,) = collection.documents
    assert record["expires_at"] - record["created_at"] == timedelta(seconds=60)
