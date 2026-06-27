"""Generic per-model endpoints — `/api/model/{model}/...` for trade
listings + signals. Distinct from per-model-specific routers because
these accept the model name as a URL parameter.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/model", tags=["model_generic"])


@router.get("/{model}/trades")
async def model_trades(model: str, limit: int = 50):
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    return db.get_trades(model, limit=limit)


@router.get("/{model}/trade/{trade_id}")
async def model_trade_detail(model: str, trade_id: str):
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    return db.get_trade(trade_id) or {"error": "not found"}


@router.get("/{model}/signals")
async def model_signals(model: str, limit: int = 100):
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    return db.get_signals(model, limit=limit)
