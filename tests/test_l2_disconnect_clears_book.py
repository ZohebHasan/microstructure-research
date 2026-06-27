"""H5 from the 2026-05-13 audit: L2Stream._disconnect must clear
_book and pressure state, not just tickers/contracts.

Pre-fix: a mid-day IBKR disconnect left consumers (model001 ensemble,
exit engine, pressure scorer) consuming the LAST frame for the entire
reconnect window (~30 s). No signal that the depth was frozen.

Post-fix: disconnect clears _book, _pressure_score, _pressure_details.
Consumers see a flat/empty book until reconnection refills it.
"""
from __future__ import annotations


def test_disconnect_clears_book_and_pressure_state():
    from project003.data.l2_stream import L2Stream
    s = L2Stream()
    # Seed book with non-empty depth and pressure state.
    s._book.bids[2.40] = 50
    s._book.asks[2.50] = 40
    s._pressure_score = 25.0
    s._pressure_details = {"bid_wall": 50}

    # _disconnect should clear everything.
    s._disconnect()
    assert s._connected is False
    assert s._status == "disconnected"
    # Book must be empty (consumers gated on `connected` may still query)
    assert len(s._book.bids) == 0
    assert len(s._book.asks) == 0
    # Pressure must be reset
    assert s._pressure_score == 0.0
    assert s._pressure_details == {}


def test_disconnect_clears_book_under_lock():
    """Concurrency: the clear happens under the same _lock that
    snapshot/book readers acquire. A reader spinning on snapshot
    during a disconnect must either see the old book OR the cleared
    book — never a half-cleared inconsistent state."""
    from project003.data.l2_stream import L2Stream
    s = L2Stream()
    s._book.bids[1.00] = 10
    s._book.asks[1.10] = 10
    # Acquire the lock externally and verify _disconnect can wait for
    # it (would deadlock if the previous bug missed the lock).
    import threading
    cleared = threading.Event()

    def _disconnect_in_thread():
        s._disconnect()
        cleared.set()

    # Hold the lock briefly, kick off disconnect, release, see clear.
    s._lock.acquire()
    t = threading.Thread(target=_disconnect_in_thread, daemon=True)
    t.start()
    # disconnect should block on the lock and clear after we release.
    import time
    time.sleep(0.05)
    assert not cleared.is_set()
    s._lock.release()
    cleared.wait(timeout=1.0)
    assert cleared.is_set()
    assert len(s._book.bids) == 0
