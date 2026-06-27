# microstructure-research

> Open-source research engine for TSLA 0DTE microstructure modeling. No production-grade edge demonstrated; all included models have been retired with documented postmortems. Published as a research, engineering, and cautionary reference.

---

## STATUS

```
┌──────────────────────────────────────────────────────────────┐
│  status        : research preview                            │
│  models        : ALL RETIRED (no demonstrated OOS edge)      │
│  trading       : DO NOT TRADE — paper / sim use only         │
│  audience      : researchers, engineers, students            │
└──────────────────────────────────────────────────────────────┘
```

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![Status: Research](https://img.shields.io/badge/status-research%20preview-orange)](#status)
[![Models: Retired](https://img.shields.io/badge/models-retired-red)](#models)

---

## READ FIRST

Before reading any further, please read [**DISCLAIMER.md**](DISCLAIMER.md).

Short version: **nothing in this repository is investment advice, none of the models work, and the included infrastructure is published for educational purposes only.** Running this code against a live brokerage account is your responsibility and an excellent way to lose money.

---

## What this is

This repository is the post-hoc, sanitized publication of roughly a year of intra-day microstructure research on TSLA 0-DTE options. It contains:

1. A **working FastAPI trading engine** (`project003/`) with IBKR integration, a manual-desk UI, a capital allocator, an OMS, a position registry with crash recovery, an EOD watchdog, a reconcile loop, and a test harness. The engine was used in paper mode against IBKR's TWS / IB Gateway and the manual desk was the primary trading surface during the research period.
2. A small set of **retired ML models** under `examples/retired/`, each shipped as a frozen reference with the original `DESIGN.md`, training code, and an honest postmortem. Model weights that were tainted by lookahead leakage have been deleted; only clean-room artifacts (where they exist) are included.
3. **Documentation of what went wrong** — leakage incidents, train/serve skew, fill-model fraud, and the gap between backtest equity curves and out-of-sample reality.

The point of publication is not to share a strategy. The point is to share the *engineering scaffolding* around microstructure research (data pipeline, feature trackers, walk-forward harness, leakage guards, fill modeling, paper-trading loop) and a candid account of the ways such a project can go wrong.

## What this is NOT

This is **not a profitable trading system**. Every model included was retired. Specifically:

- `model002` (XGB ensemble + cascade exit) showed a "95% win rate" in backtests. That number was almost entirely driven by a `ret_300s` lookahead feature. The clean-room re-run came in around 51% WR — i.e., a coin flip.
- `model007` (clean-room walk-forward XGB on 0DTE) used a proper leakage guard and shuffle-label smoke test. Every fold had PF < 1 and -100% drawdown once real EODHD bid/ask spreads were applied. The "edge" disappeared at the spread.
- `m013` (encoder-only transformer on the L2 event tape, ~398K + 25M params) trained cleanly and produced 0.50-0.52 AUC across folds. That is chance.

If you came here looking for a working 0DTE bot, you will not find one. See [LESSONS_LEARNED.md](docs/LESSONS_LEARNED.md) for what we learned in the process of finding nothing.

---

## Architecture

High-level: a FastAPI application (`project003/app.py`) wraps a `StrategyModel` state machine (`project003/models/base.py`). Models subscribe to market data streams, request capital from an allocator, place orders through an OMS, and have their lifecycles managed by a reconcile / watchdog stack.

```
┌─────────────────────────────────────────────────────────────────┐
│                       FastAPI app (app.py)                       │
│  routes/ (manual · system · accounting · auth)                   │
└───────────────┬─────────────────────────────────┬───────────────┘
                │                                 │
        ┌───────▼────────┐               ┌────────▼────────┐
        │  manual desk   │               │ services/       │
        │  (ManualModel) │               │  reliability    │
        │  test_mode=True│               │  reconcile/halt │
        └───────┬────────┘               │  EOD watchdog   │
                │                        └────────┬────────┘
        ┌───────▼─────────────────────────────────▼────────┐
        │            StrategyModel (models/base.py)        │
        │  state machine · allocator hook · EOD watchdog   │
        └───┬─────────┬──────────┬─────────┬───────────┬───┘
            │         │          │         │           │
       ┌────▼───┐ ┌───▼────┐ ┌───▼────┐ ┌──▼─────┐ ┌───▼─────┐
       │allocator│ │  oms  │ │positions│ │lifecycle│ │order_   │
       │capital │ │       │ │ registry │ │ entry → │ │verifier │
       │sizing  │ │       │ │ + crash  │ │ cascade │ │ stuck-  │
       │        │ │       │ │ recovery │ │ exit    │ │ order WD│
       └────────┘ └───┬───┘ └──────────┘ └─────────┘ └─────────┘
                     │
              ┌──────▼───────┐
              │   broker/    │  IBKR (ib_insync) · contracts ·
              │              │  orders · negotiation · circuit
              │              │  breaker
              └──────┬───────┘
                     │
              ┌──────▼────────────────────────────────┐
              │              data/                    │
              │  market_stream · l2_stream            │
              │  microstructure feature trackers      │
              └───────────────────────────────────────┘
```

See [docs/architecture/](docs/architecture/) for the deep dive.

---

## Quickstart

> **Reminder:** the engine connects to a broker. By default, point it at a paper account. The code does not stop you from pointing it at a live account; please do not.

### Prerequisites

- Python 3.11+
- An IBKR TWS or IB Gateway instance (paper account strongly recommended)
- (Optional, for replaying historical data) accounts with Polygon.io, Databento, EODHD
- (Optional, for training data) an AWS S3 bucket

### Clone and install

```bash
git clone https://github.com/<YOUR_ORG>/microstructure-research.git
cd microstructure-research

python -m venv .venv
source .venv/bin/activate

pip install -U pip
pip install -r requirements.txt
pip install -e .
```

### Run tests

```bash
pytest -q
```

### Run the app (local, paper)

```bash
cp .env.example .env
# edit .env: set IBKR host/port to your paper gateway, set MODE=paper

uvicorn project003.app:app --host 127.0.0.1 --port 8000 --reload
```

Then open `http://127.0.0.1:8000/manual` for the manual desk, `/system` for the system page, and `/accounting` for the P&L view.

### Run with Docker Compose

```bash
docker compose up --build
```

The compose file expects an IBKR gateway reachable at the host/port configured in `.env`. See [docs/runbook/](docs/runbook/) for production-style deployment notes (and the [DEPLOYMENT.md](docs/ops/DEPLOYMENT.md) ops doc).

---

## Models

All models in this repository are retired. They are kept as reference implementations and case studies.

| Name | Status | Card | Honest verdict |
|---|---|---|---|
| `model002` | RETIRED | [card](examples/retired/model002/MODEL_CARD.md) | XGB ensemble + cascade exit. Backtested "95% WR" was `ret_300s` lookahead leakage; clean OOS ~51% WR. Weights deleted; code kept as cautionary example. |
| `model007` | RETIRED | [card](examples/retired/model007/MODEL_CARD.md) | Clean-room walk-forward XGB on 0DTE. 5 folds x 4 exit variants. Includes `leakage_guard.py` and shuffle-label smoke test. Every fold PF<1 / -100% DD once real EODHD bid/ask spreads applied. |
| `m013` | RETIRED | [card](examples/retired/m013/MODEL_CARD.md) | Encoder-only transformer on L2 event tape (~398K + 25M params). `DESIGN.md` is the strongest doc in the repo (prior, honesty checkpoints, train/serve parity). Result: 0.50-0.52 AUC across folds. Chance. |

Common patterns across the failures:

- **Lookahead leakage** in feature engineering (most painfully, future-window returns leaking into the entry feature set).
- **Train/serve skew** between the offline feature pipeline and the live microstructure trackers.
- **Optimistic fill models** that ignored or under-modeled bid/ask spread and queue position.
- **Walk-forward windows** chosen post-hoc to flatter the equity curve.

Each model card documents the specific failure mode for that model.

---

## Project structure

Top two levels only. See individual package READMEs (where present) for details.

```
microstructure-research/
├── README.md                   <- you are here
├── DISCLAIMER.md
├── LICENSE                     <- Apache-2.0
├── SECURITY.md
├── CONTRIBUTING.md
├── pyproject.toml
├── requirements.txt
├── docker-compose.yml
├── .env.example
│
├── project003/                 <- the engine
│   ├── app.py                  <- FastAPI entrypoint
│   ├── config.py
│   ├── models/                 <- StrategyModel + ManualModel
│   ├── broker/                 <- IBKR integration
│   ├── allocator/              <- capital allocator
│   ├── oms/                    <- order management
│   ├── positions/              <- position registry + crash recovery
│   ├── lifecycle/              <- entry → cascade exit → close → reconcile
│   ├── order_verifier/         <- stuck-order watchdog
│   ├── reliability.py
│   ├── services/               <- reconcile, halt, broker stops, EOD
│   ├── test_harness/           <- force-entry / force-exit / scenarios
│   ├── data/                   <- market_stream, l2_stream, feature trackers
│   ├── routes/                 <- FastAPI routers
│   ├── shared/                 <- regime engine, fair value, scoring
│   └── ui/                     <- templates + static
│
├── examples/
│   └── retired/
│       ├── model002/           <- XGB + cascade (weights removed)
│       ├── model007/           <- clean-room WFA + leakage_guard.py
│       └── m013/               <- encoder transformer
│
├── docs/
│   ├── architecture/
│   ├── runbook/
│   ├── ops/
│   │   ├── DEPLOYMENT.md
│   │   └── SYSTEM.md
│   └── LESSONS_LEARNED.md
│
├── tests/
└── deploy/                     <- helper scripts (placeholders only)
```

---

## Documentation

Start with the disclaimer and lessons learned. The architecture and runbook docs are for people who want to actually run the engine.

- [DISCLAIMER.md](DISCLAIMER.md) — read this first
- [docs/LESSONS_LEARNED.md](docs/LESSONS_LEARNED.md) — leakage, train/serve skew, fill-model failures, what we'd do differently
- [docs/architecture/](docs/architecture/) — engine internals: state machine, allocator, OMS, lifecycle, reconcile
- [docs/runbook/](docs/runbook/) — operating the engine in paper mode, restart procedures, health checks
- [docs/ops/DEPLOYMENT.md](docs/ops/DEPLOYMENT.md) — deployment notes (use placeholders like `${EC2_IP}`, `<YOUR_EMAIL>` in your own config)
- [docs/ops/SYSTEM.md](docs/ops/SYSTEM.md) — system page and observability
- [examples/retired/](examples/retired/) — per-model `DESIGN.md`, `MODEL_CARD.md`, and code

### Vendor coupling

The engine is wired to specific vendors. **No vendor data ships in this repo.** You will need your own accounts to reproduce anything end-to-end.

| Vendor | Used for |
|---|---|
| Interactive Brokers (IBKR) | Execution + live market data (TWS / IB Gateway) |
| Polygon.io | Historical options aggregates |
| Databento | Historical L2 market-by-order data |
| EODHD | Options chain bid/ask + corporate actions |
| AWS S3 | Training-data storage |

---

## Contributing

Contributions are welcome, with two important caveats:

1. **No new "winning strategy" PRs without an out-of-sample, leakage-audited backtest.** We have done this before; we know how it ends. See [docs/LESSONS_LEARNED.md](docs/LESSONS_LEARNED.md).
2. **No vendor data, credentials, or PII** in commits or issues. Use placeholders (`<YOUR_EMAIL>`, `${EC2_IP}`, etc.).

Areas where contributions are especially welcome:

- Hardening the engine (better reconcile semantics, more deterministic order lifecycle, more test coverage).
- More realistic fill models (queue-aware, spread-aware, latency-aware).
- Better leakage guards and train/serve parity checks.
- Documentation of additional failure modes that we did not encounter.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow, code style, and PR checklist.

---

## License

This project is licensed under the **Apache License 2.0**. See [LICENSE](LICENSE).

```
Copyright <YEAR> <COPYRIGHT HOLDER>

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0
```

---

## Security

If you discover a security vulnerability in this codebase, **please do not open a public issue.** See [SECURITY.md](SECURITY.md) for the responsible-disclosure process and contact.

Note that "this strategy doesn't work" is not a security vulnerability; that is documented and expected. Security reports should cover things like credential handling, request validation, the auth flow on the FastAPI routes, or any path that could put a user's brokerage account at risk.

---

## Final note

The honest summary of this project is: a competent engineering stack was built around a research question (is there a tradeable microstructure edge in TSLA 0DTE?), and the answer the research returned was *no, not on the features and timescales we tried*. Most of the "edges" we thought we'd found were leakage. The rest disappeared once we modeled real spreads.

Publishing the code is the most useful thing we can do with it now. If it saves one person a year of chasing a `ret_300s` leak, it has paid for itself.
