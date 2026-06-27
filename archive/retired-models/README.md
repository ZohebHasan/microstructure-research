# Retired Models — Postmortem Index

Quick reference for models that were taken out of the running.
Models with educational value as architecture references live in `examples/retired/`.
Models here are kept only for their postmortems — code/weights have been removed.

| Model | Retired | Reason | Postmortem |
|---|---|---|---|
| model001 | 2026-05-22 | ret_300s lookahead leak; clean OOS AUC ~0.50 | [model001/RETIRED.md](model001/RETIRED.md) |
| model003 | 2026-05-11 | 20 rule-based variants, all negative Sharpe | [model003/ARCHIVED.md](model003/ARCHIVED.md) |

## How these relate to `examples/retired/`

- `model001`'s `RETIRED.md` is the OG of the `ret_300s` discovery — see `LESSONS_LEARNED.md` §1
- `model003`'s `ARCHIVED.md` showed TSLA 0DTE doesn't reverse often enough for rule-based trades to be profitable

## Why not delete entirely?

The postmortems are the actual research output. Failure modes documented here saved months of work on the next iterations (m011, m012, m013).
