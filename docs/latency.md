# Latency budget

## Why this matters

Short-horizon microstructure edges decay in microseconds to seconds. The
half-life of an order-flow-imbalance (OFI) signal at top-of-book is, on most
lit US equity venues, well below the floor of any retail execution path. If
your edge has a shorter half-life than your decision-to-fill budget, you
cannot capture it — the price you saw when the signal fired is not the price
you will trade at by the time your order reaches a venue.

This document is the speed-story for the engine and research stack in this
repo. It walks the per-hop budget, names the structural floor, and explains
what that floor implies for the kinds of features we did (and did not) bother
testing.

## Reference: where edges decay

Approximate half-lives for common L2 / microstructure features, drawn from
the public literature (Cont, Kukanov & Stoikov on OFI; Stoikov on microprice;
Easley/López de Prado/O'Hara on VPIN; standard market-microstructure
references) and consistent with what we observed on Databento TSLA L2.

| Feature                          | Half-life          | Retail-reachable? |
| -------------------------------- | ------------------ | ----------------- |
| Cross-venue NBBO arb             | ~50-500 microsec   | No (HFT colo only) |
| Top-of-book OFI                  | ~10-200 millisec   | Marginal          |
| Microprice deviation from MID    | ~50-500 millisec   | Marginal          |
| Queue-position / cancel-burst    | ~100ms-1sec        | Marginal          |
| Iceberg / hidden-liquidity sig   | ~seconds-minutes   | Yes               |
| VWAP-snap reversion              | ~30sec-5min        | Yes (in principle)|
| Opening-range / gap-fill setups  | ~minutes-hours     | Yes               |
| Cross-asset (ES → TSLA) lead-lag | ~100ms-2sec        | Marginal (+CHI hop) |

"Marginal" means: capturable in theory at sub-100ms retail E2E, but routinely
eaten by the bid/ask spread on 0DTE options (5-25% of premium) or by PFOF-
adjacent routing on equities.

## Retail end-to-end budget

We walk each hop in order: market event happens, our process sees the L2
update, our model decides, our order leaves the broker, and a fill comes
back. The hops below are what we observed running this stack on AWS
us-east-1 against IBKR's TWS Gateway.

### 1. Data ingest (market → process)

- **IBKR API L1 quotes**: ~30-100ms publication latency vs SIP. IBKR
  intentionally throttles tick-by-tick to 250ms snapshots on most retail
  subscriptions; you only get true tick-by-tick on a handful of
  subscriptions (and even then it's gateway-batched).
- **IBKR API L2 (DOM)**: 5 levels deep on US equities for retail; we have
  never measured this below ~50ms wall-time vs Databento timestamps.
- **Polygon.io aggregates**: usable for research, ~seconds of lag end-to-end.
  Not viable for live decisioning at our resolution.
- **Databento MBP-10 historical**: our actual research dataset (3.7 years
  TSLA, 2022-09 → 2026-05). Tick-accurate timestamps from CTA / UTP feeds,
  but historical-only — we do not run live Databento.
- **Direct exchange feeds** (NASDAQ TotalView ITCH, NYSE Integrated, CTA/UTP
  direct): the only sub-millisecond data path. Not retail. Five to six
  figures of monthly cost per feed plus a colo footprint.

We are on the slow side of this hop by construction.

### 2. Compute (process → decision)

Once an L2 update lands in our process, our compute budget is what we
control. The engine is built to keep this dominated by network, not
arithmetic.

- L2 feature extraction (microprice, OFI at 5 levels, depth imbalance,
  queue-imbalance, signed volume, ToB churn rate): **sub-1ms** in our
  vectorised numpy path on a modern x86 core.
- XGB inference (model002-scale ensemble, three horizon heads + cascade
  meta): **sub-1ms** on CPU. Inference is small; the feature pipe dominates.
- Transformer inference (m013 v2, 25M params encoder-only on the L2 event
  tape): **~10-30ms** on a single GPU; **~100-200ms** on CPU. This is the
  one model class where compute is non-trivial.
- Total compute budget for the production ensemble (XGB-class):
  **sub-25ms tick-to-decision**. We hit this in the live engine.

Compute is not the bottleneck. The network is.

### 3. Decision → broker (process → IBKR API)

- Local TCP from our process to the TWS Gateway Docker container on the
  same host: **~5-10ms** including JSON / ib_insync marshalling.
- IBKR API `placeOrder` roundtrip (submit → server acknowledgement, not
  fill): **~50-200ms typical** on responsive sessions. Worse during the
  open and on volatile days when their gateway is queued.
- IBKR's smart router (`SMART` destination) then decides where to land the
  order. For 0DTE options on TSLA this often routes to a market maker
  (Citadel Securities, Susquehanna, Wolverine, Optiver) as a payment-for-
  order-flow (PFOF) or PFOF-adjacent internalization, not directly to a
  lit exchange. The MM has an NBBO price-improvement obligation but
  captures the residual spread.

This hop is the dominant component of the retail E2E budget.

### 4. Broker → venue

- IBKR colocates infrastructure at **NY4** (Equinix Secaucus) and **NJ2**
  (CyrusOne Wall, decommissioned 2024; IBKR migrated to Equinix NY5 /
  NY11 in that window). Their hop from gateway to lit venue is fast in
  absolute terms — sub-millisecond inside the cage.
- But the *upstream* hop — our AWS us-east-1 → IBKR's perimeter — is
  ~10-30ms over the public internet, and that's outside their colo
  optimisation. The IBKR API latency above already includes this hop.
- For routed lit-venue executions: IBKR → NASDAQ (Carteret), NYSE Arca
  (Mahwah, NJ via 10G fiber from Secaucus), CBOE EDGX (Secaucus),
  IEX (NJ2, includes the 350μs speed bump). All in-NJ, all fast from
  IBKR's perimeter.
- For PFOF-internalised executions: order crosses inside the MM's book.
  No venue hop. Fill is fast but the price came from the MM's curve.

### 5. NYC ↔ Chicago (cross-asset signals)

Any signal originating at CME requires a NYC ↔ CHI hop. ES, NQ, RTY,
crude, the entire futures complex sits at **CME Aurora** (Aurora IL, the
CME Group's Aurora Data Center).

- **Spread Networks microwave**: ~13ms one-way Aurora ↔ Carteret /
  Mahwah. Sub-leased to prop firms; not retail accessible.
- **McKay Brothers / Anova microwave**: similar order, ~13-14ms one-way.
- **Zayo / Verizon fiber backbone**: ~17ms one-way, ~33-35ms RTT.
- **Public-internet path AWS us-east-1 (Ashburn VA) → CME Aurora**:
  ~30-50ms RTT in our pings, route-dependent.

Our path for an ES-driven TSLA signal: ES tick lives at Aurora → we see
it at us-east-1 ~30-50ms later → model decides → order to IBKR perimeter
(NJ) ~10-30ms → IBKR places order on the TSLA option chain. We are
two hops down from the ES tape by the time our model evaluates.

## Total retail E2E

| Path                    | Decision-to-fill        |
| ----------------------- | ----------------------- |
| HFT colo (NY4 cage)     | <1ms                    |
| Prop, retail-tier colo  | 1-10ms                  |
| Best-case retail (us)   | ~100ms                  |
| Typical retail (us)     | ~150-300ms              |
| Bad retail day          | 500ms-1s+               |

"Best case" assumes the IBKR API is responsive, the product is in-NY, no
gateway queueing. "Typical" is what we observed across normal sessions on
TSLA 0DTE options. "Bad day" is the open, FOMC, CPI prints, or any time the
gateway is throttled.

## Structural floor

There are floors below which retail cannot go without:

1. A colocation contract at NY4 / NJ2 / NY5 / CH4 (Equinix Cermak, where
   CME colocates).
2. A direct exchange feed (NASDAQ ITCH, NYSE Integrated, CTA/UTP direct,
   OPRA direct for options).
3. A non-PFOF broker or DMA agreement (Wedbush, ABN AMRO Clearing,
   Marex, or a prime broker on a give-up arrangement).

All three together: low six figures monthly minimum, plus the upfront
cage, cross-connects, and integration work. Without all three, the floor
is ~100ms; in practice ~150-300ms on a retail-grade path.

This is not a tunable. There is no IBKR API option, AWS instance type, or
kernel tweak that crosses the 100ms floor from retail.

## What this means for our research

Most of the L2 microstructure features we examined have half-lives below
this floor. The persistent AUC lift we measured on **model007** (clean-room
walk-forward XGB, 5 folds × 4 exit variants, AUC 0.51-0.54 across folds) is
real and above null — we caught a leakage attempt with the shuffle-label
sentinel before it got into the published numbers. PF > 1 at MID. But the
bid/ask wall on 0DTE TSLA options (5-25% of premium, even at peak liquidity)
eats it before retail execution can land.

This isn't a failure of methodology — it's a constraint that defines the
research question. The strategies that survive retail E2E latency + retail
execution spread are not the ones in the OFI / microprice family. They live
at longer half-lives, where the latency budget is a rounding error.

## Implications for next-generation work

- A model whose features all have half-lives > 1 second has a fighting
  chance from retail. Examples: VWAP-snap reversion at 30s-5min,
  opening-range breakout, gap-fill studies, end-of-day rebalance flow,
  iceberg / hidden-liquidity detection on slower products.
- A model whose features have half-lives < 100ms is structurally not
  capturable from retail and should be parked unless the operator has
  prop-tier infra (colo + direct feed + DMA).
- Cross-asset NYC ↔ CHI features (ES → TSLA, VIX term structure → SPX
  options, NQ → MAG7 names) inherit the ~30-50ms public-internet hop
  for our path. Any feature that decays inside that window is gone before
  we see it.
- Options-specific: the 5-25% premium spread on 0DTE is a much larger
  killer than the latency floor for our use case. A latency improvement
  from 200ms to 50ms is irrelevant if the round-trip spread is 12% of
  premium. The next-gen options work has to address spread first,
  latency second.

## How to measure your own

A drop-in measurement harness (clock the L2-tick → feature → decision →
placeOrder ack roundtrip end-to-end on your own gateway) is a forward-
looking note at `docs/research-notes/measure_latency.md`. The short
version: timestamp at four checkpoints (tick ingress, post-feature, post-
inference, post-placeOrder-ack), persist to a ring buffer, and read the
p50 / p95 / p99 over a session. Compare to the table above. If your p95 is
above 300ms, your decision loop is not the bottleneck — the gateway is.
