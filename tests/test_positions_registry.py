"""Unit tests for the position ownership registry.

Locks in the invariants that the manual + algo subsystems rely on:
  - one open position per (broker, OSI), regardless of owner
  - cross-owner attempts to add to an open position raise
  - get_owned_osis() returns a clean per-owner set
  - get_unowned_broker_positions() correctly identifies orphans
  - record_partial_close decrements then closes when qty hits zero
  - record_close hard-finalises regardless of remaining qty
"""
from __future__ import annotations

import importlib
import pathlib
import threading

import pytest


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """Fresh in-memory-style registry for each test, using a temp DB.

    Paper/cash isolation: registry now resolves its DB path via
    project003.state_paths.accounting_db(). We override that to point at a
    per-test temp file, then reset the threading.local cache and the
    per-mode init flag so init_db() rebuilds schema in the temp DB.
    """
    from project003.positions import registry as r
    from project003 import state_paths

    test_db = pathlib.Path(tmp_path) / "test_accounting.db"
    monkeypatch.setattr(state_paths, "accounting_db", lambda: test_db)
    monkeypatch.setattr(r, "_RUNTIME", pathlib.Path(tmp_path))
    monkeypatch.setattr(r, "_local", threading.local())
    monkeypatch.setattr(r, "_inited_modes", set())
    r.init_db()
    return r


# ─── basic open / close ────────────────────────────────────────────────

def test_record_open_creates_row(registry):
    registry.record_open(
        owner="model001", trade_id="t1",
        broker="ibkr", osi_symbol="TSLA260508C00410000",
        qty=2, avg_price=5.40,
    )
    rows = registry.get_open_positions()
    assert len(rows) == 1
    assert rows[0]["owner"] == "model001"
    assert rows[0]["qty"] == 2
    assert rows[0]["avg_price"] == 5.40


def test_record_open_zero_qty_is_noop(registry):
    registry.record_open(
        owner="manual", trade_id="t1", broker="ibkr",
        osi_symbol="X", qty=0, avg_price=1.0,
    )
    assert registry.get_open_positions() == []


def test_get_owner_of_returns_owner_for_open_row(registry):
    registry.record_open(
        owner="manual", trade_id="t1", broker="ibkr",
        osi_symbol="ABC", qty=1, avg_price=2.0,
    )
    assert registry.get_owner_of("ibkr", "ABC") == "manual"
    assert registry.get_owner_of("ibkr", "DOES_NOT_EXIST") is None


def test_get_owned_osis_filters_by_owner(registry):
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="A", qty=1, avg_price=1.0)
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="B", qty=2, avg_price=2.0)
    assert registry.get_owned_osis("manual") == {"A"}
    assert registry.get_owned_osis("model001") == {"B"}


# ─── add-on (incremental fill) ─────────────────────────────────────────

def test_add_on_fill_same_owner_updates_row_with_vwap(registry):
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="X", qty=2, avg_price=5.00)
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="X", qty=1, avg_price=6.00)
    rows = registry.get_open_positions()
    assert len(rows) == 1, "add-on must update, not insert"
    row = rows[0]
    assert row["qty"] == 3
    # VWAP: (5.0*2 + 6.0*1)/3 = 5.333…
    assert abs(row["avg_price"] - 16.0 / 3.0) < 1e-9


def test_cross_owner_open_on_existing_row_raises(registry):
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="X", qty=1, avg_price=5.0)
    with pytest.raises(RuntimeError, match="registry conflict"):
        registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                             osi_symbol="X", qty=1, avg_price=5.0)


def test_after_close_other_owner_can_reclaim_osi(registry):
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="X", qty=2, avg_price=5.0)
    registry.record_close(broker="ibkr", osi_symbol="X", exit_price=6.0)
    # Once closed, manual can take the same OSI on a new trade.
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="X", qty=1, avg_price=4.0)
    assert registry.get_owner_of("ibkr", "X") == "manual"


# ─── partial close / close ─────────────────────────────────────────────

def test_partial_close_decrements_qty(registry):
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="X", qty=3, avg_price=5.0)
    registry.record_partial_close(broker="ibkr", osi_symbol="X",
                                   qty_closed=1, exit_price=6.0)
    rows = registry.get_open_positions()
    assert len(rows) == 1
    assert rows[0]["qty"] == 2


def test_partial_close_to_zero_finalises_row(registry):
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="X", qty=2, avg_price=5.0)
    registry.record_partial_close(broker="ibkr", osi_symbol="X",
                                   qty_closed=2, exit_price=7.0)
    assert registry.get_open_positions() == []
    # Owner lookup returns None for closed positions.
    assert registry.get_owner_of("ibkr", "X") is None


def test_partial_close_more_than_held_caps_at_zero(registry):
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="X", qty=1, avg_price=5.0)
    registry.record_partial_close(broker="ibkr", osi_symbol="X",
                                   qty_closed=99, exit_price=6.0)
    assert registry.get_open_positions() == []


def test_partial_close_on_unknown_osi_is_noop(registry):
    registry.record_partial_close(broker="ibkr", osi_symbol="DOES_NOT_EXIST",
                                   qty_closed=1, exit_price=5.0)
    assert registry.get_open_positions() == []


def test_record_close_force_finalises(registry):
    registry.record_open(owner="manual", trade_id="m1", broker="ibkr",
                         osi_symbol="X", qty=5, avg_price=5.0)
    registry.record_close(broker="ibkr", osi_symbol="X", exit_price=0.0)
    assert registry.get_open_positions() == []


# ─── orphan filter ─────────────────────────────────────────────────────

def test_unowned_broker_positions_excludes_registered(registry):
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="A", qty=1, avg_price=5.0)
    broker = [
        {"osi_symbol": "A", "qty": 1, "broker": "ibkr"},  # owned
        {"osi_symbol": "B", "qty": 2, "broker": "ibkr"},  # orphan
    ]
    orphans = registry.get_unowned_broker_positions(broker)
    assert [bp["osi_symbol"] for bp in orphans] == ["B"]


def test_unowned_broker_positions_empty_input(registry):
    assert registry.get_unowned_broker_positions([]) == []


def test_unowned_broker_positions_after_close_treats_as_orphan(registry):
    registry.record_open(owner="model001", trade_id="t1", broker="ibkr",
                         osi_symbol="A", qty=1, avg_price=5.0)
    registry.record_close(broker="ibkr", osi_symbol="A", exit_price=6.0)
    # Closed row no longer "owns" the OSI in registry; broker still showing
    # qty=1 → that's now an orphan.
    orphans = registry.get_unowned_broker_positions(
        [{"osi_symbol": "A", "qty": 1, "broker": "ibkr"}]
    )
    assert [bp["osi_symbol"] for bp in orphans] == ["A"]


# ─── owner validation ─────────────────────────────────────────────────

def test_unknown_owner_raises_via_validate_owner(registry):
    from project003.positions import validate_owner
    with pytest.raises(ValueError, match="unknown owner"):
        validate_owner("not_a_real_owner")


def test_record_open_with_bad_owner_raises(registry):
    with pytest.raises(ValueError, match="unknown owner"):
        registry.record_open(owner="bogus", trade_id="t1", broker="ibkr",
                             osi_symbol="X", qty=1, avg_price=5.0)


# ─── concurrency safety: multi-thread writes ──────────────────────────

def test_concurrent_writes_dont_corrupt(registry):
    """Hammer the registry with concurrent writes from two threads to check
    SQLite WAL + thread-local connection cache hold up.

    Both threads write to DIFFERENT OSIs so no conflict expected — purely
    a smoke test for the connection layer.
    """
    import threading

    def writer(owner, osi):
        for i in range(20):
            registry.record_open(
                owner=owner, trade_id=f"{owner}-{i}",
                broker="ibkr", osi_symbol=osi,
                qty=1, avg_price=5.0 + i * 0.01,
            )
            registry.record_partial_close(
                broker="ibkr", osi_symbol=osi,
                qty_closed=1, exit_price=5.5,
            )

    t1 = threading.Thread(target=writer, args=("manual", "OSI_A"))
    t2 = threading.Thread(target=writer, args=("model001", "OSI_B"))
    t1.start(); t2.start()
    t1.join(); t2.join()

    # End state: both flat (each thread did 20 open+close cycles).
    assert registry.get_open_positions() == []
