# Data — Access & Reference

How to access the project's data on S3: the datasets, their schemas, the
commands. Substitute `${S3_BUCKET}` with your own bucket name and
`${SYMBOL}` with your underlying ticker.

---

## 1. Where it lives

All data is in one S3 bucket:

```
s3://${S3_BUCKET}/
```

- **Region:** `us-east-1` (configure as needed)
- **Credentials:** AWS CLI must be configured (`~/.aws/credentials` +
  `~/.aws/config`). Verify: `aws s3 ls s3://${S3_BUCKET}/`

### Layout

```
s3://${S3_BUCKET}/
├── book_features_v3/        ~49 GB   processed order-book features (current)
├── raw_l2/${SYMBOL}/mbp-10/ ~103 GB  raw order book (Glacier cold storage)
└── data/
    ├── book_features_v2/    ~22 GB   processed features (older version)
    ├── book_features_labeled/        labeled variant of v2
    ├── stk_minute/                   per-minute stock indicators
    ├── l2_minute/                    per-minute L2 features
    └── (other subfolders: model weights, build logs)
```

---

## 2. The datasets

### 2a. `book_features_v3/` — processed order-book features (current)

| | |
|---|---|
| Path | `s3://${S3_BUCKET}/book_features_v3/` |
| Files | One parquet per trading day |
| Naming | `${SYMBOL}_book_YYYY-MM-DD.parquet` |
| Size | ~30–60 MB/day |
| Rows/day | ~150k–250k (one row per order-book event) |
| Columns | 54 (see §4a) |
| `timestamp` | real epoch SECONDS |
| Storage class | STANDARD — download directly, no restore needed |

### 2b. `raw_l2/${SYMBOL}/mbp-10/` — raw order book (cold storage)

The raw `mbp-10` order book — full 10-level depth
(price / size / order-count per level) plus the complete event tape
(every add / cancel / modify / trade). `book_features_v3` is derived
from this.

| | |
|---|---|
| Path | `s3://${S3_BUCKET}/raw_l2/${SYMBOL}/mbp-10/{YYYY}/` |
| Files | One parquet per trading day |
| Naming | `${SYMBOL}_l2_raw_YYYY-MM-DD.parquet` |
| Size | ~80–140 MB/day |
| Columns | mbp-10 schema (see §4b) |
| **Storage class** | **`DEEP_ARCHIVE` — must be RESTORED before download (§3b)** |

### 2c. `data/book_features_v2/` — processed features (older version)

Earlier version of the processed dataset. Same 54-column schema as v3.
Differences from v3:

| | v2 | v3 |
|---|---|---|
| Path | `data/book_features_v2/` | `book_features_v3/` |
| `timestamp` column | row counter (index) | real epoch seconds |
| Rows/day | ~5k (sparser sampling) | ~150k–250k (dense) |

v3 is the current dataset; v2 is kept for longer historical coverage.
`data/book_features_labeled/` is a labeled variant of v2.

### 2d. `data/stk_minute/` — per-minute stock data

Per-minute stock indicators.

| | |
|---|---|
| Path | `s3://${S3_BUCKET}/data/stk_minute/` |
| Naming | `YYYY-MM-DD.parquet` |
| Columns | 12 — `date`, `minute_of_day`, + 10 indicators (see §4c) |

### 2e. `data/l2_minute/` — per-minute L2 features

Per-minute aggregated L2 order-book features.

| | |
|---|---|
| Path | `s3://${S3_BUCKET}/data/l2_minute/` |
| Naming | `YYYY-MM-DD.parquet` |
| Columns | 56 — `date`, `minute_of_day`, + 18 L2 fields × {`_mean`,`_std`,`_last`} |

---

## 3. How to access

### 3a. Standard data — direct (v3, v2, stk_minute, l2_minute)

```bash
# list
aws s3 ls s3://${S3_BUCKET}/book_features_v3/

# download one day
aws s3 cp s3://${S3_BUCKET}/book_features_v3/${SYMBOL}_book_YYYY-MM-DD.parquet .

# download a whole dataset
aws s3 sync s3://${S3_BUCKET}/book_features_v3/ ./book_features_v3/
```

```python
import pandas as pd
df = pd.read_parquet("${SYMBOL}_book_YYYY-MM-DD.parquet")
```

### 3b. Raw mbp-10 — restore from Glacier first

Raw files are `DEEP_ARCHIVE`; a direct `cp` fails until restored.

```bash
# 1. issue a restore (per file). Standard tier ~ 12 h. Days = how long
#    the thawed copy stays downloadable.
aws s3api restore-object \
  --bucket ${S3_BUCKET} \
  --key raw_l2/${SYMBOL}/mbp-10/YYYY/${SYMBOL}_l2_raw_YYYY-MM-DD.parquet \
  --restore-request 'Days=6,GlacierJobParameters={Tier=Standard}'

# restore everything: list keys and xargs the requests
aws s3 ls s3://${S3_BUCKET}/raw_l2/${SYMBOL}/mbp-10/ --recursive \
  | awk '{print $NF}' | grep '\.parquet$' \
  | xargs -P 16 -I {} aws s3api restore-object \
      --bucket ${S3_BUCKET} --key {} \
      --restore-request 'Days=6,GlacierJobParameters={Tier=Standard}'

# 2. check status — ongoing-request="true" = still thawing,
#    ongoing-request="false" = ready
aws s3api head-object --bucket ${S3_BUCKET} \
  --key raw_l2/${SYMBOL}/mbp-10/YYYY/${SYMBOL}_l2_raw_YYYY-MM-DD.parquet --query Restore

# 3. once ready, download normally
aws s3 cp s3://${S3_BUCKET}/raw_l2/${SYMBOL}/mbp-10/YYYY/${SYMBOL}_l2_raw_YYYY-MM-DD.parquet .
```

- Restore tiers: **Standard ~ 12 h**, **Bulk ~ 48 h** (cheaper). Deep
  Archive has no expedited option.

---

## 4. Schemas

### 4a. `book_features_v3` / `book_features_v2` — 54 columns

`timestamp` (epoch seconds in v3; row counter in v2), `price` (underlying mid),
then 48 order-book features + 4 returns:

| Group | Columns |
|---|---|
| Imbalance (8) | imb_1, imb_3, imb_5, imb_10, imb_weighted_5, imb_weighted_10, imb_delta_5s, imb_delta_10s |
| Walls (6) | bid_wall_size, bid_wall_dist, ask_wall_size, ask_wall_dist, wall_imbalance, wall_count_ratio |
| Spread (4) | spread_bps, spread_vs_avg, spread_trend, spread_percentile |
| Depth velocity (4) | bid_depth_velocity, ask_depth_velocity, depth_accel, tick_pressure |
| Absorption (4) | bid_absorption, ask_absorption, net_absorption, absorption_intensity |
| Levels (6) | bid_levels, ask_levels, bid_level_density, ask_level_density, top_heaviness, book_depth_ratio |
| Order-count (6) | bid_orders_top1, ask_orders_top1, order_count_imb, avg_order_size_bid, avg_order_size_ask, order_concentration |
| Event-flow (6) | add_rate_bid, add_rate_ask, cancel_rate_bid, cancel_rate_ask, cancel_ratio, trade_aggressor_imb |
| Trade (4) | large_trade_ratio, trade_arrival_rate, trade_size_trend, trade_intensity |
| Returns (4) | ret_10s, ret_30s, ret_60s, ret_300s |

Note: the `ret_10s/30s/60s/300s` columns are stored as **forward-looking**
returns. If you use them as model inputs, recompute them as backward
returns first.

### 4b. `raw_l2` mbp-10 — market-by-price, 10 levels

Per-event rows. Columns:

- **Event:** `ts_event` (timestamp), `action` (`A`=add, `C`=cancel,
  `M`=modify, `T`=trade, `F`=fill, `R`=clear), `side` (`B`=bid, `A`=ask,
  `N`=none), `depth`, `price`, `size`, `flags`, `sequence`.
- **Book — 10 levels per side:** `bid_px_00..09`, `ask_px_00..09`,
  `bid_sz_00..09`, `ask_sz_00..09`, `bid_ct_00..09`, `ask_ct_00..09`
  (`_px`=price, `_sz`=size, `_ct`=order count at the level).

### 4c. `stk_minute` — 12 columns

`date`, `minute_of_day`, `stk_ret`, `stk_rv_5`, `stk_rv_15`, `stk_rv_30`,
`stk_ema_trend`, `stk_atr_14`, `stk_adx`, `stk_chop_idx`, `stk_vol_ratio`,
`stk_bb_width`.

---

## 5. What the data covers

The bucket holds equity market-by-price order-book data — full 10-level
depth + event tape and derived features. Coverage spans multiple years
of one underlying ticker. There is no options data, no other tickers,
and no fundamentals in the bucket by default.

## 6. Quick reference

| Need | Use |
|---|---|
| Order-book features, ready to use | `book_features_v3/` (direct download) |
| Raw 10-level book + full event tape | `raw_l2/${SYMBOL}/mbp-10/` (restore first, §3b) |
| Older history | `data/book_features_v2/` |
| Per-minute stock indicators | `data/stk_minute/` |
| Per-minute L2 features | `data/l2_minute/` |
