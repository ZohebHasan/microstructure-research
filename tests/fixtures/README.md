# Test fixtures

Hermetic, deterministic fixtures for the `microstructure-research` test
suite. Everything here is in-memory or under `tmp_path` — the suite
never reaches a real broker, exchange feed, or shared filesystem.

The fixtures themselves live in [`tests/conftest.py`](../conftest.py).
This directory is reserved for any **static data** the fixtures might
load (recorded book snapshots, synthetic option chains, golden-output
JSON, etc.). It is currently empty — add data here only when a test
genuinely needs a pre-built artefact that would be awkward to construct
in Python.

## Available pytest fixtures

| Fixture            | Scope    | Returns           | Purpose                                                              |
| ------------------ | -------- | ----------------- | -------------------------------------------------------------------- |
| `tmp_runtime_dir`  | function | `pathlib.Path`    | Fresh paper-mode runtime dir with every SQLite DB pre-initialised from `project003/oms/schema.sql`. |
| `mock_broker`      | function | `MockBroker`      | In-memory IB client stub. Records every call, never opens a socket.  |
| `mock_l2_stream`   | function | `MockL2Stream`    | Deterministic synthetic Level-2 book the test can drive tick-by-tick.|
| `mock_market_data` | function | `MockMarketData`  | Deterministic synthetic stock + option + trade tape.                 |

All fixtures are function-scoped so state never leaks between tests.

### `tmp_runtime_dir`

Yields a `Path` shaped like `project003/runtime/` (paper mode). The
following databases are created and have the full consolidated schema
applied:

- `accounting_paper.db` — `trades`, `trade_events`
- `trade_log_paper.db` — `model_trades`, `model_ticks`, `model_signals`,
  `model_fills`, `model_datasets`, `capital_injections`
- `oms_paper.db` — `orders`
- `order_audit_paper.db` — `order_audit`
- `positions_paper.db` — `positions`
- `shadow_paper.db` — `shadow_trades`

```python
def test_orders_table_present(tmp_runtime_dir):
    import sqlite3
    con = sqlite3.connect(tmp_runtime_dir / "oms_paper.db")
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    assert ("orders",) in rows
```

Tests that need to redirect engine writes into the temp dir should
`monkeypatch.setattr` the relevant getter in `project003.state_paths`.

### `mock_broker`

```python
def test_entry_records_one_place_order(mock_broker):
    mock_broker.set_next_fill(price=1.25)
    oid = mock_broker.place_order(
        "TSLA  20260620C00250000", side="BUY", qty=1,
        order_type="LMT", limit_price=1.30,
    )
    assert mock_broker.orders[oid].state == "FILLED"
    assert [c.method for c in mock_broker.calls] == ["place_order"]
```

Driver helpers (not part of the real broker API):

- `set_next_fill(price, qty=None)` — auto-fill the next placed order.
- `fire_status(order_id, status, **kw)` — push a status update to all
  registered status callbacks.
- `register_status_callback(cb)` — subscribe to status updates.
- `disconnect()` — flip `connected` to `False`.

### `mock_l2_stream`

```python
def test_book_imbalance(mock_l2_stream):
    seen = []
    mock_l2_stream.subscribe(seen.append)
    mock_l2_stream.push("bid", 250.10, 500)
    mock_l2_stream.push("ask", 250.12, 100)
    mock_l2_stream.tick()
    assert seen[0].top_bid().size == 500
    assert seen[0].top_ask().size == 100
```

Levels are kept sorted (bids descending, asks ascending). Pushing
`size=0` removes that price level.

### `mock_market_data`

```python
def test_stock_callback_fires(mock_market_data):
    seen = []
    mock_market_data.register_stock_callback(
        "t", lambda mid, bid, ask, ts: seen.append(mid)
    )
    mock_market_data.set_stock(mid=250.10)
    assert seen == [250.10]
```

Mirrors the registration surface of `project003.data.market_stream`:
`register_stock_callback`, `register_option_callback`,
`register_trade_callback`. Use `set_stock`, `set_option`, and
`fire_trade` to drive deterministic events.

## Adding new fixtures

1. Add the fixture in `tests/conftest.py` with a clear docstring.
2. Keep it **deterministic** — no real clock, no network, no shared
   global state.
3. Default to `function` scope. Use a wider scope only for genuinely
   read-only setup that's measurably slow.
4. Update the table above and add a short usage example.
