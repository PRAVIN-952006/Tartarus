"""Tests for serving submission analyzer artifacts via /api/submissions/{id}/files/..."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.analyzers.base import AnalyzerContext
from app.analyzers.bitplanes import BitPlanesAnalyzer
from app.api.deps import get_submission_repository, get_tool_result_repository
from app.config import settings
from app.main import app
from app.models import Submission, ToolResult


class FakeSubmissionRepository:
    def __init__(self, items: dict[str, Submission] | None = None):
        self.items = items or {}

    async def get(self, submission_id: str) -> Submission | None:
        return self.items.get(submission_id)


class FakeToolResultRepository:
    def __init__(self, by_submission: dict[str, list[ToolResult]] | None = None):
        self.by_submission = by_submission or {}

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


def test_rejects_path_traversal_and_undeclared_files(artifact_client):
    client, sub_id, _, sub_result_dir, _ = artifact_client

    traversal = client.get(f"/api/submissions/{sub_id}/files/bitplanes/../../secret.txt")
    assert traversal.status_code in {400, 404}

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
