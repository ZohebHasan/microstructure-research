"""Persisted paper/live + per-model toggle state.

`runtime/mode_state.json` is the single source of truth for:
  - `manual_live`     IBKR gateway port selection (cfg.IBKR_LIVE)
  - `algo_paper`      model001 paper_mode
  - `m002_enabled`    model002 enabled flag
  - `m002_paper_mode` model002 paper_mode

`load_persisted_modes()` runs at boot — restores every toggle AND
re-initializes the capital allocator to the right mode before any
scheduler can use it.

`save_mode_state()` runs whenever an operator toggles anything via
the UI/API endpoints. Atomic write (temp file + os.replace) so a
crash mid-write can't leave a half-written file.
"""
from __future__ import annotations

import json
import os
import traceback
from pathlib import Path

# F6 fix: anchor to project root so cwd shifts don't silently boot
# with default-live in a paper-mode environment.
from project003 import state_paths as _state_paths
MODE_STATE_FILE = _state_paths.mode_state_file()


def load_persisted_modes() -> None:
    """Restore every toggle from disk + bootstrap allocator mode."""
    try:
        if not MODE_STATE_FILE.exists():
            return
        data = json.loads(MODE_STATE_FILE.read_text())
        import project003.config as cfg
        # F5 fix (2026-05-14 audit): default to paper-SAFE if the
        # persisted state is missing the manual_live key. The bash
        # boot script defaults paper (port 4002); we must match it to
        # avoid cold-start port mismatch.
        cfg.IBKR_LIVE = data.get("manual_live", False)
        from project003.models.series_00.model001 import get_scheduler as get_m1
        get_m1().paper_mode = data.get("algo_paper", True)
        # F-API-007 / F-SM-023: restore m002 enabled + paper_mode.
        try:
            from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
            m2 = get_m2()
            if "m002_enabled" in data:
                m2.enabled = bool(data["m002_enabled"])
            if "m002_paper_mode" in data:
                m2.paper_mode = bool(data["m002_paper_mode"])
        except Exception:
            pass
        # Bootstrap the allocator into the right mode BEFORE any
        # scheduler tries to use it. The m002 scheduler usually does
        # this inside start(), but start() short-circuits when
        # enabled=False — and the live-test admin endpoint or any
        # manual flow needs a correctly-moded allocator regardless.
        try:
            from project003.allocator import get_capital_allocator
            allocator = get_capital_allocator()
            m2_paper = bool(data.get("m002_paper_mode", True))
            m1_paper = bool(data.get("algo_paper", True))
            # Live wins: if EITHER model wants live, init live.
            paper_mode = m2_paper and m1_paper
            allocator.initialize(paper_mode=paper_mode)
        except Exception:
            pass
    except Exception:
        traceback.print_exc()


def save_mode_state() -> None:
    """Atomically persist current toggle states to disk."""
    try:
        import project003.config as cfg
        from project003.models.series_00.model001 import get_scheduler as get_m1
        data: dict = {
            "manual_live": cfg.IBKR_LIVE,
            "algo_paper": get_m1().paper_mode,
        }
        # Include m002 toggles if the scheduler is alive.
        try:
            from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
            m2 = get_m2()
            data["m002_enabled"] = bool(getattr(m2, "_enabled", True))
            data["m002_paper_mode"] = bool(getattr(m2, "_paper_mode", True))
        except Exception:
            pass
        MODE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = MODE_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(str(tmp), str(MODE_STATE_FILE))
    except Exception:
        traceback.print_exc()
