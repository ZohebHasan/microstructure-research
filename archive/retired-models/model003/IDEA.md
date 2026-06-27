# Model 003 — Reversal (any-minute)

## Thesis
While TSLA's dominant flow favors continuation, **specific microstructure
setups** may predict mean reversion. The question is: can we identify
the minority cases where the book is signaling exhaustion / over-extension
ahead of a reversion?

Examples to test:
- Wall imbalance flipping after extreme moves
- Spread widening at extremes (uncertainty after a big push)
- Trade flow exhaustion (volume drops after a directional run)
- IV crush divergence (option premium fading while spot still trending)
- VWAP snap-back patterns

## Honest priors
TSLA reversal trading is **statistically harder** than continuation
because:
- Heavy retail momentum flow
- Gamma squeeze dynamics (especially 0DTE gamma)
- High short interest creates squeezes on uptrends

A reversal model needs to be **much more selective** than continuation
to overcome these structural headwinds. Expect lower trade count,
higher conviction per trade.

## Research questions
1. What microstructure features precede actual intraday reversals?
2. Can we filter out "looks like a reversal" patterns that historically
   continue (the dominant case)?
3. What's the right label — 15-min retrace? 30-min? V-bottom criteria?
4. Does selecting only HIGH conviction (P > 0.75) make the WR worth it
   even if trade count is very low?

## Status
- [ ] Define reversal labels (test 3-5 variants)
- [ ] Re-extract features focused on extremity / exhaustion signals
- [ ] Train XGBoost — likely needs class balancing (reversals are rare)
- [ ] Backtest with VERY high conviction threshold
- [ ] Compare EV vs equivalent capital sitting idle

## Validation gate
Reversal model must:
- WR ≥ 60% at high-conviction threshold
- EV per trade > 2× transaction cost (commissions + spread)
- Trade count ≥ 30/year (otherwise not worth maintaining)
- Strict walk-forward survival
- Low correlation to model 001/002 trades (real diversification, not
  just an opposite-direction copy)

## Risk note
A reversal model fighting continuation flow can have streak losses worse
than continuation. Drawdown profile must be carefully characterized
before deploy.
