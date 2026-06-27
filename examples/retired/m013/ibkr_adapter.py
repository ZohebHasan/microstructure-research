"""IBKR-parity adapter for m013 — train/serve event shape.

This module is the **single source of truth** for what an m013 event looks
like. The constraint: any field used by the model must be reliably
reproducible from IBKR's `reqMktDepth` + `reqTickByTickData` streams.
Fields that exist in Databento but not in IBKR (e.g., per-level order
count, modify-vs-new distinction, cancel reason) are deliberately dropped
— they cannot be served live, so they cannot be trained on without
inducing train/serve skew.

## What IBKR delivers (verified by `tools/ibkr_orderflow_probe.py`)

- **L2 depth stream (`reqMktDepth`):** insert / update / delete operations
  on the order book. Per event: side, level (0-19), price, size. **No**
  order count, **no** modify-vs-new distinction, **no** fill flags.
- **Tick-by-tick trades (`reqTickByTickData`):** per-trade price, size,
  timestamp. Aggressor side **inferred** via quote rule.

## v2 normalized event schema (16 columns)

| Idx | Field                  | Type   | What                                                  |
|-----|------------------------|--------|--------------------------------------------------------|
| 0   | op_id                  | int8   | 0=insert, 1=update, 2=delete, 3=trade                  |
| 1   | side_id                | int8   | 0=ask, 1=bid, 2=n/a                                    |
| 2   | depth                  | int8   | 0..19 (or 20 = trade-sentinel)                         |
| 3   | aggressor_id           | int8   | 0=buy, 1=sell, 2=n/a                                   |
| 4   | price_rel_mid_z        | float32| (price - mid) / sigma_intraday                         |
| 5   | log_size_z             | float32| log1p(size) z-scored intraday                          |
| 6   | log_dt_ms_z            | float32| log1p(ms-since-prev) z-scored intraday                 |
| 7   | top5_bid_depth_z       | float32| sum(bid_sz_00..04) z-scored                            |
| 8   | top5_ask_depth_z       | float32| sum(ask_sz_00..04) z-scored                            |
| 9   | top10_bid_depth_z      | float32| sum(bid_sz_00..09) z-scored                            |
| 10  | top10_ask_depth_z      | float32| sum(ask_sz_00..09) z-scored                            |
| 11  | depth_imb_top5         | float32| (bid5 - ask5) / (bid5 + ask5)                          |
| 12  | depth_imb_top10        | float32| (bid10 - ask10) / (bid10 + ask10)                      |
| 13  | spread_bps_z           | float32| (ask - bid) / mid × 10000, z-scored                    |
| 14  | mid_velocity_z         | float32| (mid - mid_100events_ago) / mid, z-scored              |
| 15  | cum_signed_size_z      | float32| cumulative signed size (rolling 100), z-scored         |

All 16 derivable from IBKR's `reqMktDepth` book-snapshot + `reqTickByTickData`.

## Databento → m013 mapping

Action collapse (preserves IBKR-parity):
| Databento `action`  | m013 `op_id` |
|---------------------|--------------|
| 'A' (add)           | 0 (insert)   |
| 'M' (modify)        | 1 (update)   |
| 'C' (cancel)        | 2 (delete)   |
| 'T' (trade)         | 3 (trade)    |
| 'F' (fill)          | 3 (trade)    |
| 'R' (clear)         | 2 (delete)   |

Trades get aggressor via the quote rule from the row's bid_px_00 / ask_px_00 snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator

import numpy as np
import pandas as pd

# ── op / side / aggressor encodings ─────────────────────────────────────
OP_INSERT, OP_UPDATE, OP_DELETE, OP_TRADE = 0, 1, 2, 3
SIDE_ASK, SIDE_BID, SIDE_NA = 0, 1, 2
AGG_BUY, AGG_SELL, AGG_NA = 0, 1, 2

_ACTION_MAP = {
    'A': OP_INSERT, 'M': OP_UPDATE, 'C': OP_DELETE,
    'T': OP_TRADE, 'F': OP_TRADE, 'R': OP_DELETE,
}
_SIDE_MAP = {'B': SIDE_BID, 'A': SIDE_ASK, 'N': SIDE_NA}

# IBKR trades have no level — use 20 (top of DEPTH_VOCAB embedding range)
TRADE_DEPTH_SENTINEL = 20

# v2 has 16 feature columns
NUM_FEATURES = 16

# rolling window for derived features
MID_VELOCITY_LAG = 100
CUM_SIGNED_LAG = 100


@dataclass
class M013Event:
    """A single normalized m013 event (legacy 9-col view; still used for
    streaming inference where we don't have the full intraday context)."""
    op_id: int
    side_id: int
    depth: int
    aggressor_id: int
    price: float
    size: float
    ts_ns: int
    bid_px_00: float
    ask_px_00: float
    top5_bid_depth: float
    top5_ask_depth: float


def classify_aggressor(price: float, bid: float, ask: float) -> int:
    """Quote-rule classification. Mirrors `ibkr_orderflow_probe.classify_aggressor`."""
    if bid > 0 and ask > 0:
        if price >= ask:
            return AGG_BUY
        if price <= bid:
            return AGG_SELL
        mid = (bid + ask) / 2.0
        if price > mid:
            return AGG_BUY
        if price < mid:
            return AGG_SELL
    return AGG_NA


def from_databento_row(row: pd.Series | dict) -> M013Event | None:
    """Legacy row-by-row conversion. Used for live inference and parity tests.

    For bulk preprocessing, use `preprocess._vectorized_events_to_X` which
    produces the full 16-feature output much faster.
    """
    action = row['action'] if isinstance(row, dict) else row.get('action')
    op_id = _ACTION_MAP.get(action)
    if op_id is None:
        return None

    side = row['side'] if isinstance(row, dict) else row.get('side', 'N')
    side_id = _SIDE_MAP.get(side, SIDE_NA)

    price = float(row['price']) if row.get('price') is not None else 0.0
    size = float(row['size']) if row.get('size') is not None else 0.0
    depth_raw = row.get('depth')
    depth = int(depth_raw) if depth_raw is not None else 0
    if op_id == OP_TRADE:
        depth = TRADE_DEPTH_SENTINEL

    bid_px = float(row.get('bid_px_00') or 0.0)
    ask_px = float(row.get('ask_px_00') or 0.0)
    top5_bid = float(sum(row.get(f'bid_sz_{i:02d}') or 0.0 for i in range(5)))
    top5_ask = float(sum(row.get(f'ask_sz_{i:02d}') or 0.0 for i in range(5)))

    agg = classify_aggressor(price, bid_px, ask_px) if op_id == OP_TRADE else AGG_NA

    ts = row.get('ts_event')
    if ts is None:
        return None
    ts_ns = int(ts.value) if isinstance(ts, pd.Timestamp) else int(ts)

    return M013Event(
        op_id=op_id, side_id=side_id, depth=depth, aggressor_id=agg,
        price=price, size=size, ts_ns=ts_ns,
        bid_px_00=bid_px, ask_px_00=ask_px,
        top5_bid_depth=top5_bid, top5_ask_depth=top5_ask,
    )


# ── live IBKR adapter (used in inference.py) ─────────────────────────

def from_ibkr_dom_update(
    op: int, side: int, level: int, price: float, size: float, ts_ns: int,
    book_snapshot: dict,
) -> M013Event:
    return M013Event(
        op_id=op, side_id=side, depth=level, aggressor_id=AGG_NA,
        price=price, size=size, ts_ns=ts_ns,
        bid_px_00=book_snapshot.get('bid_px_00', 0.0),
        ask_px_00=book_snapshot.get('ask_px_00', 0.0),
        top5_bid_depth=book_snapshot.get('top5_bid', 0.0),
        top5_ask_depth=book_snapshot.get('top5_ask', 0.0),
    )


def from_ibkr_trade_tick(
    price: float, size: float, ts_ns: int, book_snapshot: dict,
) -> M013Event:
    agg = classify_aggressor(
        price,
        book_snapshot.get('bid_px_00', 0.0),
        book_snapshot.get('ask_px_00', 0.0),
    )
    return M013Event(
        op_id=OP_TRADE, side_id=SIDE_NA, depth=TRADE_DEPTH_SENTINEL,
        aggressor_id=agg, price=price, size=size, ts_ns=ts_ns,
        bid_px_00=book_snapshot.get('bid_px_00', 0.0),
        ask_px_00=book_snapshot.get('ask_px_00', 0.0),
        top5_bid_depth=book_snapshot.get('top5_bid', 0.0),
        top5_ask_depth=book_snapshot.get('top5_ask', 0.0),
    )
