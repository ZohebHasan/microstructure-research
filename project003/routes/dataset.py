"""Dataset capture endpoints — flush + status for the in-memory
L2+stock minute capture buffer that model001 uses for retraining.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/dataset", tags=["dataset"])


@router.post("/flush")
async def dataset_flush():
    """Force-flush the in-memory minute-capture buffer to disk.
    Called by the daily upload cron before EC2 shutdown."""
    try:
        from project003.models.series_00.model001.dataset_capture import get_capture
        result = get_capture().flush_to_disk()
        return {"status": "ok", "flushed": result}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/status")
async def dataset_status():
    """Cumulative capture state."""
    try:
        from project003.models.series_00.model001.dataset_capture import get_capture
        return {"status": "ok", **get_capture().stats()}
    except Exception as e:
        return {"status": "error", "message": str(e)}
