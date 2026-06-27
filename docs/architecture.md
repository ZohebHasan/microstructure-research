# System Architecture

> **Template note.** Personal-infra specifics have been neutralized. Specific
> historical performance numbers (backtest WR, MC medians, P&L tables) are
> marked **[retired]** — they pertained to a now-archived model and are kept
> only as structural examples of the data shapes the system produces.

An end-to-end reference of the trading system — algorithm, models, structure.
For ops (SSH, deploys, credentials, troubleshooting) see `docs/deployment.md`.

---

## 1. TL;DR

A single-ticker, single-trade-per-day, 0DTE option system. It reads the L2
order book every update, scores two XGBoost models (one directional, one
magnitude), and only enters when both agree persistently across a short rolling
window. If it enters, it holds a 0DTE ATM option until a fixed force-close time
or a hard stop, whichever comes first.

| | |
|---|---|
| **Asset** | 0DTE options (ATM call for long, ATM put for short) |
| **Edge** | L2 microstructure → short-horizon direction + magnitude ensemble |
| **Entry window** | Narrow morning window (e.g. 9:45 - 10:04 AM ET) |
| **Max trades/day** | 1 (first qualifying signal wins) |
| **Exit** | Force close at fixed cutoff, -50% hard stop |
| **Sizing** | Fraction-of-cash, with a contract cap |
| **Status** | Reference design only — production model retired |

> **[retired]** All headline metrics for the archived production model
> (`model002 v2.0`) have been removed from this doc. Treat the design below as
> the architecture template, not as an endorsement of any specific numbers.

---

## 2. Repository structure

```
project003/
├── app.py                          # FastAPI server, streaming + REST endpoints
├── config.py                       # Global settings (capital, ports, etc.)
│
├── data/                           # Data acquisition (NO trading logic)
│   ├── market_stream.py            # Callback registry, shared state, bootstrap
│   ├── l2_stream.py                # IBKR L1/L2/option feed, tick-by-tick trades
│   └── options.py                  # Chain discovery, prev-close via IBKR
│
├── shared/                         # Pure computation (used by manual + all models)
│   ├── types.py                    # Dataclasses, enums, protocols
│   ├── book_features.py            # L2 feature vector extractor
│   ├── data_buffer.py              # Ring buffers, EMA, windowed sums
│   ├── regime.py                   # Numpy regime classifier
│   ├── pricing.py                  # Black-Scholes fair value engine
│   ├── option_selector.py          # ATM strike selection
│   └── scoring.py                  # Option candidate ranking
│
├── broker/                         # Execution + accounting
│   ├── services.py                 # Order placement, negotiation ladder
│   ├── strategy.py                 # Trading windows, PDT, 1-trade/day rule
│   └── accounting.py               # SQLite trade DB
│
├── manual/                         # Human-driven trading
│   └── exit_engine.py              # Continuous-floor trailing stop
│
├── models/
│   └── model002/                   # Algo model package
│       ├── config.py               # Thresholds
│       ├── algo_engine.py          # Ensemble orchestrator
│       ├── scheduler.py            # Background thread, session lifecycle
│       ├── entry_scanner.py        # Entry decision wrapper
│       ├── exit_tracker.py         # Force exit + hard stop
│       └── weights/                # XGBoost model files
│           ├── v1_direction.json
│           ├── mega_long_30m.json
│           └── mega_short_30m.json
│
├── ui/                             # Frontend assets
└── runtime/                        # State + SQLite DBs (gitignored)
```

### Import dependency chain (no circular imports)
```
config.py            ← no project003 imports
    ↓
data/*               ← config only
    ↓
shared/*             ← config + shared siblings
    ↓
broker/*             ← config + shared
    ↓
manual/*  models/*   ← config + shared + data
    ↓
app.py               ← everything (wiring layer)
```

---

## 3. Data flow (runtime)

```
IB Gateway (Docker, port 4002)
    │
    ├─ L1 quotes ────────→ market_stream._ibkr_stock_cb  ─┐
    ├─ L2 depth (20 lvl) → market_stream._ibkr_l2_cb     ─┤
    ├─ Tick-by-tick ─────→ market_stream._ibkr_trade_cb  ─┤  Callback registry
    └─ Option quotes ────→ market_stream._ibkr_option_cb ─┘
                                    │
                                    ▼
                    ┌─────────── Fanout ───────────┐
                    │          │         │         │
                    ▼          ▼         ▼         ▼
                Manual      Model001   Model002   L2 Health
              (exit engine) (retired)  (retired)  (monitor)
                                          │
                                          ▼
                              book_features.py (feature vec)
                                          │
                                          ▼
                              v1 XGBoost   mega_long XGBoost
                                          │
                                          ▼
                              Flex 3-of-7 ring buffer
                                          │
                                          ▼
                              Entry signal → broker/services.py
```

**Every broker event fans out to independent department callbacks** (manual,
model001, model002). Each callback is wrapped in `try/except` with
`traceback.print_exc()` so one department crashing never affects another.

---

## 4. Algo model — design pattern

### 4.1 Feature extraction

On every L2 update (`on_book_update`), `BookFeatureExtractor` computes a
fixed-dimensional feature vector from the top 10 levels:

| Group | Examples |
|-------|----------|
| Imbalance | Top-of-book, top-N, distance-weighted, short-window delta |
| Walls | Largest bid/ask within X bps, wall imbalance |
| Spread | Spread bps, vs trailing avg, trend slope, percentile |
| Velocity | Bid/ask depth rate-of-change, acceleration, tick pressure |
| Absorption | Hidden bid/ask buying, net absorption, intensity |
| Microstructure | Level count, density, top-heaviness, depth ratio |
| Order count | Orders per level, institutional vs retail detection |
| Event flow | Add/cancel rates, cancel ratio, trade aggressiveness |
| Trade flow | Large trade ratio, arrival rate, buy/sell imbalance |

These features are the **only inputs** to the models. No macro, no cross-asset,
no technical indicators — purely what the L2 book is telling you about what
participants are doing right now.

### 4.2 Two-model ensemble

**Model A — direction (v1)**
- XGBoost over book features + session/time features
- Label: short-horizon stock-return sign threshold
- Long signal: `P(up) >= P_LONG`
- Short signal: `P(up) <= P_SHORT`

**Model B — magnitude (mega)**
- Two XGBoost models (long + short), book features
- Label: absolute return crosses a magnitude threshold within a fixed horizon
- Long/short signals fire at separate `P` thresholds

Direction picks the side. Magnitude confirms there's enough move ahead to pay
for premium, spread, and commissions.

### 4.3 Ensemble rule: flex persistence

Rather than require every single L2 update to agree, the model requires
**K of the last N updates** to satisfy the ensemble condition. This rejects
isolated spikes and waits for genuine directional conviction that persists.

```
LONG fires when:
    (v1 P(up) >= P_LONG) AND (mega_long P >= P_MEGA)
    on K of the last N L2 rows

SHORT fires when:
    (v1 P(up) <= P_SHORT) AND (mega_short P >= P_MEGA)
    on K of the last N L2 rows
```

Longs win in ties.

### 4.4 Entry window

A narrow morning entry window is selected via strict walk-forward. Before the
window opens the book is too noisy; after it closes the edge decays.

Cap: **1 trade per day** (the first qualifying signal). `entry_fired=True`
locks the scheduler for the rest of the session.

### 4.5 Instrument selection

At entry:
- **Long** → nearest 0DTE ATM call (rounded strike)
- **Short** → nearest 0DTE ATM put (same)

The option chain is pre-subscribed at market open (a band of strikes around
spot, both calls and puts) and re-subscribes whenever spot moves significantly
from the anchor.

### 4.6 Exit rules

**Baseline deterministic exit** — no ML exit engine (tested, overfit,
dropped).
- **Time exit**: force close at a configured cutoff time
- **Hard stop**: -X% on option mid price
- Longer holds bled money. Shorter holds cut winners. Deterministic variants
  were tested in strict walk-forward — baseline was preferred.

### 4.7 Sizing

Kelly-proportional, 0DTE-aware:
```
n_contracts = min(floor(settled_cash * SIZE_PCT / option_cost), CONTRACT_CAP)
```
- `SIZE_PCT` chosen near Kelly optimum in stress tests
- `CONTRACT_CAP` set assuming sub-1% participation in daily 0DTE ATM volume
- Uses **settled** cash (T+1 options settlement); prevents over-leveraging
  with unsettled proceeds

---

## 5. Manual trading system (department 2)

Parallel to the algo, humans can manually execute trades via the `/`
dashboard. When you click BUY, the manual system handles exits using a
**continuous trailing floor**:

- Breakeven lock at +X%
- Profit lock retains a fraction of gain at +Y%
- Runner trailing retains a fraction of peak
- Hard stop at -Z%
- Force close at market close

Manual and algo operate on the **same broker account** but separate position
tracking (via `models/model002/runtime/` vs `runtime/active_trade.json`). They
cannot confuse each other's orders.

---

## 6. Performance (template / retired numbers)

> **[retired]** The original document published walk-forward, Monte Carlo,
> sizing sensitivity, and live-expectation tables for a specific model run.
> Those tables are removed. The structure below is what a future run should
> publish — fill in your own numbers.

### 6.1 Per-year walk-forward results — *template*

| Year | Segment | Trades | WR | Avg P&L | Raw ($) | Isolated MC median |
|------|---------|--------|-----|---------|---------|-------------------|
| YYYY | train   | —      | —   | —       | —       | — |
| YYYY | val (OOS)   | — | — | — | — | — |
| YYYY | test (OOS)  | — | — | — | — | — |
| YYYY | holdout (OOS) | — | — | — | — | — |

### 6.2 Full-path Monte Carlo — *template*

| Percentile | Value |
|------------|-------|
| p5         | — |
| p25        | — |
| median     | — |
| p75        | — |
| p95        | — |
| % losing money | — |

### 6.3 Sizing sensitivity — *template*

| Sizing | MC median | p5 | % losing |
|--------|-----------|----|---------| 
| 20%    | — | — | — |
| 25%    | — | — | — |
| 30%    | — | — | — |
| 35%    | — | — | — |

### 6.4 Realistic live expectations — *template*

Backtests assume co-located sub-10ms execution with mid + 0.25×range fills.
Real fills are usually 2-5% worse. Publish a sensitivity table here when you
have one.

---

## 7. What was tried and rejected (template log)

Research discipline: every "improvement" must survive strict walk-forward —
parameters chosen only on pre-OOS data, then tested on later windows as
independent out-of-sample segments. No full-data optimization.

| Approach | Status | Why |
|----------|--------|-----|
| Combined exit (horizon classifier + vol stop) | Rejected | Overfit to in-sample |
| Option-chain features as model inputs | Rejected | Daily constants leak date id; intra-day redundant with L2 |
| Many deterministic exit variants | Rejected | None beat simple force-close + hard stop in strict WF |
| Stricter ensemble thresholds | Rejected | Fewer trades, marginal WR gain, net negative |
| ML exit engine (dual-brain) | Rejected | 0DTE mean reversion defeats ML exits |
| Various filters (morning, daily direction, meta-entry, etc.) | Rejected | Filters can't improve ensemble WR on the same L2 info source |
| Multi-ticker expansion | Rejected (infra) | L2 historical backfill cost |

---

## 8. Intellectual property layout

### 8.1 What's in the repo
- **Model weights** (`project003/models/model002/weights/*.json`)
- **Feature extractor** (`project003/shared/book_features.py`)
- **Engine** (`project003/models/model002/algo_engine.py`)
- **Entry/exit rules** (`scheduler.py`, `exit_tracker.py`, `config.py`)
- **Training pipeline** (`tools/model002_walkforward_*.py`, `tools/train_model002.py`)

### 8.2 What's in S3 (not git)
- Raw L2 data
- Labeled book features by date (`book_features_labeled/...parquet`)
- Mega label caches (`mega_labels_*.pkl`)
- Intermediate training artifacts

To restore: `./tools/sync-data.sh pull`

### 8.3 What's not captured anywhere
- The research judgment that rejected overfit ML exits and locked a
  deterministic one
- The strict-WF discipline that prevented cherry-picking across many tested
  variants
- The order in which features and ideas were tried

No external dependencies on proprietary data sources (the broker provides L2
during live operation; training data is derivable from any L2 archive).

---

## 9. Key limitations (typical for this design)

1. **Single ticker** — by design. L2 backfill for other names is expensive.
2. **Narrow entry window** — if you miss it, you miss the day.
3. **Regime sensitivity** — bear / chop regimes compress the persistence edge.
4. **MC assumes iid trade ordering** — real autocorrelated drawdowns may
   exceed MC p5.
5. **Backtest fill assumption** — expect 30-50% drag in live operation.
6. **Edge decay** — monthly walk-forward retraining should be scheduled. If
   live WR drops below an absolute threshold over a trailing window, halt.

---

## 10. Kill switches (recommended before live capital)

1. **WR below threshold** over a trailing trade count → halt trading
2. **Cumulative drawdown** above a threshold → halt trading
3. **Underlying 0DTE daily volume collapse** → halt (microstructure change)

---

## 11. File ↔ responsibility map (for a new engineer)

| Question | Look here |
|----------|-----------|
| How is the entry signal computed? | `project003/models/model002/algo_engine.py` → `on_book_update` and `check_entry` |
| What features does the model see? | `project003/shared/book_features.py` (FEATURE_NAMES list) |
| When does the scheduler check for entry? | `project003/models/model002/scheduler.py` → `on_stock_tick` and `_check_entry` |
| Where are the thresholds set? | `project003/models/model002/config.py` |
| How does exit fire? | `project003/models/model002/exit_tracker.py` → `tick` |
| How is the option contract chosen? | `project003/shared/option_selector.py` and `app.py` scoring block |
| Where does broker data enter the system? | `project003/data/l2_stream.py` → callbacks registered in `market_stream.py` |
| How is the order sent? | `project003/broker/services.py` → `execute_entry` / `execute_exit` |
| Where are trades logged? | `project003/broker/accounting.py` → `TradeRecorder` (writes to `runtime/trade_log.db`) |
| How do I retrain? | `./tools/sync-data.sh pull`, then `python3 tools/train_model002.py` and `tools/model002_walkforward_audit.py` |

---

## 12. Operational state

> **[retired]** Specific paper-trading dates, lock dates, and "first live
> entry" notes from the original document have been removed. Track current
> state in your own change log or release notes.

The system isn't failing when it doesn't trade — it's working as designed.
Skips on choppy days are the most common outcome of a high-persistence
ensemble.

---

## 13. Next research cadence

Research is **locked between retrains**. Only retrain when one of:
- N consecutive days with no entry signal (book distribution shifted)
- Live WR below threshold over a trailing trade count
- Cumulative drawdown above threshold

Otherwise: leave the model alone. Every extra turn of the crank is a chance to
overfit.
