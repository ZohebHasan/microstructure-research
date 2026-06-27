import os
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"), override=True)

# ── IBKR ──
IBKR_HOST = os.getenv("IBKR_HOST", "127.0.0.1")
IBKR_PORT_LIVE = int(os.getenv("IBKR_PORT_LIVE", "4001"))
IBKR_PORT_PAPER = int(os.getenv("IBKR_PORT_PAPER", "4002"))

# Per-mode IBKR clientIds. Distinct values per mode mean the paper and live
# connections are logically independent at the broker layer — the broker
# tracks them as separate clients, and any "clientId already in use" race
# during a swap can't crossbleed paper orders into the live account or
# vice-versa. Override via env vars only if you also have other ib_insync
# consumers on the same gateway.
IBKR_CLIENT_ID_TRADING_PAPER = int(os.getenv("IBKR_CLIENT_ID_TRADING_PAPER", "1"))
IBKR_CLIENT_ID_TRADING_LIVE  = int(os.getenv("IBKR_CLIENT_ID_TRADING_LIVE",  "2"))
IBKR_CLIENT_ID_STREAM_PAPER  = int(os.getenv("IBKR_CLIENT_ID_STREAM_PAPER",  "10"))
IBKR_CLIENT_ID_STREAM_LIVE   = int(os.getenv("IBKR_CLIENT_ID_STREAM_LIVE",   "31"))
# Backwards-compat alias — older code paths read the singular name. Defaults
# to the LIVE id since we boot live by default.
IBKR_CLIENT_ID_TRADING = IBKR_CLIENT_ID_TRADING_PAPER

# F5 fix (2026-05-14 audit): default to PAPER-SAFE. The boot script
# `deploy/start_trading.sh` launches the gateway in paper (port 4002)
# when mode_state.json is missing or corrupt — this default must match
# or the Python app will try port 4001 against a paper gateway.
IBKR_LIVE = False

# ── Manual desk: dismantled ──
# The manual discretionary desk is dismantled from the running system
# (no UI, no API endpoints, no entry path). The archived implementation
# has been deleted; this constant only remains for the unlock-gate UI
# label. Manual will not return at this account size.
MANUAL_UNLOCK_BALANCE = 20_000_000.0

# ── Trading ──
SYMBOL = "TSLA"

# ── Risk / session policy ──
TRADING_WINDOW_OPEN_ET = "09:30"
TRADING_WINDOW_CLOSE_ET = "11:15"

# Unattended mode turns the app into a protective execution box instead of a
# discretionary control panel once a trade is live.
UNATTENDED_MODE = True
LOCK_OVERRIDES_WHILE_ACTIVE = True

# Daily loss guard rails. The app enforces one trade per day; these limits
# also lock the system after sustained losses.
MAX_DAILY_LOSS_DOLLAR = 400.0
MAX_DAILY_LOSING_TRADES = 1

# Opening-risk controls. The first few minutes are the least trustworthy, so
# unattended entries start smaller and rely on an explicit early-failure kill.
OPENING_ENTRY_SIZE_WINDOW_MIN = 5.0
OPENING_ENTRY_SIZE_MULTIPLIER = 0.65

# (Disaster stop removed — manual subsystem now uses Python-checked
# −50% hard stop in manual.exit_engine, matching the algo's architecture.)

# ── Capital ───────────────────────────────────────────────────────────
# Single shared pool. Manual and the algo BOTH size against the pool —
# each independently capped at 30% per trade (MANUAL_HARD_CAP_FRACTION).
# If both fire on the same day, they collectively deploy up to 60% of
# the pool. Same rule for paper and live cash; only the pool source
# differs:
#   paper → SHARED_PAPER_CAPITAL (this constant)
#   live  → IBKR net liquidation, snapshotted at the day's first BP read
#           by data.market_stream.get_session_starting_equity()
SHARED_PAPER_CAPITAL = 5000.0           # The single paper pool

# Legacy names kept as aliases for code/tests/UI that hasn't been
# migrated. They all resolve to the same shared pool.
PAPER_STARTING_CAPITAL  = SHARED_PAPER_CAPITAL
PAPER_MANUAL_ALLOCATION = SHARED_PAPER_CAPITAL
PAPER_ALGO_ALLOCATION   = SHARED_PAPER_CAPITAL
PAPER_MODEL001_CAPITAL  = SHARED_PAPER_CAPITAL

PAPER_COMPOUNDING = True              # Reinvest realized P&L back to the shared pool

# ── Vault (disabled — full compounding) ──
MANUAL_VAULT_PCT = 0
ALGO_VAULT_PCT = 0

# ── Option picker per-contract premium cap (test rig) ──────────────────
# When set to a positive USD value, the option picker filters out any
# candidate whose 1-contract cost (mid × 100) exceeds this cap. The
# default of None disables the filter. Used by the cash-test rig to
# bound individual trade size while still routing through the normal
# model → allocator → broker pipeline.
OPTION_PICKER_MAX_PREMIUM_USD = None
