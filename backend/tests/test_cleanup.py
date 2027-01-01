"""Tests for the retention cleanup job, using a 1-minute retention period."""

import asyncio
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.main import app
from app.workers.cleanup import CleanupReport, run_cleanup

TTL = 60
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
SHA_A = "a" * 64
SHA_B = "b" * 64


class FakeSubmissions:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, datetime]] = {}

    async def list_expired_ids(self, now: datetime) -> list[str]:
        return [key for key, (_, expires) in self.rows.items() if expires <= now]

    async def get(self, submission_id: str):
        return self.rows.get(submission_id)

    async def delete(self, submission_id: str) -> int:
        return 1 if self.rows.pop(submission_id, None) else 0

    async def has_image_reference(self, sha256: str) -> bool:
        return any(sha == sha256 for sha, _ in self.rows.values())


class FakeTools:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_for_submission(self, submission_id: str) -> None:
        self.deleted.append(submission_id)


def add(store: FakeSubmissions, root: Path, sha: str, created: datetime) -> str:
    submission_id = str(uuid4())
    store.rows[submission_id] = (sha, created + timedelta(seconds=TTL))
    (root / f"{sha}.bin").write_bytes(b"image")
    folder = root / "results" / submission_id
    folder.mkdir(parents=True)
    (folder / "extracted.txt").write_text("data")
    return submission_id


def clean(store: FakeSubmissions, tools: FakeTools, root: Path) -> CleanupReport:
    return asyncio.run(
        run_cleanup(
            store,
            tools,
            upload_dir=root,
            results_root=root / "results",
            ttl_seconds=TTL,
            now=NOW,
        )
    )


def test_removes_expired_and_keeps_unexpired(tmp_path: Path) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    old = add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))
    new = add(store, tmp_path, SHA_B, NOW - timedelta(seconds=30))

    report = clean(store, tools, tmp_path)

    assert report == CleanupReport(submissions=1, files=2)
    assert list(store.rows) == [new]
    assert tools.deleted == [old]
    assert not (tmp_path / "results" / old).exists()
    assert not (tmp_path / f"{SHA_A}.bin").exists()
    assert (tmp_path / "results" / new / "extracted.txt").exists()
    assert (tmp_path / f"{SHA_B}.bin").exists()


def test_keeps_an_image_another_submission_uses(tmp_path: Path) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))
    add(store, tmp_path, SHA_A, NOW)

    clean(store, tools, tmp_path)

    assert (tmp_path / f"{SHA_A}.bin").exists()


def test_sweeps_folders_without_a_record(tmp_path: Path) -> None:
    orphan = tmp_path / "results" / str(uuid4())
    other = tmp_path / "results" / "not-a-submission"
    for folder in (orphan, other):
        folder.mkdir(parents=True)
        (folder / "file").write_text("data")

    report = clean(FakeSubmissions(), FakeTools(), tmp_path)

    assert report == CleanupReport(submissions=0, files=1, orphan_folders=1)
    assert not orphan.exists()
    assert other.exists()


def test_keeps_the_record_when_files_cannot_be_removed(tmp_path: Path, monkeypatch) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    old = add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))

    def fail(path: Path) -> None:
        raise PermissionError

    monkeypatch.setattr("app.workers.cleanup.shutil.rmtree", fail)

    assert clean(store, tools, tmp_path) == CleanupReport()
    assert old in store.rows
    assert (tmp_path / f"{SHA_A}.bin").exists()


def test_keeps_the_record_when_a_file_is_at_the_result_path(tmp_path: Path) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    submission_id = str(uuid4())
    store.rows[submission_id] = (SHA_A, NOW)
    entry = tmp_path / "results" / submission_id
    entry.parent.mkdir()
    entry.write_text("unexpected")

    assert clean(store, tools, tmp_path) == CleanupReport()
    assert submission_id in store.rows
    assert tools.deleted == []
    assert entry.exists()


@pytest.mark.parametrize("bad_id", ["..", "../outside", "not-a-uuid"])
def test_never_deletes_paths_built_from_an_invalid_id(tmp_path: Path, bad_id: str) -> None:
    root = tmp_path / "uploads"
    for folder in (root / "results" / "not-a-uuid", root / "outside", tmp_path / "outside"):
        folder.mkdir(parents=True)
        (folder / "keep.txt").write_text("data")
    store = FakeSubmissions()
    store.rows[bad_id] = (SHA_A, NOW)

    assert clean(store, FakeTools(), root) == CleanupReport()
    assert bad_id in store.rows
    assert len(list(tmp_path.rglob("keep.txt"))) == 3


def test_does_not_follow_a_symlinked_result_folder(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("data")
    store = FakeSubmissions()
    submission_id = str(uuid4())
    store.rows[submission_id] = (SHA_A, NOW)
    (tmp_path / "results").mkdir()
    try:
        (tmp_path / "results" / submission_id).symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted on this system")

    assert clean(store, FakeTools(), tmp_path) == CleanupReport()
    assert submission_id in store.rows
    assert (target / "keep.txt").exists()


def test_removes_an_expired_record_that_has_no_result_folder(tmp_path: Path) -> None:
    store = FakeSubmissions()
    store.rows[str(uuid4())] = (SHA_A, NOW)

    assert clean(store, FakeTools(), tmp_path) == CleanupReport(submissions=1)
    assert store.rows == {}


def test_keeps_the_record_when_a_child_vanishes_mid_delete(tmp_path: Path, monkeypatch) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    old = add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))

    def fail(path: Path) -> None:
        raise FileNotFoundError("child disappeared")

    monkeypatch.setattr("app.workers.cleanup.shutil.rmtree", fail)

    assert clean(store, tools, tmp_path) == CleanupReport()
    assert old in store.rows
    assert tools.deleted == []
    assert (tmp_path / "results" / old / "extracted.txt").exists()


def test_succeeds_when_the_whole_folder_vanishes_mid_delete(tmp_path: Path, monkeypatch) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    old = add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))
    real_rmtree = shutil.rmtree

    def vanish(path: Path) -> None:
        real_rmtree(path)
        raise FileNotFoundError("already gone")

    monkeypatch.setattr("app.workers.cleanup.shutil.rmtree", vanish)

    assert clean(store, tools, tmp_path).submissions == 1
    assert old not in store.rows


def test_keeps_the_record_when_the_folder_cannot_be_inspected(
    tmp_path: Path, monkeypatch
) -> None:
    store, tools = FakeSubmissions(), FakeTools()
    old = add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))
    target = tmp_path / "results" / old
    real_lstat = Path.lstat

    def denied_lstat(path: Path):
        if path == target:
            raise PermissionError
        return real_lstat(path)

    def fail(path: Path) -> None:
        # Access is lost while deleting, so the recheck cannot see the folder.
        monkeypatch.setattr(Path, "lstat", denied_lstat)
        raise PermissionError

    monkeypatch.setattr("app.workers.cleanup.shutil.rmtree", fail)

    assert clean(store, tools, tmp_path) == CleanupReport()
    assert old in store.rows
    assert tools.deleted == []


def test_does_not_count_a_record_already_removed_by_mongodb(tmp_path: Path) -> None:
    store = FakeSubmissions()
    add(store, tmp_path, SHA_A, NOW - timedelta(seconds=61))

    async def already_gone(submission_id: str) -> int:
        store.rows.pop(submission_id)
        return 0

    store.delete = already_gone

    assert clean(store, FakeTools(), tmp_path) == CleanupReport(submissions=0, files=2)


def test_removes_only_old_partial_uploads(tmp_path: Path) -> None:
    stale = tmp_path / ".upload-stale.tmp"
    active = tmp_path / ".upload-active.tmp"
    for path, age in ((stale, 7200), (active, 10)):
        path.write_bytes(b"part")
        os.utime(path, (NOW.timestamp() - age,) * 2)

    assert clean(FakeSubmissions(), FakeTools(), tmp_path).files == 1
    assert not stale.exists()
    assert active.exists()


def test_ttl_defaults_to_24_hours_and_is_configurable(monkeypatch) -> None:
    monkeypatch.delenv("SUBMISSION_TTL_SECONDS", raising=False)
    assert Settings(_env_file=None).submission_ttl_seconds == 86400
    monkeypatch.setenv("SUBMISSION_TTL_SECONDS", "60")
    assert Settings(_env_file=None).submission_ttl_seconds == 60


def test_retention_endpoint_reports_the_setting(monkeypatch) -> None:
    monkeypatch.setattr(settings, "submission_ttl_seconds", 60)

    response = TestClient(app).get("/api/retention")

    assert response.json() == {"ttl_seconds": 60}


def test_counts_files_across_a_partial_failure_and_its_retry(
    tmp_path: Path, monkeypatch
) -> None:
    store = FakeSubmissions()
    old = str(uuid4())
    store.rows[old] = (SHA_A, NOW - timedelta(seconds=1))
    folder = tmp_path / "results" / old
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("a")
    (folder / "b.txt").write_text("b")

    def partial(path: Path) -> None:
        (path / "a.txt").unlink()
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr("app.workers.cleanup.shutil.rmtree", partial)
        first = clean(store, FakeTools(), tmp_path)
    second = clean(store, FakeTools(), tmp_path)

    assert first == CleanupReport(submissions=0, files=1)
    assert second == CleanupReport(submissions=1, files=1)
