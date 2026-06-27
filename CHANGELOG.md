# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] — 2026-06-02 (repositioning)

### Changed

- `README.md` — repositioned as engineering showcase
- `DISCLAIMER.md` — tightened tone
- `LESSONS_LEARNED.md` — reframed as research record
- `examples/retired/model002/MODEL_CARD.md` — microstructure-aware verdict
- `examples/retired/model007/MODEL_CARD.md` — microstructure-aware verdict
- `examples/retired/m013/MODEL_CARD.md` — microstructure-aware verdict
- `docs/architecture.md` — beefed up to engineering showcase

### Added

- `docs/latency.md` — retail latency budget breakdown

## [0.1.0] — 2026-06-02

### Added

- Initial open-source release as a research preview.
- Manual trading desk (operator-only `StrategyModel` subclass) with a
  paper / cash mode toggle enforced at the broker boundary.
- Engine package (`project003/`) including:
  - FastAPI app with auth, manual desk, accounting, and system routes
  - IBKR broker integration (ib_insync wrapper, contracts, orders,
    negotiation, circuit breaker)
  - Capital allocator with owner registration and sizing
  - Order management, position registry with crash recovery, and trade
    lifecycle (entry → cascade exit → close → reconcile)
  - Stuck-order watchdog, periodic reconcile, halt, broker stops, EOD
    services
  - Market data, L2 stream, and microstructure feature trackers
  - Operator UI templates and static assets
  - Test harness (force-entry / force-exit, scenario runner)
- Three retired research example models under `examples/retired/`:
  - `model002/` — XGB ensemble + cascade exit. Leakage-tainted weights
    deleted; clean OOS ≈ 51% win rate (the original 95% WR was driven by
    `ret_300s` lookahead).
  - `model007/` — Clean-room walk-forward XGB on TSLA 0DTE. 5 folds ×
    4 exit variants. Ships with `leakage_guard.py` and a shuffle-label
    smoke test. Every fold is PF<1 with −100% DD once real EODHD bid/ask
    spreads are applied.
  - `m013/` — Encoder-only transformer on L2 event tape (398K and 25M
    parameter variants). `DESIGN.md` documents the stated prior, honesty
    checkpoints, and train/serve parity checks. Observed 0.50–0.52 AUC
    across folds — i.e., chance.
- Documentation set: architecture, deployment, runbook, testing, and data
  vendor disclosure (`DATA.md`).
- `LESSONS_LEARNED.md` narrative covering the leakage incidents,
  train/serve skew, and why every included model was retired.
- Community files: `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`.

### Known issues

- All included trading models are retired and ship without weights. The
  engine has no production strategy out of the box; the manual desk is
  the only supported execution path.
- Vendor data is not bundled. Users must independently subscribe to
  IBKR, Polygon, Databento, and EODHD (and provision AWS S3 storage) to
  reproduce any research or run live. See `DATA.md` for details.
- The operator UI is not hardened for public-internet exposure. Run it
  behind SSH tunneling or a VPN.
- IBKR market-data entitlements and Polygon / Databento / EODHD plan
  tiers materially affect what the engine can observe; mismatches will
  produce silent feature gaps rather than errors.
