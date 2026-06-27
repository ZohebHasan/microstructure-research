# Data Vendors and Terms of Service

This project integrates with several commercial data and execution vendors.
**No vendor data ships in this repository.** No quotes, trades, L2 books,
options chains, corporate actions, or derived datasets are included. To
reproduce any research artifact or run the engine live, you must
independently obtain the relevant subscriptions and agree to each
vendor's Terms of Service.

This document summarizes what each vendor is used for, how to subscribe,
which environment variables the engine reads, and the high-level ToS
constraints you should be aware of. It is **not** legal advice; always
read the vendor's own ToS.

---

## Interactive Brokers (IBKR)

**Used for:** live and paper execution, real-time market data, options
chains for order routing, account and position state.

**Subscribe:** open an account at <https://www.interactivebrokers.com/>.
Enable the market-data subscriptions you need (US equities, US options,
OPRA top-of-book or depth, etc.). Install TWS or IB Gateway and enable
the API on a local port.

**Engine env vars:**

```bash
IBKR_HOST=127.0.0.1
IBKR_PORT=7497              # 7497 paper TWS, 7496 live TWS, 4002/4001 gateway
IBKR_CLIENT_ID=<int>
TRADING_MODE=paper          # paper | cash — enforced at broker boundary
```

**ToS notes:**

- Market data is licensed to the account holder. Do not redistribute
  quotes, trades, or depth. Do not republish them in screenshots,
  datasets, or model training corpora that you share publicly.
- Paper accounts have separate market-data entitlements; some research
  flows require a funded live account even when running in paper mode.
- API usage is governed by IBKR's API license; rate limits apply.

---

## Polygon.io

**Used for:** historical options aggregates (minute and second bars),
historical trades and quotes for backtesting and label construction.

**Subscribe:** sign up at <https://polygon.io/>. The options aggregates
endpoints require a paid Options plan; full historical depth requires
the higher tiers.

**Engine env vars:**

```bash
POLYGON_API_KEY=<your_key>
POLYGON_BASE_URL=https://api.polygon.io   # default
```

**ToS notes:**

- Polygon data is licensed for internal use by the API-key holder.
- No redistribution of raw data. Derived features and models are
  generally allowed for internal research, but check the current ToS
  before publishing any artifact derived from Polygon data.
- Cache locally if you can — the engine and research tools assume a
  local Parquet cache so you are not re-pulling the same window.

---

## Databento

**Used for:** historical L2 order-book data (MBP-10 and full MBO) for
TSLA and related instruments. This is the primary source for the
microstructure feature pipeline and for any L2-based example model
(e.g., `examples/retired/m013/`).

**Subscribe:** sign up at <https://databento.com/>. L2 data is billed
per dataset and per record; budgets can move quickly. The engine and
research tools are designed to cache aggressively to avoid re-pulling.

**Engine env vars:**

```bash
DATABENTO_API_KEY=<your_key>
DATABENTO_DATASET=XNAS.ITCH        # or as appropriate for your venue
DATABENTO_CACHE_DIR=/path/to/cache
```

**ToS notes:**

- Databento data is licensed to the account holder. No redistribution
  of raw L2 records.
- Derived features (e.g., book-imbalance summaries, queue-position
  statistics) may be shared in aggregate form for research, but you
  should confirm with your current Databento contract before publishing
  anything beyond summary statistics.
- The repo does not include any Databento payload; if you reproduce a
  research artifact, the resulting Parquet files stay on your machine.

---

## EODHD (EOD Historical Data)

**Used for:** historical options chain bid/ask snapshots, corporate
actions (splits, dividends), and end-of-day reference data used in
backtests for realistic spread modeling.

**Subscribe:** sign up at <https://eodhd.com/>. Options bid/ask
historical depth requires the Options Data add-on.

**Engine env vars:**

```bash
EODHD_API_KEY=<your_key>
EODHD_BASE_URL=https://eodhd.com/api   # default
```

**ToS notes:**

- EODHD data is licensed per subscription tier.
- No redistribution of raw quotes or chains. Research notebooks that
  display EODHD-derived figures (e.g., PF curves under real spreads)
  are fine for internal use; check the current ToS before public
  publication of derived numbers.
- The real-spread backtests referenced in the research notes (see
  `LESSONS_LEARNED.md`) were generated using EODHD bid/ask. The repo
  does not include the underlying quotes — only the summary outputs
  and code that would regenerate them given your own subscription.

---

## AWS S3

**Used for:** training-data storage (raw vendor pulls, Parquet caches,
features, labels, model weights for in-house experiments).

**Subscribe:** create an AWS account at <https://aws.amazon.com/> and
provision an S3 bucket in your chosen region. Use IAM with least
privilege; do not use root credentials.

**Engine env vars:**

```bash
AWS_REGION=<your_region>
AWS_ACCESS_KEY_ID=<your_key>
AWS_SECRET_ACCESS_KEY=<your_secret>
S3_BUCKET=<your_bucket>
S3_PREFIX=microstructure-research/
```

**ToS notes:**

- AWS S3 is bound by AWS's standard ToS. You are responsible for any
  vendor data you upload — re-uploading IBKR / Polygon / Databento /
  EODHD raw data to S3 does not change the redistribution constraints
  attached to that data.
- Encrypt at rest (SSE-S3 or SSE-KMS) and restrict bucket access. Do
  not make buckets public.

---

## Reproducibility expectations

If you want to reproduce any number or artifact in this repository:

1. Subscribe to the relevant vendors above and accept their ToS.
2. Populate the env vars in a local `.env` (never committed).
3. Run the relevant fetch / cache scripts under `scripts/` or the
   model-specific tooling under `examples/retired/<model>/`.
4. Cache vendor pulls locally (or in your own S3) so you are not
   re-pulling — most research scripts assume a cache exists.

If a script appears to expect data that is not present, the script
itself documents how to fetch it. The maintainers cannot share vendor
data on request.

## What you cannot do with this repo

- You cannot trade with it out of the box — there is no production
  strategy. The manual desk is operator-only.
- You cannot reproduce results without your own vendor subscriptions.
- You cannot redistribute vendor data through this repo, a fork, or
  any derivative.

If in doubt about a specific ToS question, contact the vendor directly.
