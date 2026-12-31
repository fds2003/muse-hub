"""Health endpoints."""

from fastapi import APIRouter

from app.core.config import settings
from app.core import observability
from app.realtime.hub import manager
from app.schemas.common import Data, HealthOut

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health", response_model=Data[HealthOut])
def health() -> dict:
    """Report service liveness and contract version (no auth required)."""
    return {"data": {"status": "ok", "version": settings.app_version}}


@router.get("/health/ready")
def ready() -> dict:
    """Readiness probe: connection stats without message bodies or secrets."""
    return {
        "data": {
            "status": "ok",
            "version": settings.app_version,
            "connections": manager.connection_count,
            "resync_pending": manager.resync_pending_count,
            **manager.stats.snapshot(),
            "stages": observability.snapshot(),
        }
    }
