"""H8 from the 2026-05-13 audit: `get_capital_allocator()` singleton
init must be lock-protected. Two threads racing the first call can
both see `None`, both construct an instance, and the loser ends up
holding a phantom reference that has no owners registered and no
session_budget set.

App boot fires model001 + model002 schedulers in parallel; both call
`get_capital_allocator()`. The race window is small but real.
"""
from __future__ import annotations

import threading
from unittest.mock import patch


def test_concurrent_init_returns_same_instance():
    """N threads racing the first init must all receive the same
    instance — no phantom losers."""
    import project003.allocator.coordinator as _coord
    # Reset module state so we exercise the cold-start path.
    _coord._allocator_instance = None

    barrier = threading.Barrier(8)
    results: list = []

    def _grab():
        barrier.wait()
        results.append(_coord.get_capital_allocator())

    threads = [threading.Thread(target=_grab) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)

    assert len(results) == 8
    first = results[0]
    for inst in results[1:]:
        assert inst is first, "concurrent init produced different instances"


def test_init_is_idempotent_under_repeated_calls():
    import project003.allocator.coordinator as _coord
    _coord._allocator_instance = None
    a = _coord.get_capital_allocator()
    b = _coord.get_capital_allocator()
    c = _coord.get_capital_allocator()
    assert a is b is c
