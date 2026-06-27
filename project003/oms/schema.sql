-- ============================================================================
-- microstructure-research — consolidated SQLite schema
-- ============================================================================
--
-- The runtime engine uses several SQLite databases, written to a mode-aware
-- `project003/runtime/` directory. The active mode (`paper` vs `live`) is
-- chosen at startup; database filenames are suffixed accordingly so paper
-- and live state are physically isolated and cannot leak across modes.
--
-- Runtime DBs (each created lazily by the owning subsystem):
--   accounting_{paper,live}.db    — broker/accounting.py
--                                   tables: trades, trade_events
--   trade_log_{paper,live}.db     — broker/trade_logger.py
--                                   tables: model_trades, model_ticks,
--                                           model_signals, model_fills,
--                                           model_datasets,
--                                           capital_injections
--   oms_{paper,live}.db           — oms/persistence.py
--                                   tables: orders
--   order_audit_{paper,live}.db   — order_verifier/verifier.py
--                                   tables: order_audit
--   positions_{paper,live}.db     — positions/registry.py
--                                   tables: positions
--   shadow_{paper,live}.db        — services/m002_shadow.py (research-only)
--                                   tables: shadow_trades
--
-- Non-SQL runtime state (JSON / JSONL files in `project003/runtime/`):
--   halt_state.json               — persisted halt + reason
--   panic_state.json              — panic latch
--   mode_state.json               — current paper/live mode
--   alerts.jsonl                  — append-only structured alert log
--                                   (rotated at ~5 MB)
--   orphan_fills.jsonl            — orphan-fill audit trail
--   exit_engine_state_*.json      — exit engine snapshot
--
-- This file consolidates every CREATE TABLE / CREATE INDEX statement that
-- the engine emits at boot, so it can be applied in one shot to a fresh
-- SQLite file for testing, debugging, or schema review.
--
-- Recommended PRAGMAs (applied per-connection by the runtime, NOT by this
-- file — kept here for reference):
--     PRAGMA journal_mode = WAL;
--     PRAGMA synchronous  = NORMAL;
--     PRAGMA busy_timeout = 5000;   -- ride out short lock contention
--     -- PRAGMA foreign_keys = ON;  -- intentionally OFF; see notes below.
--
-- Notes on foreign keys:
--   The schema declares a couple of FK columns (model_ticks.trade_id,
--   model_fills.trade_id, trade_events.trade_id) but FK enforcement is
--   intentionally NOT enabled. Several write paths legitimately emit
--   child rows before the parent row exists (e.g. tick snapshots taken
--   at entry-decision time vs the parent `trades` INSERT at finalize).
--   Treat `trade_id` columns in event/tick tables as a free-form audit
--   key; do not rely on referential integrity.
-- ============================================================================


-- ============================================================================
-- accounting_{mode}.db
-- ============================================================================

-- One row per completed (or in-flight) trade, across both the manual desk
-- and the algorithmic models. This is the canonical accounting record and
-- backs the /accounting UI.
CREATE TABLE IF NOT EXISTS trades (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id                 TEXT    UNIQUE NOT NULL,
    department               TEXT    NOT NULL,        -- 'manual' or 'algo'
    direction                TEXT    NOT NULL,        -- 'long' or 'short'
    option_symbol            TEXT    NOT NULL,
    tsla_price_at_entry      REAL,
    strike                   REAL,

    -- Entry
    entry_time               TEXT    NOT NULL,
    entry_price              REAL    NOT NULL,
    entry_contracts          INTEGER NOT NULL,

    -- Exit
    exit_time                TEXT,
    exit_price               REAL,
    exit_reason              TEXT,

    -- P&L
    pnl_dollar               REAL DEFAULT 0,
    pnl_pct                  REAL DEFAULT 0,
    max_pnl_pct              REAL DEFAULT 0,
    min_pnl_pct              REAL DEFAULT 0,

    -- Execution quality
    entry_fill_latency_ms    REAL,
    exit_fill_latency_ms     REAL,
    entry_spread_pct         REAL,
    exit_spread_pct          REAL,
    entry_bsm_edge           REAL,   -- fair_value - fill_price at entry
    exit_bsm_edge            REAL,   -- fill_price - fair_value at exit

    -- Algo-specific
    day_prob                 REAL,   -- classifier probability
    chop_gated               INTEGER,-- 1 if chop gate blocked this day
    regime_at_entry          TEXT,
    regime_score_at_entry    REAL,
    flow_pct_at_entry        REAL,
    vol_proxy                REAL,

    -- Vault accounting
    pnl_to_capital           REAL DEFAULT 0,
    pnl_to_vault             REAL DEFAULT 0,
    vault_pct_used           INTEGER DEFAULT 40,

    -- Lifecycle
    status                   TEXT DEFAULT 'open',    -- 'open' | 'closed' | 'paper'
    paper_mode               INTEGER DEFAULT 0,      -- 1 if paper trade
    created_at               TEXT DEFAULT (datetime('now')),

    -- Free-form JSON blob for anything that doesn't fit a column
    metadata                 TEXT
);

-- Append-only event log keyed by trade_id. Event types include
-- 'entry_fill', 'exit_fill', 'signal', 'tick_snapshot'.
-- NOTE: trade_id is a free-form key here; no FK is enforced because
-- snapshots can be written before the parent `trades` row exists.
CREATE TABLE IF NOT EXISTS trade_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id    TEXT    NOT NULL,
    event_type  TEXT    NOT NULL,
    timestamp   TEXT    NOT NULL,
    data        TEXT                -- JSON blob
);

CREATE INDEX IF NOT EXISTS idx_trades_dept   ON trades(department);
CREATE INDEX IF NOT EXISTS idx_trades_time   ON trades(entry_time);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_events_trade  ON trade_events(trade_id);
CREATE INDEX IF NOT EXISTS idx_events_type   ON trade_events(event_type);


-- ============================================================================
-- trade_log_{mode}.db
-- ============================================================================

-- Rich per-trade record emitted by automated models. Captures everything
-- a research notebook might want: timing, execution quality, market
-- context, model features, and sizing breadcrumbs. The `metadata` blob
-- in `trades` (accounting DB) is the lightweight equivalent; this table
-- is the fat audit trail.
CREATE TABLE IF NOT EXISTS model_trades (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id                    TEXT    UNIQUE NOT NULL,
    model                       TEXT    NOT NULL,
    date                        TEXT    NOT NULL,
    direction                   TEXT    NOT NULL,
    option_symbol               TEXT    NOT NULL,
    strike                      REAL,

    -- Timing
    signal_time                 TEXT,
    entry_time                  TEXT,
    exit_time                   TEXT,
    time_in_trade_s             REAL,

    -- Entry execution
    entry_price                 REAL,
    entry_bid                   REAL,
    entry_ask                   REAL,
    entry_mid                   REAL,
    entry_bsm_fv                REAL,
    entry_contracts             INTEGER,
    entry_fill_latency_ms       REAL,
    entry_slippage_vs_mid       REAL,
    entry_slippage_vs_fv        REAL,
    entry_spread_pct            REAL,
    entry_negotiation_steps     INTEGER,
    entry_final_phase           TEXT,

    -- Exit execution
    exit_price                  REAL,
    exit_bid                    REAL,
    exit_ask                    REAL,
    exit_mid                    REAL,
    exit_bsm_fv                 REAL,
    exit_reason                 TEXT,
    exit_fill_latency_ms        REAL,
    exit_slippage_vs_mid        REAL,
    exit_slippage_vs_fv         REAL,
    exit_spread_pct             REAL,
    exit_negotiation_steps      INTEGER,
    exit_final_phase            TEXT,
    exit_urgency                TEXT,

    -- P&L
    pnl_dollar                  REAL DEFAULT 0,
    pnl_pct                     REAL DEFAULT 0,
    mfe_pct                     REAL DEFAULT 0,
    mae_pct                     REAL DEFAULT 0,
    mfe_dollar                  REAL DEFAULT 0,
    mae_dollar                  REAL DEFAULT 0,

    -- Market context at entry
    tsla_price_at_entry         REAL,
    tsla_bid_at_entry           REAL,
    tsla_ask_at_entry           REAL,
    gap_pct                     REAL,
    regime                      TEXT,
    regime_score                REAL,
    flow_pct                    REAL,
    flow_pct_today              REAL,
    atm_iv                      REAL,
    atm_gamma                   REAL,
    session_volume_ratio        REAL,
    l2_pressure                 REAL,

    -- Model features (model001 / model002)
    day_prob                    REAL,
    chop_gated                  INTEGER,
    vol_proxy                   REAL,
    exit_stage                  TEXT,
    v1_long_prob                REAL,
    v1_short_prob               REAL,
    mega_long_prob              REAL,
    mega_short_prob             REAL,
    flex_agreement              INTEGER,
    flex_window                 INTEGER,
    minute_of_day               REAL,

    -- Sizing breadcrumbs
    paper_bp_before             REAL,
    paper_bp_after              REAL,
    sizing_method               TEXT,

    -- Lifecycle
    paper_mode                  INTEGER DEFAULT 1,
    status                      TEXT DEFAULT 'open',
    created_at                  TEXT DEFAULT (datetime('now'))
);

-- Periodic in-trade snapshot. Drives MFE/MAE curves and post-trade
-- microstructure replay.
CREATE TABLE IF NOT EXISTS model_ticks (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id           TEXT    NOT NULL,
    timestamp          TEXT    NOT NULL,
    seconds_in_trade   REAL,
    option_mid         REAL,
    option_bid         REAL,
    option_ask         REAL,
    tsla_mid           REAL,
    pnl_pct            REAL,
    pnl_dollar         REAL,
    max_pnl_pct        REAL,
    regime             TEXT,
    l2_pressure        REAL,
    flow_pct           REAL
    -- FK (model_trades.trade_id) declared but NOT enforced; ticks can
    -- arrive before the parent row is finalized.
);

-- Every model entry signal, fired or gated. `features` is a JSON blob.
CREATE TABLE IF NOT EXISTS model_signals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    model        TEXT    NOT NULL,
    timestamp    TEXT    NOT NULL,
    signal_type  TEXT    NOT NULL,
    direction    TEXT,
    fired        INTEGER DEFAULT 0,    -- 1 if it became a real trade
    reason       TEXT,                  -- gating reason if not fired
    features     TEXT,                  -- JSON
    created_at   TEXT DEFAULT (datetime('now'))
);

-- One row per broker fill (entry, exit, partial). Carries the execution
-- microstructure (slippage, latency, negotiation phase).
CREATE TABLE IF NOT EXISTS model_fills (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id          TEXT    NOT NULL,
    fill_type         TEXT    NOT NULL,   -- 'entry' | 'exit' | 'partial'
    timestamp         TEXT    NOT NULL,
    broker            TEXT,
    order_id          TEXT,
    side              TEXT,
    qty               INTEGER,
    price             REAL,
    bid_at_fill       REAL,
    ask_at_fill       REAL,
    mid_at_fill       REAL,
    bsm_fv_at_fill    REAL,
    slippage_vs_mid   REAL,
    slippage_vs_fv    REAL,
    latency_ms        REAL,
    phase             TEXT,
    steps             INTEGER,
    urgency           TEXT
    -- FK (model_trades.trade_id) declared but NOT enforced.
);

-- Per-day, per-model rollup. Lightweight cache for dashboards and the
-- training-data pipeline; rebuildable from `model_trades`.
CREATE TABLE IF NOT EXISTS model_datasets (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    date                 TEXT    NOT NULL,
    model                TEXT    NOT NULL,
    trades_taken         INTEGER DEFAULT 0,
    wins                 INTEGER DEFAULT 0,
    losses               INTEGER DEFAULT 0,
    total_pnl            REAL DEFAULT 0,
    avg_entry_slippage   REAL,
    avg_exit_slippage    REAL,
    avg_fill_latency_ms  REAL,
    avg_spread_pct       REAL,
    market_regime        TEXT,
    gap_pct              REAL,
    session_volume       REAL,
    features             TEXT,            -- JSON
    created_at           TEXT DEFAULT (datetime('now')),
    UNIQUE(date, model)
);

-- Capital movements per model (allocator deposits, withdrawals, vault
-- transfers). Append-only running balance.
CREATE TABLE IF NOT EXISTS capital_injections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp       TEXT    NOT NULL,
    model           TEXT    NOT NULL,
    amount          REAL    NOT NULL,    -- signed: + injection, - withdrawal
    balance_before  REAL    NOT NULL,
    balance_after   REAL    NOT NULL,
    reason          TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_trades_model   ON model_trades(model);
CREATE INDEX IF NOT EXISTS idx_trades_date    ON model_trades(date);
CREATE INDEX IF NOT EXISTS idx_ticks_trade    ON model_ticks(trade_id);
CREATE INDEX IF NOT EXISTS idx_signals_model  ON model_signals(model, timestamp);
CREATE INDEX IF NOT EXISTS idx_fills_trade    ON model_fills(trade_id);
CREATE INDEX IF NOT EXISTS idx_datasets_date  ON model_datasets(date, model);
CREATE INDEX IF NOT EXISTS idx_inj_model      ON capital_injections(model, timestamp);


-- ============================================================================
-- oms_{mode}.db
-- ============================================================================

-- One row per logical order. State transitions are persisted on every
-- change so a crash can rebuild active orders from disk (combined with
-- the broker's open-orders query for live-side reconciliation).
--
-- Lifecycle states (string enum): NEW, SUBMITTED, ACKED, PARTIALLY_FILLED,
-- FILLED, CANCELLED, REJECTED, TIMED_OUT.
CREATE TABLE IF NOT EXISTS orders (
    order_id         TEXT PRIMARY KEY,
    ibkr_order_id    INTEGER,
    owner            TEXT    NOT NULL,    -- subsystem that emitted the order
    intent           TEXT    NOT NULL,    -- ENTRY | EXIT | CANCEL | DISASTER_STOP
    trade_id         TEXT    NOT NULL,
    parent_order_id  TEXT,                -- for child orders (e.g. exit attached to entry)
    osi_symbol       TEXT    NOT NULL,
    side             TEXT    NOT NULL,    -- BUY | SELL
    order_type       TEXT    NOT NULL,    -- LMT | MKT | STP | ...
    qty              INTEGER NOT NULL,
    limit_price      REAL,
    stop_price       REAL,
    state            TEXT    NOT NULL,
    filled_qty       INTEGER NOT NULL DEFAULT 0,
    avg_fill_price   REAL,
    error            TEXT,

    -- Wall-clock timestamps (float epoch seconds).
    created_at       REAL NOT NULL,
    submitted_at     REAL,
    acked_at         REAL,
    first_fill_at    REAL,
    terminal_at      REAL,
    updated_at       REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_owner_state ON orders(owner, state);
CREATE INDEX IF NOT EXISTS idx_orders_trade_id    ON orders(trade_id);
CREATE INDEX IF NOT EXISTS idx_orders_ibkr_id     ON orders(ibkr_order_id);
CREATE INDEX IF NOT EXISTS idx_orders_owner_date  ON orders(owner, created_at);


-- ============================================================================
-- order_audit_{mode}.db
-- ============================================================================

-- Independent audit trail written by the stuck-order watchdog. Crosses
-- the entire intent → placement → terminal lifecycle and is the source
-- of truth for "is anything wedged in the broker?" alerts.
CREATE TABLE IF NOT EXISTS order_audit (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_ts_ns        INTEGER NOT NULL,
    intent_ts_iso       TEXT    NOT NULL,
    owner               TEXT    NOT NULL,
    intent              TEXT    NOT NULL,   -- ENTRY | EXIT | CANCEL | DISASTER_STOP
    side                TEXT    NOT NULL,   -- BUY | SELL
    osi_symbol          TEXT    NOT NULL,
    qty_intended        INTEGER NOT NULL,
    limit_price         REAL,
    trade_id            TEXT,

    placed_ts_iso       TEXT,
    ibkr_order_id       INTEGER,
    ibkr_perm_id        INTEGER,

    last_status         TEXT,
    last_status_ts_iso  TEXT,
    filled_qty          INTEGER NOT NULL DEFAULT 0,
    avg_fill_price      REAL,
    error               TEXT,

    terminal_ts_iso     TEXT,
    final_state         TEXT
);

CREATE INDEX IF NOT EXISTS idx_order_audit_terminal      ON order_audit(final_state);
CREATE INDEX IF NOT EXISTS idx_order_audit_ibkr_order_id ON order_audit(ibkr_order_id);
CREATE INDEX IF NOT EXISTS idx_order_audit_owner         ON order_audit(owner);


-- ============================================================================
-- positions_{mode}.db
-- ============================================================================

-- The position registry — the engine's view of "what do we currently
-- hold?" Used for crash recovery, reconciliation against the broker,
-- and the EOD watchdog. A unique partial index enforces "at most one
-- open position per (broker, osi_symbol)".
CREATE TABLE IF NOT EXISTS positions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    broker       TEXT    NOT NULL,
    osi_symbol   TEXT    NOT NULL,
    owner        TEXT    NOT NULL,    -- which model owns this position
    trade_id     TEXT    NOT NULL,
    qty          INTEGER NOT NULL,
    avg_price    REAL    NOT NULL,
    opened_at    TEXT    NOT NULL,
    closed_at    TEXT,
    last_update  TEXT    NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS positions_open_uniq
    ON positions(broker, osi_symbol) WHERE closed_at IS NULL;

CREATE INDEX IF NOT EXISTS positions_owner_idx
    ON positions(owner, closed_at);


-- ============================================================================
-- shadow_{mode}.db
-- ============================================================================

-- Research-only shadow ledger. Records what a candidate strategy WOULD
-- have done, without sending any orders. Used for paper-replay of
-- alternate exit logic, threshold sweeps, etc. Not part of the
-- production trading path.
CREATE TABLE IF NOT EXISTS shadow_trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_time     TEXT    NOT NULL,
    direction       TEXT    NOT NULL,
    score           REAL,
    tsla_at_entry   REAL,
    osi             TEXT    NOT NULL,
    entry_ask       REAL    NOT NULL,
    entry_bid       REAL,
    exit_time       TEXT,
    exit_bid        REAL,
    exit_ask        REAL,
    minutes_held    REAL,
    mfe_pct         REAL DEFAULT 0,
    mae_pct         REAL DEFAULT 0,
    pnl_pct         REAL,
    exit_reason     TEXT,
    status          TEXT    NOT NULL DEFAULT 'open'
);

CREATE INDEX IF NOT EXISTS idx_shadow_signal_time ON shadow_trades(signal_time);
CREATE INDEX IF NOT EXISTS idx_shadow_status      ON shadow_trades(status);


-- ============================================================================
-- File-backed runtime state (NOT SQL — listed here for completeness)
-- ============================================================================
--
-- The engine also persists a few small pieces of state as JSON files in
-- `project003/runtime/`. They are not modelled as SQL tables because
-- their access pattern is "read whole, write whole":
--
--   halt_state.json        — { halted: bool, reason: str, ts: iso8601 }
--                            Re-applied at boot so a manual halt
--                            survives restart.
--
--   panic_state.json       — { latched: bool, ts: iso8601,
--                              incident_id: str }
--                            Panic latch; flipped by disaster-stop and
--                            cleared only by an operator.
--
--   mode_state.json        — { mode: 'paper'|'live', ts: iso8601 }
--                            The mode the engine is currently running in.
--
--   alerts.jsonl           — append-only structured alert log (one JSON
--                            object per line). Rotated at ~5 MB.
--                            Source of truth for the /alerts UI.
--
--   orphan_fills.jsonl     — fills the system received but could not
--                            attach to a known trade. Each line is one
--                            incident; reviewed by hand.
--
--   exit_engine_state_*.json — last-known exit engine cascade state
--                              (per mode), so the engine can resume
--                              mid-trade across a restart.
--
-- If/when these grow into structured query workloads, the natural
-- migration is:
--
--   CREATE TABLE halt_state (
--       id        INTEGER PRIMARY KEY CHECK (id = 1),   -- singleton
--       halted    INTEGER NOT NULL,
--       reason    TEXT,
--       updated_at TEXT NOT NULL
--   );
--
--   CREATE TABLE alerts (
--       id         INTEGER PRIMARY KEY AUTOINCREMENT,
--       ts         TEXT NOT NULL,
--       level      TEXT NOT NULL,    -- INFO | WARN | HIGH | CRIT
--       source     TEXT NOT NULL,
--       message    TEXT NOT NULL,
--       payload    TEXT              -- JSON
--   );
--
--   CREATE TABLE paper_daily_reset (
--       id           INTEGER PRIMARY KEY AUTOINCREMENT,
--       reset_date   TEXT NOT NULL UNIQUE,    -- YYYY-MM-DD ET
--       performed_at TEXT NOT NULL,
--       outcome      TEXT NOT NULL            -- 'complete' | 'deferred'
--   );
--
-- These stubs are intentionally left as comments — they are NOT created
-- by the runtime today.
-- ============================================================================
