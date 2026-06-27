# Disclaimer

## TL;DR

This is research and engineering reference code. The included trading models
were retired with documented failure modes (see `LESSONS_LEARNED.md`). The
engine itself is production-grade. Use at your own risk; this is not
investment advice.

---

## Software disclaimer

Released under **Apache License, Version 2.0**, "AS IS, WITHOUT WARRANTIES OR
CONDITIONS OF ANY KIND, either express or implied". See `LICENSE` for the full
text.

The maintainers are not liable for losses, regulatory consequences,
infrastructure costs, vendor billing disputes, tax outcomes, or any other
direct, indirect, incidental, consequential, special, exemplary, or punitive
damages arising from your use of this software, even if advised of the
possibility of such damages.

You are solely responsible for compliance with all applicable laws, exchange
rules, broker terms of service, and tax obligations in your jurisdiction.
Algorithmic and options trading are regulated activities; registrations or
licenses may apply.

---

## Trading disclaimer

- **Not investment, financial, legal, or tax advice.** Nothing in this
  repository — source code, comments, READMEs, research notes, backtest
  artifacts, or commit messages — constitutes advice or a solicitation to
  trade any instrument.

- **TSLA 0DTE options carry substantial risk of total premium loss.**
  Bid/ask spreads routinely run 5–25% of premium at retail, theta decay is
  unforgiving, and 100% drawdown within minutes is normal behavior, not an
  edge case.

- **Past backtest performance does not predict future results.** This applies
  with extra force here: at retail latency (50–200ms IBKR API roundtrip,
  ~30–35ms NYC↔CHI fiber RTT) and PFOF-adjacent execution (50–100bp effective
  spread on 0DTE), the edge half-life we observed in retail-visible L2
  microstructure is structurally below capture threshold for the strategies
  tested. The bid/ask + latency wall decayed every measured edge before it
  could be captured. See `docs/latency.md`.

- **The leakage-tainted weights for `model001` and `model002` are not in this
  distribution.** They were curve-fit against a `ret_300s` lookahead leak
  (timestamp-unit bug) that we caught with our own shuffle-label sentinel. The
  93.8% backtest win rate collapsed to ~51% OOS once the leak was removed.
  Don't reconstruct them; the retirement reason is in the *signal*, not the
  *code*. See `LESSONS_LEARNED.md §1`.

- **Honest results across the program** (cite these; don't invent others):
  - `model002` (XGB on L2, 15/30/60m ensemble + cascade exit): leaked. Clean
    rebuild → WR ~51% OOS. Code retained as engine-integration reference.
  - `model007` (clean-room walk-forward XGB, 5 folds × 4 exit variants):
    persistent AUC 0.51–0.54 across folds — small but above null. PF > 1 on
    some folds at MID; PF < 1 on every fold at realistic EODHD bid/ask. The
    edge exists; the spread eats it.
  - `m013` (encoder-only transformer on L2 event tape, 398K → 25M params):
    per-fold AUC 0.50–0.52. Null at architectural ceiling — consistent with
    retail-visible microstructure lacking actionable signal at retail latency.
  - `m011-1` (morning continuation, voter ensemble): reported Sharpe 2.73 was
    a flat-IV pricing artifact. Real Sharpe ≈ 0.35.
  - `model003` (rule-based reversals, 20 variants × 4 exit policies): every
    variant negative Sharpe. TSLA 0DTE reversion isn't structural.

- **The engine connects to a brokerage (IBKR).** Misconfiguration can place
  real orders. Test in paper mode before EVER touching live. The mode toggle
  is intentionally explicit (`MODE=paper` in `.env`; see the runbook). The
  original maintainers validated end-to-end against IBKR paper only; no other
  broker is supported, and no retired model graduated to consistent live-cash
  trading.

- **No vendor data ships with this repository.** Polygon (aggregates),
  Databento (L2/MBO), and EODHD (options bid/ask + corporate actions) are
  separate paid subscriptions. AWS S3 backs training-data storage. Obtain
  these independently and accept their terms. Never commit API keys,
  credentials, or downloaded datasets to forks.

---

## What this code IS for

- **Studying engine architecture.** State machines (CLOSED → INTENT → OPEN →
  PENDING_SELL → CLOSED), `CapitalAllocator` with multi-owner registration and
  per-owner sizing policy, OMS with single-flight async exit jobs and
  limit-chase + market fallback, position registry (SQLite) with crash
  recovery and boot reconstruction, periodic reconcile against IBKR, broker
  circuit breaker, allocator-gated halt switches, paper↔cash mode-swap
  orchestrator, EOD watchdog, WebSocket bus for live UI.

- **Building clean-room strategies on the engine.** Subclass `StrategyModel`
  and wire through the allocator. Use `leakage_guard.py` from the start.
  `examples/retired/` contains worked integration examples — treat them as
  scaffolding, not as a signal source.

- **Understanding the latency + spread wall** retail microstructure research
  hits at IBKR-tier execution. The numbers in `docs/latency.md` are the most
  durable artifact in the repo.

- **Reproducing the validation methodology** — purged walk-forward + embargo,
  shuffle-label sentinel, train/serve skew checks. The methodology is the IP.

- **Citing the repository** in academic, educational, or journalistic work on
  retail algorithmic trading, ML failure modes on financial time series, or
  open-source quant infrastructure.

---

## What this code is NOT for

- **Running the retired weights against a live account.** The leakage-tainted
  weights were deliberately removed. Re-introducing them, or re-training on
  the same broken feature pipeline, and pointing the engine at real money is
  a way to lose money quickly.

- **Treating any included backtest claim as forward-looking.** Numbers in
  commits, READMEs, or notes describe what happened in a specific historical
  experiment, often before a bug was found. They are not return projections.

- **Marketing this software, or any derivative, as a profitable strategy,
  signal service, or "AI trading bot".** It is not, and the maintainers will
  publicly disavow any such claim.

- **Forks that strip this disclaimer for resale or live deployment.**
  Apache-2.0 requires preservation of attribution and license notices; this
  disclaimer is part of the spirit of that requirement. Onboarding paid users
  on top of this code without independently validating an edge — and
  disclosing the upstream retirement history — is not sanctioned.

- **Committing vendor data, API keys, account credentials, or PII** to forks.

---

## Reporting concerns

Trading bugs are security bugs. If you find an order-management defect that
could cause unintended live orders, a new lookahead vector in retained code,
or a paper/cash mode-toggle regression, report it via `SECURITY.md` rather
than as a public issue.

For non-safety misuse — for example, marketing the retired models as a live
product — open an issue on the upstream repository. The maintainers cannot
police every fork, but will document known misuses for the benefit of other
users.
