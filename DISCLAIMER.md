# DISCLAIMER

## TL;DR

This software is research. Do not trade real money with it.

If you skip the rest of this document, read these three sentences:

1. Every trading model in this repository was **retired** by the original maintainers because none of them showed a real, out-of-sample edge once leakage was removed and realistic spreads were applied.
2. The engine is published as an **engineering reference and cautionary tale**, not as a profitable strategy.
3. If you connect this code to a live brokerage account and lose money, that is **entirely your responsibility**.

---

## Full disclaimer

- This is open-source educational software released under **Apache License, Version 2.0**, "AS IS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied". See `LICENSE` for the full text.

- **Not investment advice.** Nothing in this repository — including source code, comments, READMEs, design documents, research notes, backtest artifacts, or commit messages — constitutes financial, legal, tax, accounting, or investment advice. Nothing here is an offer or solicitation to buy or sell any security, derivative, or other financial instrument.

- **All included models are RETIRED.** Every model checked into this repository was retired after the original maintainers found one or more fatal issues:
  - **Lookahead leakage** in `model001` and `model002` via a `ret_300s` feature that, due to a timestamp-unit bug in the feature pipeline, inadvertently encoded the next 300 seconds of returns into the "current" feature row. The headline "95% win rate" disappeared (collapsing to roughly 51%) once the leakage was removed.
  - **Insufficient out-of-sample edge** in `model007` (clean-room walk-forward XGB on TSLA 0DTE): every fold posted a profit factor below 1.0 and full drawdown to zero once real EODHD bid/ask spreads were applied. Includes `leakage_guard.py` and a shuffle-label smoke test that confirm the methodology is sound — the data simply does not contain the edge that was hoped for.
  - **AUC at chance** in `m013`, an encoder-only transformer (398K and 25M parameter variants) trained on the L2 event tape. Across folds the model scored 0.50–0.52 AUC — statistically indistinguishable from a coin flip.
  - **Negative Sharpe across all variants** in `model003`, a reversal prototype with floor and ceiling heads. Initially looked promising in cherry-picked windows; collapsed on apples-to-apples comparison against `model002` and on extended out-of-sample data.

- **Weights for leakage-tainted models have been removed from this distribution.** You will not find production weights for `model001` or `model002` in this repository. They were deliberately deleted so that nobody can accidentally — or intentionally — point this engine at a live brokerage account and start trading on a known-broken signal. Do **not** try to reconstruct or re-train them from the retained code as a shortcut to "production"; the retirement reasons are about the *signal*, not the *code*.

- **TSLA 0DTE options are extremely high-risk.** Zero-days-to-expiration options on a single underlying:
  - Have wide bid-ask spreads relative to premium, especially on out-of-the-money strikes.
  - Suffer accelerating theta decay throughout the trading day; an out-of-the-money 0DTE option is worth zero by the closing bell.
  - Can lose **100% of premium in minutes**, and routinely do.
  - Are particularly unforgiving of execution slippage, partial fills, stale quotes, and any latency between signal and order.
  - Are not suitable for most investors, and are explicitly flagged as high-risk by every major regulator and broker.

- **Past backtest performance does not predict future results.** This is a universal truth in quantitative finance, and it applies with extra force here because the models in this repository were *specifically* retired for failing to generalize out-of-sample. Treat every historical PnL number, win rate, profit factor, or Sharpe ratio mentioned in this codebase as a **point of methodological interest only** — not as a forward-looking estimate of returns.

- **Brokerage account requirements.** Running this engine end-to-end requires:
  - An **Interactive Brokers** account in good standing.
  - **Options trading permissions** at the level required for short and long single-leg 0DTE options on US equities (typically Level 2 or higher; check IBKR's current tiering).
  - A running instance of **TWS** or **IB Gateway** with API access enabled.
  - Sufficient buying power, margin headroom, and pattern-day-trader compliance for your jurisdiction and account size.

  The original maintainers tested **only against IBKR paper accounts**. The engine has never been validated against any other broker, and live-cash testing was paused before any retired model produced consistent live results.

- **No vendor data is included.** This repository does not ship:
  - Historical options aggregates (Polygon.io is the upstream source the engine was tested against).
  - L2 / MBO order book data (Databento is the upstream source).
  - Options chain bid/ask snapshots or corporate actions data (EODHD is the upstream source).
  - Any cached training-data exports or model weights derived from the above.

  To reproduce any research artifact, you must **independently obtain** the relevant vendor subscriptions and accept their terms of service. Vendor API keys, account credentials, and downloaded datasets are **never** to be committed to forks of this repository.

- **No cloud infrastructure is included.** The original deployment used AWS (S3 for training-data storage, EC2 for the live engine). Deployment scripts use placeholders such as `${EC2_IP}` and `<YOUR_EMAIL>`; you are responsible for configuring, securing, and paying for any infrastructure you stand up.

- **Contributors and maintainers are not responsible** for any losses, missed gains, account restrictions, margin calls, forced liquidations, regulatory inquiries, tax consequences, data-vendor billing disputes, infrastructure costs, or any other direct, indirect, incidental, consequential, special, exemplary, or punitive damages arising from or related to the use, misuse, or inability to use this software, in whole or in part, even if advised of the possibility of such damages.

- **You are solely responsible** for compliance with all laws, regulations, exchange rules, broker terms of service, and tax obligations in your jurisdiction. Algorithmic and options trading are regulated activities in many jurisdictions; you may need registrations, licenses, or disclosures that are entirely outside the scope of this repository.

- **By cloning, forking, building, running, or otherwise using this software, you accept all of the above risks and acknowledge that you have read and understood this disclaimer in full.**

---

## What is OK to use this for

This repository is genuinely useful for several things. We encourage:

- **Studying the engine architecture.** The `project003/` package contains a working FastAPI-based trading engine with:
  - A state-machine model base class (`models/base.py`) with EOD watchdog and allocator integration.
  - A central capital allocator with owner registration and sizing (`allocator/`).
  - An order management system (`oms/`) with stuck-order detection (`order_verifier/`).
  - A position registry with crash recovery (`positions/`).
  - A trade lifecycle module (`lifecycle/`) handling entry, cascade exits, close, and reconcile.
  - Periodic reconcile, broker stops, and EOD shutdown (`reliability.py`, `services/`).
  - A test harness with force-entry / force-exit and scenario runner (`test_harness/`).

- **Building your own strategies on the engine.** The `StrategyModel` base class is designed to be subclassed. `examples/retired/` contains worked examples of how to wire a model in. **Do not reuse the retired weights or features as the basis for live trading**; treat them strictly as integration examples.

- **Learning honest validation methodology.** See:
  - `examples/retired/model007/leakage_guard.py` — checks that no future-looking columns leak into the training set.
  - `examples/retired/model007/` shuffle-label smoke test — confirms the model drops to chance when labels are shuffled, which is the right behavior.
  - `examples/retired/m013/DESIGN.md` — an exemplary design document that states priors up front, defines honesty checkpoints, and explicitly addresses train/serve parity.

- **Understanding why several "promising" research artifacts didn't pan out.** See `LESSONS_LEARNED.md` for the full retrospective on lookahead leakage, train/serve skew, real-spread backtesting, and the difference between "looks profitable" and "is profitable".

- **Citing the repository in academic, educational, or journalistic work** about retail algorithmic trading, the failure modes of ML on financial time series, or open-source quant infrastructure.

---

## What is NOT OK

The following uses are explicitly **not** sanctioned by the maintainers, and may additionally violate laws or regulations in your jurisdiction:

- **Running the retired model weights against a live (cash) brokerage account.** The weights for leakage-tainted models have been removed precisely so this is harder to do by accident. Re-introducing them, or training new weights with the same broken feature pipeline, and pointing the engine at a real-money account, is a way to lose money quickly.

- **Treating any backtest claim in this repository as forward-looking.** Numbers in commit messages, READMEs, or research notes describe what happened in a specific historical experiment, often before a leakage bug was found. They are not return projections.

- **Removing, weakening, or hiding this disclaimer in a fork that is used for live trading**, redistributed to third parties, or presented as a productized trading system. The Apache-2.0 license requires that you preserve attribution and license notices; this disclaimer is part of the spirit of that requirement.

- **Marketing this software, or any derivative of it, as a profitable trading strategy, signal service, "AI trading bot", or similar.** It is not. The maintainers will publicly disavow any such claim.

- **Onboarding users to a paid product based on this code without independently verifying that your derivative actually has an edge**, and disclosing the retirement history of the upstream models to those users.

- **Committing vendor data, API keys, account credentials, or PII** to forks of this repository.

---

## Reporting concerns

If you discover that someone is using this repository in a way that violates this disclaimer — for example, marketing the retired models as a live trading product — you may open an issue on the upstream repository. The maintainers cannot police every fork, but will document known misuses for the benefit of other users.

If you find a **safety-relevant bug** in the engine itself (for example, an order-management bug that could cause unintended live orders, or a new lookahead-leakage vector in retained code), please report it as a security issue rather than a public bug, so that it can be addressed before being widely advertised.

---

## Final note

The maintainers spent a substantial amount of time, money, and energy on the research published here, and the honest result was: **no deployable edge**. Publishing this code is not an admission of failure; it is, hopefully, a useful data point for anyone else attempting similar work, and a piece of working engineering infrastructure that may save someone else months of plumbing.

Please use it in that spirit.
