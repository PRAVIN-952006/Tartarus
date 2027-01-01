"""Tests for serving submission analyzer artifacts via /api/submissions/{id}/files/..."""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from app.analyzers.base import AnalyzerContext
from app.analyzers.bitplanes import BitPlanesAnalyzer
from app.api.deps import get_submission_repository, get_tool_result_repository
from app.api.submissions import _normalize_relative_artifact_path
from app.config import settings
from app.main import app
from app.models import Submission, ToolResult
from app.workers.analysis import process_submission


class FakeSubmissionRepository:
    def __init__(self, items: dict[str, Submission] | None = None):
        self.items = items or {}

    async def get(self, submission_id: str) -> Submission | None:
        return self.items.get(submission_id)

    async def set_status(self, submission_id: str, status: str) -> bool:
        sub = self.items.get(submission_id)
        if sub is None:
            return False
        sub.status = status
        return True

    async def claim_for_processing(self, submission_id: str, planned_analyzers: int) -> bool:
        sub = self.items.get(submission_id)
        if sub is None or sub.status != "queued":
            return False
        sub.status = "running"
        sub.planned_analyzers = planned_analyzers
        return True


class FakeToolResultRepository:
    def __init__(self, by_submission: dict[str, list[ToolResult]] | None = None):
        self.by_submission = by_submission or {}

    async def add(self, result: ToolResult) -> ToolResult:
        self.by_submission.setdefault(result.submission_id, []).append(result)
        return result

    async def upsert(self, result: ToolResult) -> ToolResult:
        bucket = self.by_submission.setdefault(result.submission_id, [])
        bucket[:] = [r for r in bucket if r.tool != result.tool]
        bucket.append(result)
        return result

    async def list_for_submission(self, submission_id: str) -> list[ToolResult]:
        return list(self.by_submission.get(submission_id, []))


def _make_submission(submission_id: str, *, status: str = "completed", expired: bool = False) -> Submission:
    now = datetime.now(UTC)
    created = now - timedelta(hours=2)
    expires = now - timedelta(minutes=5) if expired else now + timedelta(hours=2)
    return Submission(
        id=submission_id,
        sha256="a" * 64,
        filename="sample.png",
        mime="image/png",
        size=1024,
        status=status,
        created_at=created,
        expires_at=expires,
        planned_analyzers=1,
    )


@pytest.fixture
def artifact_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    results_root = tmp_path / "results"
    results_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "results_dir", str(results_root))

    # Generate real bit-plane analyzer outputs on a small RGBA image
    source_image = tmp_path / "input.png"
    img = Image.new("RGBA", (32, 24), (180, 90, 45, 255))
    img.putpixel((0, 0), (181, 91, 44, 254))
    img.save(source_image)

    sub_id = "sub-real-bp"
    sub_result_dir = results_root / sub_id
    sub_result_dir.mkdir(parents=True, exist_ok=True)

    analyzer = BitPlanesAnalyzer()
    ctx = AnalyzerContext(
        file_path=source_image,
        result_dir=sub_result_dir,
        mime="image/png",
        deep=False,
        password=None,
        submission_id=sub_id,
    )
    analyzer_result = analyzer.run(ctx)

    tool_result = ToolResult(
        submission_id=sub_id,
        tool="bitplanes",
        status="ok",
        summary=analyzer_result.summary,
        output={
            "analyzer_status": analyzer_result.status,
            "text": analyzer_result.output,
            "meta": analyzer_result.meta,
        },
        files=analyzer_result.files,
        duration_ms=42,
    )

    # Extra undeclared file on disk inside submission directory to test allowlisting
    (sub_result_dir / "secret.txt").write_text("do not expose", encoding="utf-8")

    expired_id = "sub-expired"
    submissions_repo = FakeSubmissionRepository(
        {
            sub_id: _make_submission(sub_id, status="completed"),
            expired_id: _make_submission(expired_id, status="expired", expired=True),
        }
    )
    tools_repo = FakeToolResultRepository({sub_id: [tool_result], expired_id: [tool_result]})

    app.dependency_overrides[get_submission_repository] = lambda: submissions_repo
    app.dependency_overrides[get_tool_result_repository] = lambda: tools_repo
    try:
        yield TestClient(app), sub_id, expired_id, sub_result_dir, submissions_repo
    finally:
        app.dependency_overrides.clear()


def test_serves_real_bitplane_and_remap_artifacts(artifact_client):
    client, sub_id, _, _, _ = artifact_client

    res = client.get(f"/api/submissions/{sub_id}/files/bitplanes/r_bit_0.png")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"
    assert res.content.startswith(b"\x89PNG\r\n\x1a\n")

    remap_res = client.get(f"/api/submissions/{sub_id}/files/bitplanes/remap_0.png")
    assert remap_res.status_code == 200
    assert remap_res.headers["content-type"] == "image/png"
    assert remap_res.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_rejects_unknown_and_expired_submissions(artifact_client):
    client, _, expired_id, _, _ = artifact_client

    missing = client.get("/api/submissions/does-not-exist/files/bitplanes/r_bit_0.png")
    assert missing.status_code == 404

    expired = client.get(f"/api/submissions/{expired_id}/files/bitplanes/r_bit_0.png")
    assert expired.status_code == 410


@pytest.mark.parametrize(
    "bad_path",
    [
        "bitplanes/../../secret.txt",
        "../secret.txt",
        "..",
        ".",
        "/etc/passwd",
        "bitplanes\\r_bit_0.png",
        "bitplanes/r_bit_0.png\x00.txt",
        "",
        "   ",
    ],
)
def test_path_validator_rejects_traversal_and_invalid_paths(bad_path: str):
    with pytest.raises(HTTPException) as exc_info:
        _normalize_relative_artifact_path(bad_path)
    assert exc_info.value.status_code == 400


def test_path_validator_accepts_clean_relative_path():
    assert _normalize_relative_artifact_path("bitplanes/r_bit_0.png") == "bitplanes/r_bit_0.png"


def test_rejects_path_traversal_and_undeclared_files(artifact_client):
    client, sub_id, _, sub_result_dir, _ = artifact_client

    encoded_traversal = client.get(
        f"/api/submissions/{sub_id}/files/bitplanes/%2e%2e/%2e%2e/secret.txt"
    )
    assert encoded_traversal.status_code == 400

    backslash = client.get(f"/api/submissions/{sub_id}/files/bitplanes%5Cr_bit_0.png")
    assert backslash.status_code == 400

    undeclared = client.get(f"/api/submissions/{sub_id}/files/secret.txt")
    assert undeclared.status_code == 404

    # Declared artifact deleted from disk returns 404
    (sub_result_dir / "bitplanes" / "a_bit_0.png").unlink()
    missing_on_disk = client.get(f"/api/submissions/{sub_id}/files/bitplanes/a_bit_0.png")
    assert missing_on_disk.status_code == 404


def test_artifact_response_disallows_stale_cache_after_expiry(artifact_client):
    client, sub_id, _, _, submissions_repo = artifact_client
    url = f"/api/submissions/{sub_id}/files/bitplanes/r_bit_0.png"

    res = client.get(url)
    assert res.status_code == 200
    cache_control = res.headers.get("cache-control", "").lower()
    assert "no-cache" in cache_control
    assert "must-revalidate" in cache_control
    assert "max-age=300" not in cache_control

    etag = res.headers.get("etag")
    headers = {"If-None-Match": etag} if etag else {}
    if etag:
        revalidated = client.get(url, headers=headers)
        assert revalidated.status_code in {200, 304}

    # Expire the exact same submission and verify conditional revalidation returns 410
    submission = submissions_repo.items[sub_id]
    submission.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    expired = client.get(url, headers=headers)
    assert expired.status_code == 410


def _assert_secret_absent_from_values(value, secret: str) -> None:
    if isinstance(value, str):
        assert secret not in value, f"Secret {secret!r} leaked in {value!r}"
    elif isinstance(value, list):
        for item in value:
            _assert_secret_absent_from_values(item, secret)
    elif isinstance(value, dict):
        for v in value.values():
            _assert_secret_absent_from_values(v, secret)


@pytest.mark.parametrize(
    "secret",
    [
        "bitplanes",
        "bit",
        "0",
        "png",
        "views",
        "full",
        "preview",
        "i",
        "e",
        "bitplanes/r_bit_0",
        "bitplanes/previews",
    ],
)
def test_password_redaction_keeps_meta_views_consistent_with_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str
):
    upload_dir = tmp_path / "uploads"
    results_root = tmp_path / "results"
    upload_dir.mkdir()
    results_root.mkdir()

    sha = "b" * 64
    img_path = upload_dir / f"{sha}.bin"
    # 4097x16 exceeds PREVIEW_DIMENSION_THRESHOLD so BitPlanesAnalyzer generates
    # distinct full-resolution (4097x16) and downscaled preview PNGs.
    Image.new("RGBA", (4097, 16), (171, 205, 239, 255)).save(img_path, format="PNG")

    sub_id = f"sub-redacted-{secret.replace('/', '_')}"
    now = datetime.now(UTC)
    submission = Submission(
        id=sub_id,
        filename="sample.png",
        mime="image/png",
        size=img_path.stat().st_size,
        sha256=sha,
        encrypted_password="encrypted-placeholder",
        status="queued",
        planned_analyzers=1,
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )

    submissions_repo = FakeSubmissionRepository({sub_id: submission})
    tools_repo = FakeToolResultRepository({})

    def _in_process_runner(analyzer, ctx, timeout):
        res = analyzer.run(ctx)
        return {
            "status": res.status,
            "summary": res.summary,
            "output": res.output,
            "files": list(res.files),
            "meta": dict(res.meta),
        }

    asyncio.run(
        process_submission(
            sub_id,
            submissions_repo,
            tools_repo,
            context_factory=AnalyzerContext,
            analyzers=[BitPlanesAnalyzer()],
            upload_dir=upload_dir,
            results_root=results_root,
            runner=_in_process_runner,
            password_decryptor=lambda _: secret,
        )
    )

    saved_list = tools_repo.by_submission[sub_id]
    assert len(saved_list) == 1
    saved = saved_list[0]

    # Password redaction must not be weakened in text, artifact paths, or meta values
    assert secret not in saved.summary
    assert secret not in saved.output["text"]
    _assert_secret_absent_from_values(saved.output["meta"], secret)
    assert all(secret not in rel_path for rel_path in saved.files)

    meta = saved.output["meta"]
    assert meta["previews_downscaled"] is True
    views = meta["views"]
    assert len(views) == 37
    assert "r_bit_0" in views and "remap_0" in views
    files_set = set(saved.files)

    monkeypatch.setattr(settings, "upload_dir", str(upload_dir))
    monkeypatch.setattr(settings, "results_dir", str(results_root))
    app.dependency_overrides[get_submission_repository] = lambda: submissions_repo
    app.dependency_overrides[get_tool_result_repository] = lambda: tools_repo

    try:
        client = TestClient(app)
        for entry in views.values():
            full_rel = entry["full"]
            prev_rel = entry["preview"]
            assert full_rel != prev_rel
            assert full_rel in files_set
            assert prev_rel in files_set
            assert (results_root / sub_id / full_rel).is_file()
            assert (results_root / sub_id / prev_rel).is_file()

        # Verify actual full-res (4097x16) and downscaled preview dimensions through endpoint
        for key in ("r_bit_0", "remap_0"):
            full_res = client.get(f"/api/submissions/{sub_id}/files/{views[key]['full']}")
            assert full_res.status_code == 200
            assert full_res.headers["content-type"] == "image/png"
            with Image.open(io.BytesIO(full_res.content)) as full_im:
                assert full_im.size == (4097, 16)

            prev_res = client.get(f"/api/submissions/{sub_id}/files/{views[key]['preview']}")
            assert prev_res.status_code == 200
            assert prev_res.headers["content-type"] == "image/png"
            with Image.open(io.BytesIO(prev_res.content)) as prev_im:
                assert prev_im.size[0] < 4097
                assert prev_im.size[1] >= 1
    finally:
        app.dependency_overrides.clear()


def test_cross_segment_passphrase_redacts_dir_and_name_in_files_and_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Passphrase containing '/' (e.g. 'dir/name') must redact 'dir/name.png' on disk and in meta."""
    upload_dir = tmp_path / "uploads"
    results_root = tmp_path / "results"
    upload_dir.mkdir()
    results_root.mkdir()

    sha = "c" * 64
    img_path = upload_dir / f"{sha}.bin"
    Image.new("RGBA", (16, 16), (10, 20, 30, 255)).save(img_path, format="PNG")

    sub_id = "sub-cross-segment"
    now = datetime.now(UTC)
    submission = Submission(
        id=sub_id,
        filename="sample.png",
        mime="image/png",
        size=img_path.stat().st_size,
        sha256=sha,
        encrypted_password="encrypted-placeholder",
        status="queued",
        planned_analyzers=1,
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )

    submissions_repo = FakeSubmissionRepository({sub_id: submission})
    tools_repo = FakeToolResultRepository({})

    class _DirNameAnalyzer:
        name = "custom_dir_name"
        label = "Custom Dir Name"
        supported_mimes = frozenset({"image/*"})
        deep_only = False
        needs_password = False
        timeout = 5.0

    def _runner(analyzer, ctx, timeout):
        target = ctx.result_dir / "dir" / "name.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", (16, 16), (255, 0, 0, 255)).save(target, format="PNG")
        return {
            "status": "found",
            "summary": "Generated dir/name.png",
            "output": "Artifact at dir/name.png",
            "files": ["dir/name.png"],
            "meta": {"views": {"r_bit_0": {"full": "dir/name.png", "preview": "dir/name.png"}}},
        }

    asyncio.run(
        process_submission(
            sub_id,
            submissions_repo,
            tools_repo,
            context_factory=AnalyzerContext,
            analyzers=[_DirNameAnalyzer()],
            upload_dir=upload_dir,
            results_root=results_root,
            runner=_runner,
            password_decryptor=lambda _: "dir/name",
        )
    )

    saved = tools_repo.by_submission[sub_id][0]
    assert saved.status == "ok"
    assert len(saved.files) == 1
    redacted_rel = saved.files[0]
    assert "dir/name" not in redacted_rel
    assert saved.output["meta"]["views"]["r_bit_0"]["full"] == redacted_rel
    assert saved.output["meta"]["views"]["r_bit_0"]["preview"] == redacted_rel
    assert not (results_root / sub_id / "dir" / "name.png").exists()
    assert (results_root / sub_id / redacted_rel).is_file()

    monkeypatch.setattr(settings, "upload_dir", str(upload_dir))
    monkeypatch.setattr(settings, "results_dir", str(results_root))
    app.dependency_overrides[get_submission_repository] = lambda: submissions_repo
    app.dependency_overrides[get_tool_result_repository] = lambda: tools_repo
    try:
        client = TestClient(app)
        res = client.get(f"/api/submissions/{sub_id}/files/{redacted_rel}")
        assert res.status_code == 200
        assert res.headers["content-type"] == "image/png"
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def isolate_http_tests(monkeypatch):
    monkeypatch.setattr("app.middleware.ratelimit.RateLimitMiddleware.check", lambda *_: None)
