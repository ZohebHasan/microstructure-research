# microstructure-research

> Production-grade TSLA options trading engine + multi-year L2 research
> harness, built from a retail (IBKR + AWS us-east-1) execution path.
> Honest findings on where retail microstructure edge dies.

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/tests-passing-brightgreen)](tests/)
[![Version](https://img.shields.io/badge/version-0.1.0-informational)](CHANGELOG.md)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)

> **Read [DISCLAIMER.md](DISCLAIMER.md) before running anything.**

---

## What this is

A working, production-shaped intraday options trading engine for TSLA on
Interactive Brokers, plus the validation harness and microstructure research
notebooks that were used to decide what — if anything — to trade through it.
The codebase is the durable artifact. The research models are the
experimental output that informs what survives realistic retail execution.

The engine (`project003/`) is a FastAPI process that owns the full lifecycle
of an options trade end-to-end: market-data subscription (L1 + L2 via IBKR
TWS API), microstructure feature trackers (OFI, microprice, VPIN, Kyle's
lambda, VWAP, ATR, Donchian, Hurst, Bollinger, trade-sign autocorrelation,
multi-level book slope), a central `CapitalAllocator` that brokers BP across
strategy owners, a `StrategyModel` base class with an explicit state machine
(`CLOSED → INTENT → OPEN → PENDING_SELL → CLOSED`), an OMS with single-flight
async exits, a SQLite-backed position registry with crash-recovery boot
reconstruction, a periodic reconcile thread, an EOD watchdog, halt switches
on every owner, a circuit breaker on the broker call path, a paper ↔ cash
mode-swap orchestrator that does not restart the process, and a test
harness that drives the whole thing over HTTP with ~20 pre-built fault and
safety scenarios.

The research side ships a leakage-aware validation harness — `leakage_guard`,
shuffle-label sentinel, purged k-fold walk-forward with embargo — plus the
training code and clean-room reproductions for three example models. We
caught our own lookahead leak with this harness (model002, `ret_300s`); the
clean rebuild is documented honestly. Multi-year clean Databento L2
(~3.7 years TSLA, MBO → MBP-1 normalized) sits behind the research notebooks;
the data itself is not redistributable but the loaders and feature pipelines
are.

The honest result on the research question — *is there a tradeable
microstructure edge in TSLA 0DTE options from a retail execution path?* — is
that **edge exists at our resolution but is below the bid/ask + latency wall
at retail costs**. Model007 (clean-room walk-forward XGB, 5 folds × 4 exit
variants) shows AUC 0.51-0.54 persistent across folds — small but a real
lift above null. PF > 1 at MID prices on some folds. PF < 1 on every fold
once realistic EODHD bid/ask spreads are applied. m013 (encoder-only
transformer, 398K → 25M params) plateaus at 0.50-0.52 AUC — null at
architectural ceiling. The spread eats the edge. That conclusion is
useful; the engineering scaffolding that produced it is the part that
generalizes.

## What this is NOT

This is **not a profitable strategy.** All research models in this repo are
retired with documented postmortems. See [LESSONS_LEARNED.md](LESSONS_LEARNED.md)
for the specific failure modes (lookahead leakage in feature pipelines,
train/serve skew between offline and live trackers, optimistic fill models
that under-modeled spread and queue position, flat-IV pricing artifacts
inflating reported Sharpe). Do not point this at a live brokerage account
expecting it to print money. It will not.

---

## Engine architecture (the part that survives)

The engine is one FastAPI process. Startup wires the broker, the L1/L2
data streams, the allocator, the OMS, the position registry, the reconcile
thread, and the manual desk. Strategy models are registered as owners on
the allocator and instantiated against the live data streams.

```
                              FastAPI (project003/app.py)
                                       │
                ┌──────────────────────┼─────────────────────┐
                │                      │                     │
        routes/manual.py        routes/system.py        routes/accounting.py
       (force_entry / exit)    (halt · mode swap)        (P&L · positions)
                │                      │                     │
                └────────────┬─────────┴─────────┬───────────┘
                             ▼                   ▼
                ┌─────────────────────┐  ┌────────────────────┐
                │  StrategyModel      │  │  services/         │
                │  (models/base.py)   │  │  reliability.py    │
                │  state machine      │  │  reconcile thread  │
                │  CLOSED→INTENT→OPEN │  │  EOD watchdog      │
                │  →PENDING_SELL→...  │  │  halt registry     │
                └─────────┬───────────┘  └─────────┬──────────┘
                          │                        │
        ┌─────────────────┼──────────────┬─────────┴─────────┐
        ▼                 ▼              ▼                   ▼
 ┌─────────────┐  ┌──────────────┐ ┌──────────────┐ ┌────────────────┐
 │ allocator/  │  │ oms/         │ │ positions/   │ │ lifecycle/     │
 │ Capital-    │  │ single-flight│ │ SQLite       │ │ intent → arm   │
 │ Allocator   │  │ async exits  │ │ registry +   │ │ → submit →     │
 │ owner regs  │  │ idempotency  │ │ crash-       │ │ fill → close   │
 │ sizing      │  │ status poll  │ │ recovery     │ │ → reconcile    │
 └─────────────┘  └──────┬───────┘ └──────────────┘ └────────────────┘
                         ▼
                ┌─────────────────────────────────────────────┐
                │ broker/  (ib_insync wrapper)                │
                │  ib_client · contracts · option_orders      │
                │  negotiation (limit-chase → market fallback)│
                │  circuit_breaker (3 fails → 30s open)       │
                │  paper ↔ cash swap orchestrator             │
                └─────────────────┬───────────────────────────┘
                                  ▼
                         IBKR TWS / IB Gateway
                                  ▲
                                  │ L1 + L2 ticks
                ┌─────────────────┴───────────────────────────┐
                │ data/                                       │
                │  market_stream (L1 · trades · greeks)       │
                │  l2_stream     (10-deep MBP, updateMktDepth)│
                │  microstructure trackers:                   │
                │   OFI · microprice · VPIN · Kyle's lambda   │
                │   VWAP · ATR · Bollinger · Donchian · Hurst │
                │   trade-sign autocorr · multi-level slope   │
                │   aggressor · spread · realized vol         │
                └─────────────────────────────────────────────┘
```

### Components

**`project003/app.py`** — FastAPI process. Startup wires the manual desk
(`ManualModel`, `test_mode=True`, no auto-signals), the broker connection,
the L1/L2 streams, the allocator, the reconcile thread, the EOD watchdog,
and the WebSocket bus. Shutdown drains the OMS and persists registry state.

**`project003/models/base.py`** (~1.2K lines) — `StrategyModel` base class.
Explicit `ModelState` machine:

```
CLOSED ──intent──▶ INTENT ──fill──▶ OPEN ──exit──▶ PENDING_SELL ──ack──▶ CLOSED
   ▲                  │                                │
   └──reject/cancel───┘                                └──reconcile─▶ CLOSED
```

Every state transition is logged with `(owner, osi, prev_state, next_state,
reason)`. The class owns the allocator round-trip (request → reserve →
commit → release), a boot-time reconstruction path that reads the position
registry on startup and rehydrates in-memory state for any open positions,
and an EOD watchdog thread that flattens at the configured cutoff.

**`project003/models/manual/`** — Operator-only desk. `test_mode=True`
means the model never generates auto-signals; all entries and exits come
from the UI via HTTP. Used during the research period as the primary
trading surface.

**`project003/allocator/`** — `CapitalAllocator` with owner registration
(multi-model), per-owner sizing policy (`want_pct`, `min_pct`,
`contracts_cap`, `floor`), and a `session_budget` anchor that snapshots BP
at session open and divides across owners. Halt switches gate every owner;
a halt flip blocks new allocations without disturbing existing positions.

**`project003/oms/`** — Order management. Single-flight async exit job
per OSI (deduplication: a second exit request for the same OSI returns the
in-flight handle, not a new order). Idempotency keyed by
`(owner, osi, intent_id)`. Status polling reconciles broker-side order
states against the OMS's view. SQLite persistence (`oms/schema.sql`,
`oms/persistence.py`).

**`project003/broker/`** — IBKR wrapper over `ib_insync`. `ib_client.py`
manages the gateway connection, `clientId` reuse, and `reqId` tracking.
`negotiation.py` implements limit-chase: place at mid, walk the limit
toward NBBO over N steps, fall back to marketable limit if unfilled.
`circuit_breaker.py` (~74 lines): 3 consecutive failures opens the breaker
for 30 s; all broker calls short-circuit while open. `services.py`
contains the paper ↔ cash swap orchestrator that rebuilds the L2 stream
and algo engine against the target gateway port, snapshots BP, clears
volatile state — all without restarting the process.

**`project003/positions/`** — Position registry. SQLite-backed
(`registry.py`, ~300 lines). On every fill the registry is updated; on
process boot the registry is read and in-memory state for any open
positions is reconstructed before the engine accepts new signals. A
periodic reconcile thread compares IBKR-side positions against the
registry and surfaces divergence as an alert (not silent self-healing —
divergence means something is wrong).

**`project003/lifecycle/`** — Trade lifecycle wiring: `execution.py` is
the entry/exit dispatch, `pending_orders.py` tracks armed-but-unfilled
intents, `reconcile.py` is the periodic IBKR-vs-registry compare,
`broker_stops.py` and `position.py` handle the bracket / cascade exit
state, `trade_sessions.py` rolls per-session state at the open.

**`project003/data/market_stream.py` + `l2_stream.py`** — Callback buses
for L1 (top-of-book, trades, greeks) and L2 (10-deep MBP via
`reqMktDepth`). Microstructure trackers subscribed off the buses:
`ofi_calculator`, `microprice_tracker`, `vpin_calculator`,
`kyle_lambda_tracker`, `vwap_tracker`, `atr_tracker`, `bollinger_tracker`,
`donchian_tracker`, `hurst_tracker`, `trade_sign_autocorr_tracker`,
`aggressor_tracker`, `spread_tracker`, `book_slope_tracker`,
`multi_level_quote_tracker`, `realized_vol_tracker`, `pivot_tracker`,
`cross_asset_tracker` (ES/NQ futures feed for cross-asset features),
`fred_ingester` (macro). Each tracker is a small, single-purpose
streaming reducer.

**`project003/test_harness/`** — HTTP-driven test harness. Endpoints to
force-entry, force-exit, inject a synthetic mid, and run ~20 pre-built
scenarios: F1-F10 fault scenarios (broker disconnect mid-trade, gateway
hang, partial fill timeout, duplicate order ID, IBKR rejects, dropped L2
subscription, NBBO crossed) and S1-S10 safety scenarios (restart with
open position, EOD watchdog fires with open position, halt flip with
open position, m1+m2 same-OSI contention, exit-while-pending,
double-fill protection, allocator over-commit refusal).

**`project003/ui/`** — Manual desk web UI (`manual.html`, mobile layout,
`tsla_bar` ticker). WebSocket bus (`ws.py`, `ws_producers.py`) for live
position / P&L / halt / mode updates. Migrated from SSE to WebSocket for
backpressure handling.

### Crash-recovery flow

```
[ engine kill -9 mid-trade ]
            │
            ▼
[ broker still holds OPEN position; registry row is OPEN ]
            │
            ▼
[ engine restart ]
            │
            ▼
positions/registry.py reads OPEN rows
            │
            ▼
StrategyModel.boot_reconstruction(open_row):
   - rehydrate ModelState = OPEN
   - reattach cascade-exit ladder from registry payload
   - re-subscribe to OSI L1 + greeks
            │
            ▼
broker/services.py reconcile pass:
   - confirm IBKR has matching position (or alert divergence)
   - re-arm broker-side stop if needed
            │
            ▼
Engine resumes; cascade exit runs to completion or EOD watchdog flattens.
```

This path is exercised by scenario S2 in the test harness.

---

## Latency budget (why retail loses)

The execution path is end-to-end retail. We are not colocated, we do not
run direct exchange feeds, and we route through IBKR's smart router
(PFOF-adjacent). The latency wall:

| Hop                                | Latency        |
|------------------------------------|----------------|
| IBKR TWS API roundtrip             | ~50-200 ms     |
| TWS Gateway local docker hop       | ~5-10 ms       |
| AWS us-east-1 → IBKR (NY)          | ~3-8 ms        |
| NYC ↔ CHI (microwave, Spread)      | ~13 ms one-way |
| NYC ↔ CHI (fiber, Zayo/Verizon)    | ~17 ms one-way |
| NYC ↔ CHI fiber RTT                | ~30-35 ms      |
| L2 tick → strategy decision (us)   | < 25 ms        |
| **Retail E2E decision → fill**     | **~100-300 ms**|
| HFT colo decision → fill           | < 1 ms         |

Two consequences fall out of this:

1. Any signal whose half-life is < 50 ms is **structurally uncapturable**
   from retail. Most actionable L2 microstructure signal lives in that
   regime; that is precisely why colos exist.
2. CME-originated cross-asset signal (ES futures move predicting TSLA)
   adds at minimum one CHI → AWS-NY hop before our model sees the move.
   By the time we trade on it, the move has propagated through the SIP
   and into the NBBO.

See [docs/latency.md](docs/latency.md) for the full breakdown including
TWS API internal batching, `reqMktDepth` jitter measurements, and the
PFOF-adjacent fill behavior we observed in IBKR's smart router.

### Constraint map (helpful framing)

- **No DMA.** Routes through IBKR smart router.
- **No colo at NY4 / NJ2 / CH4.** AWS us-east-1 + residential.
- **No direct exchange feeds.** Polygon / Databento on a few-second lag.
- **Two-hop minimum** for any CME-originated signal.
- **0DTE bid/ask spreads** are 5-25 % of premium even at peak liquidity.

---

## Research findings (microstructure-aware)

Honest, sourced from the in-repo runs. Numbers are not invented to flatter.

| Model      | Type                            | Status   | OOS AUC      | Verdict                                                                                          |
|------------|---------------------------------|----------|--------------|--------------------------------------------------------------------------------------------------|
| model002   | XGB ensemble (15/30/60 m) + cascade exit | RETIRED  | ~0.50 (clean) | Reported 93.8 % WR was `ret_300s` lookahead leak; shuffle-label sentinel caught it. Clean WR ~51 %. Kept as engine-integration reference. |
| model007   | Clean-room walk-forward XGB     | RETIRED  | 0.51-0.54    | Persistent small lift across 5 folds × 4 exit variants. PF > 1 at MID on some folds; PF < 1 every fold once realistic EODHD bid/ask applied. The edge exists; the spread eats it. |
| m013       | Encoder-only transformer on L2 event tape (398K & 25M params) | RETIRED  | 0.50-0.52    | Null at architectural ceiling. Two parameter scales, same result. Consistent with retail-visible L2 lacking actionable signal at retail latency. |
| m011-1     | Morning-continuation voter ensemble | RETIRED | n/a | Reported Sharpe 2.73 was a flat-IV pricing artifact; replaced constant-IV exit model with empirical IV path → real Sharpe ≈ 0.35. |
| model003   | Rule-based reversals, 20 variants × 4 exit policies | RETIRED | n/a | Every variant negative Sharpe. TSLA 0DTE reversion is not structural. |

The pattern is consistent: at retail latency and retail execution cost,
the L2 microstructure features we examined produce **positive but small
AUC lift**, and the bid/ask wall eats it. That is a useful negative
result. See `examples/retired/*/MODEL_CARD.md` for per-model detail and
[docs/research-notes/](docs/research-notes/) for the in-progress and
post-hoc analysis.

---

## Validation harness (the methodology IS the IP)

The harness is small but rigorous. Every research model is required to
pass it before any backtest equity curve is taken seriously.

- **`leakage_guard.py`** — Static + runtime checks for forbidden joins
  between feature timestamps and label horizons. The `ret_300s`
  lookahead in model002 would have been caught by this guard had it
  existed when model002 was built; we wrote the guard *because* of
  that incident.
- **Shuffle-label sentinel** — Train an identical pipeline with labels
  shuffled. Real edge does not survive label shuffling; leakage does.
  Any model whose shuffled-label AUC clears 0.52 is failing the test —
  that is the signal informing you that your feature pipeline is
  cheating.
- **Purged k-fold walk-forward + embargo** — Standard López de Prado
  setup. Purge zone covers the label horizon; embargo prevents adjacent
  windows leaking the label distribution across the fold boundary.
- **Realistic fill model** — Backtests run on real EODHD bid/ask. The
  difference between MID-fill and bid/ask-fill PF is the single biggest
  number in this entire repo. Most "edges" live in that gap.

The model002 catch (a worked example of the harness doing its job) is
written up in detail at
[docs/research-notes/FINAL_VERDICT_m001_m002.md](docs/research-notes/FINAL_VERDICT_m001_m002.md).

---

## Quickstart

> The engine connects to a brokerage account. **Point it at a paper
> gateway.** The code does not stop you from pointing it at a live
> account; please do not, especially not before reading the runbook.

### Prerequisites

- Python 3.11+
- IBKR TWS or IB Gateway (paper account)
- Optional vendor accounts for the research side: Polygon.io, Databento,
  EODHD, AWS S3

### Install

```bash
git clone https://github.com/<your-org>/microstructure-research
cd microstructure-research

python -m venv .venv
source .venv/bin/activate

pip install -U pip
pip install -e ".[dev]"
```

### Run tests

```bash
pytest                            # 382 tests pass
```

### Run the engine (local, paper)

```bash
cp .env.example .env
# edit .env: IBKR host/port to paper gateway, MODE=paper
make serve                        # http://localhost:8000
```

Or via Docker:

```bash
docker compose up
```

Open `http://localhost:8000/manual` for the manual desk,
`/system` for halt / mode swap / health,
`/accounting` for positions and P&L.

Configuration is via `.env` (see `.env.example`).

---

## Project layout

```
microstructure-research/
├── project003/                <- the engine
│   ├── app.py                 <- FastAPI entrypoint
│   ├── config.py
│   ├── models/                <- StrategyModel + ManualModel
│   ├── broker/                <- IBKR + circuit breaker + paper↔cash swap
│   ├── allocator/             <- CapitalAllocator + sizing
│   ├── oms/                   <- single-flight async exits
│   ├── positions/             <- registry + crash-recovery
│   ├── lifecycle/             <- intent → fill → close → reconcile
│   ├── order_verifier/        <- stuck-order watchdog
│   ├── services/              <- reconcile, halt, EOD
│   ├── test_harness/          <- F1-F10 fault + S1-S10 safety scenarios
│   ├── data/                  <- market_stream, l2_stream, trackers
│   ├── routes/                <- FastAPI routers
│   └── ui/                    <- manual desk (templates + ws bus)
│
├── examples/retired/
│   ├── model002/              <- XGB cascade — leakage cautionary
│   ├── model007/              <- clean-room WFA + leakage_guard
│   └── m013/                  <- encoder transformer (null result)
│
├── docs/
│   ├── architecture/          <- engine internals deep dive
│   ├── latency.md             <- retail latency budget
│   ├── runbook/               <- operating in paper
│   ├── ops/
│   │   ├── DEPLOYMENT.md
│   │   └── SYSTEM.md
│   ├── testing.md
│   ├── data.md
│   └── research-notes/        <- in-progress + postmortem write-ups
│
├── tests/                     <- 382 tests
├── tools/                     <- scripts
└── deploy/                    <- helper scripts (placeholders only)
```

---

## Documentation

| Document | What's in it |
|---|---|
| [DISCLAIMER.md](DISCLAIMER.md) | Read first. |
| [LESSONS_LEARNED.md](LESSONS_LEARNED.md) | Leakage, train/serve skew, fill-model failure modes. |
| [docs/architecture/](docs/architecture/) | Engine internals: state machine, allocator, OMS, lifecycle, reconcile. |
| [docs/latency.md](docs/latency.md) | Retail E2E latency budget and constraint map. |
| [docs/runbook.md](docs/runbook.md) | Operating in paper mode, restarts, health checks. |
| [docs/ops/DEPLOYMENT.md](docs/ops/DEPLOYMENT.md) | Deployment notes (placeholders only — no real infra). |
| [docs/ops/SYSTEM.md](docs/ops/SYSTEM.md) | System page + observability. |
| [docs/testing.md](docs/testing.md) | Test harness + scenario index. |
| [docs/data.md](docs/data.md) | Vendor coupling, schemas, what is *not* redistributable. |
| [docs/research-notes/](docs/research-notes/) | Per-model write-ups + post-hoc analysis. |
| [examples/retired/*/MODEL_CARD.md](examples/retired/) | Per-model honest cards. |

### Vendor coupling

All paid services; nothing bundled. Reproducing the research end-to-end
requires your own accounts.

| Vendor                  | Used for                                              |
|-------------------------|-------------------------------------------------------|
| Interactive Brokers     | Execution + L1 quotes via TWS / IB Gateway            |
| Polygon.io              | Historical aggregates                                 |
| Databento               | Historical L2 (MBO / MBP-1) — the research dataset    |
| EODHD                   | Options chain bid/ask + corporate actions             |
| AWS S3                  | Training-data storage                                 |

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Two firm rules:

1. **No new "winning strategy" PRs without an out-of-sample, leakage-
   audited backtest** that clears the harness in `tools/` and the
   shuffle-label sentinel.
2. **No vendor data, credentials, or PII** in commits, issues, or PR
   descriptions. Use placeholders.

Areas where contributions are especially welcome: hardening the
reconcile semantics; queue-aware / latency-aware fill models;
additional leakage guards; documentation of failure modes we did not
encounter.

## Security

Trading bugs are security bugs. See [SECURITY.md](SECURITY.md) for the
responsible-disclosure process. "This strategy doesn't work" is not a
security vulnerability — that is documented and expected.

## License

Apache-2.0. See [LICENSE](LICENSE).
