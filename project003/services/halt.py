"""Trading-halted kill-switch state persistence.

`TRADING_HALTED` lives in `project003.models.series_00.model001.config` so the
scheduler tick loop can read it cheaply. This module is responsible
for keeping that flag in sync with on-disk state across restarts.

Previously the kill switch was in-process only (F-API-002): any OOM,
restart, or systemd cycle silently cleared the halt. Now durable:
toggle the flag → call `persist_halt_state(True)` → reboot →
`load_persisted_halt_state()` restores it.
"""
from __future__ import annotations

import json
import os
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path

# F6 fix (2026-05-14 audit): anchor to the project root so the file
# resolves correctly regardless of cwd. Previously a systemd unit
# without WorkingDirectory= or any cd would silently boot un-halted.
from project003 import state_paths as _state_paths
HALT_STATE_PATH = _state_paths.halt_state_file()
halt_state_lock = threading.Lock()


def load_persisted_halt_state() -> None:
    """Restore TRADING_HALTED from disk on app start. Call once during
    application startup; no-op if the state file doesn't exist."""
    try:
        if not HALT_STATE_PATH.exists():
            return
        from project003.models.series_00.model001 import config as _m1cfg
        data = json.loads(HALT_STATE_PATH.read_text())
        halt = bool(data.get("halted", False))
        _m1cfg.TRADING_HALTED = halt
        if halt:
            print(f"[MODEL001] kill switch restored from {HALT_STATE_PATH}: ENGAGED")
    except Exception:
        traceback.print_exc()


def persist_halt_state(halt: bool) -> None:
    """Atomically write the halt flag to disk. Crash-safe via temp-file
    + os.replace."""
    try:
        HALT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = HALT_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "halted": bool(halt),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }))
        os.replace(str(tmp), str(HALT_STATE_PATH))
    except Exception:
        traceback.print_exc()
