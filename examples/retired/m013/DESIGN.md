# m013 — Transformer on raw event tape

**Status: 2026-05-23. Code-complete, awaiting raw L2 sync to finish and the
smoke test on one day before kicking off full-fold training.**

Primary candidate for **Objective 1** (multi-trade/day, short-term,
target 15-20% per trade on 0DTE). See `audit/m011/OBJ1_PLAN.md` for the
full objective spec; this doc covers m013's specific architecture.

## What problem this solves

00-series (m001-m006) ran XGBoost on **aggregated** book features
(means, stds, slopes over windows). 11 attempts, all AUC ≈ 0.50.
Conclusion: any directional signal at retail latency is NOT in the
aggregated tabular features. The hypothesis m013 tests:

> The signal lives in the **order** and **micro-timing** of events.
> Aggregation destroys both. A sequence model with attention can read
> the events in order and learn patterns like "sweep → 300ms gap → refill
> → market buy" that XGB structurally cannot encode.

If m013 also reports AUC ≈ 0.50, we have a definitive answer that the
mbp-10 event stream at retail latency carries no recoverable directional
alpha at any horizon — and we stop searching this dataset for direct
prediction edges. That outcome is informative; "we tried the right
architecture and it found nothing" is a clean kill.

## The IBKR-parity constraint — designed in, not bolted on

This is the single most important architectural choice. m002 produced
positive backtests then collapsed live because it was trained on features
IBKR doesn't deliver (the 6 of 12 features unavailable from
`reqMktDepth`). We will NOT repeat that failure.

The `ibkr_adapter.py` module is the single source of truth for what an
m013 event looks like. The same adapter shape is emitted by:

1. **Preprocessing** — `preprocess.py` reads Databento mbp-10 parquets and
   converts each event via `from_databento_row()` → normalized 9-column
   shape.
2. **Live inference** — production code will call
   `from_ibkr_dom_update()` / `from_ibkr_trade_tick()` from inside the
   `Ticker.updateEvent` callback in `project003/data/market_stream.py`.

The 9 columns (see `ibkr_adapter.py` docstring for full schema):

| Idx | Field            | Source                                            |
|-----|------------------|---------------------------------------------------|
| 0   | op_id            | Databento action → 4 categories (collapses to IBKR's insert/update/delete/trade) |
| 1   | side_id          | bid/ask                                           |
| 2   | depth            | level 0..19, or 20 for trade-sentinel             |
| 3   | aggressor_id     | quote-rule classification for trades              |
| 4   | price_rel_mid    | (price - mid) / intraday sigma                    |
| 5   | log_size_z       | log1p(size) z-scored intraday                     |
| 6   | log_dt_ms_z      | log1p(ms gap from prev event) z-scored intraday   |
| 7   | top5_bid_depth_z | sum top-5 bid sizes z-scored                      |
| 8   | top5_ask_depth_z | sum top-5 ask sizes z-scored                      |

Fields deliberately omitted (because IBKR doesn't provide them):
- per-level order count (`bid_ct_NN`, `ask_ct_NN`)
- modify-vs-new-after-cancel distinction
- cancel reason / fill flags
- exchange-specific routing info

## Architecture

Small encoder-only transformer, ~2-4M parameters (sized to comfortably
fit + train on the RTX 3060's 12 GB VRAM).

```
input        (B, T=200, 9)
  │
  ▼
EventEmbedding
  ├── op_id      → Embedding(4, 16)
  ├── side_id    → Embedding(3, 16)
  ├── depth      → Embedding(21, 16)
  └── aggressor  → Embedding(3, 16)              cat = 64 dims
  ├── 5 continuous fields → Linear(5 → 64)       cont = 64 dims
  └── concat → 128 dims per event token
  │
  ▼
TimeAwarePositionalEncoding (cumulative log_dt_z, not integer index)
  │
  ▼
prepend learned CLS token → (B, 201, 128)
  │
  ▼
TransformerEncoder × 3 layers
  pre-norm, 4 heads, ff_dim=256, gelu, dropout 0.1
  │
  ▼
LayerNorm → CLS hidden state → (B, 128)
  │
  ├── head_30s:  Linear(128, 1) → P(mid_up_30s)
  └── head_5min: Linear(128, 1) → P(mid_up_5min)
```

Total params: ~2.5M. Two heads share the encoder (multi-task
regularization). Training loss: sum of BCEWithLogits on both heads.

### Why CLS-token pooling, not mean-pool

Standard NLP pattern. The CLS token is a learnable position whose
hidden state aggregates the whole sequence via attention. Cleaner than
mean-pool for stochastic-window data (some windows have lots of trade
events, some have few; mean-pool dilutes the informative ones).

### Why time-aware positional encoding

A transformer's default positional encoding treats event 17 the same
whether it came 200 ms after event 16 or 5 s after. For order-book event
sequences, the timing IS the signal. We use sinusoidal encoding on the
cumulative `log_dt_z` instead of the integer index — events with a 200 ms
gap get encoded similarly across the dataset; events after a 5 s lull
get encoded differently. This is a small but principled choice; ablation
will tell us if it actually helps.

## Training methodology

### Walk-forward folds (in `configs/folds.json`)

| Fold | Train | Val (last month of train) | Test (OOS) |
|------|-------|---------------------------|------------|
| 1    | 2022-09 → 2023-12 | 2023-12 | 2024-H1 |
| 2    | 2022-09 → 2024-06 | 2024-06 | 2024-H2 |
| 3    | 2022-09 → 2024-12 | 2024-12 | 2025-H1 |
| 4    | 2022-09 → 2025-06 | 2025-06 | 2025-H2 |
| 5    | 2022-09 → 2025-12 | 2025-12 | 2026-H1 (Jan-May) |

**Purging:** training samples whose 5 min forward label window overlaps
with the test window are dropped (handled at preprocessing).
**Embargo:** 1 trading day between train end and test start.

### Training hyperparameters

```
optimizer    AdamW, lr=3e-4, weight_decay=1e-4
scheduler    CosineAnnealingLR over `epochs`
batch_size   256
epochs       10 (with early-stop patience=3 on avg val AUC)
grad_clip    1.0
loss         BCEWithLogits(z30, y30) + BCEWithLogits(z5, y5)
device       CUDA (RTX 3060 12 GB)
```

Per-fold training: 6-12 hours on the 3060 expected. Five folds ~32-60 h
total. Fits the OBJ1_PLAN 48 h budget.

### Decision threshold + trading rule

Per OBJ1_PLAN.md §2 trading rule (also implemented as `score` column in
the OOS predictions parquet):
```python
score = 0.4 * p_30s + 0.6 * p_5min - 0.5
```
Trade only if `|score| >= 0.20` (top-decile conviction; tune the threshold
per fold on the validation slice). Direction = `sign(score)`.

Exit rules (the asymmetric exits that make 15-20% / trade possible):
- −10 % premium stop
- +20 % first target → take 50 % off, trail rest
- +50 % second target → close
- 10 min time-stop
- Score sign-flip during hold with |score|>0.15 → exit

## What's in this directory

```
project003/models/series_01/m013/
├── __init__.py             # package marker + 1-paragraph summary
├── ibkr_adapter.py         # event-shape adapter (train/serve parity layer)
├── preprocess.py           # raw parquet → .npz training sequences
├── model.py                # M013Transformer + EventEmbedding + PE
├── train.py                # walk-forward training + OOS prediction dump
├── configs/folds.json      # date ranges per fold
└── DESIGN.md               # this file
```

Code not yet written (will be added once smoke test passes):
- `inference.py` — live-mode `LiveNormalizer` + IBKR stream → m013 events
- `backtest.py` — apply asymmetric exit rules to OOS predictions + EODHD fills
- `tests/` — unit tests for adapter, preprocessing window logic, model shapes

## Honesty checkpoints

These run at the end of training, before any deploy decision:

1. **Shuffle-label smoke test** (5 random seeds). Permute training labels;
   retrain; expect val AUC ≈ 0.50. If any seed shows positive expectancy
   → leakage in pipeline, abort.
2. **XGB head-to-head**: train XGBoost on the same 200-event windows with
   aggregated features over the window. Compare OOS AUC. m013 must beat
   XGB by ≥ 0.03 to justify the architecture; otherwise the sequence
   ordering didn't help and we revert to XGB-as-baseline (which already
   produced AUC 0.50 on this data).
3. **DSR + PBO**: deflated Sharpe corrected for # of variants searched;
   probability of backtest overfitting. Targets: DSR ≥ 1.0, PBO ≤ 30%.
4. **Realistic fill model**: pay ask on entry, hit bid on exit, real
   EODHD per-trade option pricing. Computed in backtest.py.
5. **Per-year stability**: positive Sharpe in ≥ 3 of 4 walk-forward years.

Pass on all 5 → paper-trade live for 30 trades → only then consider cash.

## Where things live (data + outputs)

On the home box (Linux Mint at 192.168.1.166):
- Raw mbp-10 parquets: `~/data2/raw_l2/tsla/mbp-10/`
- Preprocessed .npz sequences: `~/data/preprocessed/m013/fold{N}_{train|val|test}.npz`
- Model checkpoints + training logs + OOS predictions: `~/data/models/series_01/m013/fold{N}/`
- Code: `~/mostafaHasan/project003/models/series_01/m013/`

## How to run (once L2 sync is complete)

```bash
ssh xoh3b@192.168.1.166
source ~/mh_env/bin/activate
cd ~/mostafaHasan

# 1. preprocess each fold's data (one at a time, each takes ~30-60 min single-CPU
#    or use multiprocessing for parallelism)
for split in train val test; do
  for fold in 1 2 3 4 5; do
    python project003/models/series_01/m013/preprocess.py \
      --raw-dir ~/data2/raw_l2/tsla/mbp-10 \
      --out-dir ~/data/preprocessed/m013 \
      --fold fold${fold}_${split} \
      --fold-config project003/models/series_01/m013/configs/folds.json
  done
done

# 2. train each fold (use tmux so it survives disconnect)
for fold in 1 2 3 4 5; do
  tmux new -d -s m013_fold${fold} \
    "python project003/models/series_01/m013/train.py \
       --fold ${fold} \
       --data-dir ~/data/preprocessed/m013 \
       --out-dir ~/data/models/series_01/m013 \
       --epochs 10 --batch 256 2>&1 \
       | tee ~/data/logs/m013_fold${fold}.log"
done

# 3. monitor:
ssh xoh3b@192.168.1.166 'tail -f ~/data/logs/m013_fold1.log'

# (Run folds SEQUENTIALLY on a single GPU — five concurrent folds would OOM.)
```

## Honest prior on what m013 produces

Based on (a) the failure of 11 XGB attempts on this data and (b) modest
expectations from sequence-pattern alpha in the literature on liquid
single-name equities at retail latency:

| OOS AUC outcome | Probability | Verdict |
|------------------|-------------|---------|
| AUC ≤ 0.51 across all folds | 50% | Clean kill. Architecture wasn't the issue; signal isn't there. |
| AUC 0.51-0.54, marginal vs XGB | 30% | Sequence ordering helps a little but not enough. Calibrate down expectations, no live deploy. |
| AUC 0.54-0.58 with consistent XGB-beat | 15% | Real Obj-1 candidate. Run validation gauntlet, paper-trade. |
| AUC > 0.58 | 5% | Suspicious. Re-audit pipeline for leakage before celebrating. |

Either of the bottom two outcomes is genuinely informative. We are not
emotionally attached to any one of them.
