"""Compatibility shims for the manual-only deployment.

Provides no-op stubs for engines that were removed (model001 AlgoEngine)
so the market_stream wiring imports succeed and ticks flow through as
no-ops. Keeps the public surface stable without resurrecting the
retired model code.
"""
from __future__ import annotations


class _NoOpAlgoEngine:
    """Drop-in replacement for the removed Model001AlgoEngine."""

    def __init__(self, paper_mode: bool = True, **_kwargs) -> None:
        self.paper_mode = bool(paper_mode)

    def load_models(self) -> None:
        return None

    def on_book_update(self, *_args, **_kwargs) -> None:
        return None

    def on_stock_tick(self, *_args, **_kwargs) -> None:
        return None

    def on_option_tick(self, *_args, **_kwargs) -> None:
        return None

    def on_trade(self, *_args, **_kwargs) -> None:
        return None
