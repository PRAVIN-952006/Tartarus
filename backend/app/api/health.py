from datetime import UTC, datetime

from fastapi import APIRouter

from app.config import settings

router = APIRouter(tags=["Health"])


@router.get("/retention")
def retention_policy():
    """Tell the frontend how long uploads are kept."""
    return {"ttl_seconds": settings.submission_ttl_seconds}


@router.get("/health")
def health_check():
    return {
        "status": "ok",
        "version": settings.app_version,
        "time": datetime.now(UTC).isoformat(),
    }
