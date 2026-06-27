"""
Option scoring engine for momentum-based 0DTE/1DTE TSLA trading.

Strategy: Only consider the two strikes bracketing the current price.
  - TSLA at $374 → consider $372.50 (slightly ITM-like) and $375.00 (slightly OTM)
  - If spot is pressing the upper strike, pick the upper bracket for more leverage
  - Otherwise, keep the lower bracket for better protection

This keeps the system close to ATM while avoiding a blunt gap-only OTM switch.
"""
import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("project003.scoring")


# Only switch to the upper bracket once spot is clearly pressing it.
# Example with 377.5 / 380.0 calls:
#   378.0  -> lower
#   379.2  -> upper
UPPER_BRACKET_PICK_THRESHOLD = 0.65


@dataclass
class OptionCandidate:
    osi_symbol: str
    strike: float
    option_type: str          # "call" or "put"
    expiration: str           # YYYY-MM-DD
    bid: float
    ask: float
    mid: float
    spread: float
    spread_pct: float         # spread / mid as %
    volume: int
    open_interest: int
    delta: Optional[float] = None
    gamma: Optional[float] = None
    theta: Optional[float] = None
    iv: Optional[float] = None
    # Computed
    score: float = 0.0
    contracts: int = 0
    total_contracts: int = 0
    estimated_cost: float = 0.0


def calc_contracts(
    candidate: OptionCandidate,
    buying_power: float,
    position_pct: float,
) -> OptionCandidate:
    cost_per_contract = candidate.ask * 100
    if cost_per_contract <= 0:
        candidate.contracts = 0
        candidate.total_contracts = 0
        return candidate

    pct = position_pct / 100.0
    alloc = buying_power * pct
    candidate.contracts = int(alloc // cost_per_contract)
    candidate.estimated_cost = candidate.contracts * cost_per_contract
    candidate.total_contracts = candidate.contracts
    return candidate


def pick_best_option(
    candidates: list[OptionCandidate],
    tsla_mid: float,
    gap_pct: float,
    direction: str,
    buying_power: float = 0.0,
    position_pct: float = 100.0,
) -> Optional[OptionCandidate]:
    """Pick THE best option from candidates.

    Only considers the two strikes bracketing the current price.
    Chooses between them based on where TSLA sits inside the bracket.
    """
    if not candidates or tsla_mid <= 0:
        log.warning("No candidates or invalid TSLA price (%.2f)", tsla_mid)
        return None

    # Find the two strikes bracketing the current price
    # ATM strike (exactly at price) goes to "below" bucket — it has ~0.50 delta,
    # reasonable as the safer/ITM-like pick for calls
    strike_below = None  # highest strike at or below price
    strike_above = None  # lowest strike strictly above price

    # F43 fix (2026-05-14 audit): reject wide-spread / illiquid
    # strikes. The picker previously required only bid>0 and ask>0,
    # so a strike quoted bid=0.05 / ask=0.40 (500% spread, no real
    # liquidity) could become the chosen option. Cap the spread:
    # an option whose spread exceeds 25% of mid is not tradeable.
    _MAX_SPREAD_PCT = 25.0
    # 2026-05-15: optional per-contract premium cap. When set in
    # `config.OPTION_PICKER_MAX_PREMIUM_USD`, the picker filters out
    # any candidate whose mid * 100 (= 1-contract cost) is above the
    # cap. Used by the cash-test rig to keep individual trade size
    # bounded while still routing through the normal model pipeline.
    _max_premium_usd: Optional[float] = None
    try:
        import project003.config as _cfg
        v = getattr(_cfg, "OPTION_PICKER_MAX_PREMIUM_USD", None)
        if v is not None and float(v) > 0:
            _max_premium_usd = float(v)
    except Exception:
        _max_premium_usd = None
    log.warning("[picker.entry] direction=%s tsla=%.2f n_cand=%d cap=%s",
                direction, tsla_mid, len(candidates), _max_premium_usd)

    # ── Cash-test fast path: if a premium cap is active, prefer any
    # in-budget OTM strike over the bracket logic. The default picker
    # only considers strikes immediately bracketing TSLA mid; on a
    # tight budget those ATM strikes are usually too expensive. With
    # the cap set, pick the CLOSEST-to-the-money strike whose mid×100
    # ≤ cap, matching the requested direction. Falls back to the
    # bracket logic if no in-budget candidate exists. 2026-05-15.
    if _max_premium_usd is not None:
        want_call = (direction == "long")
        eligible = []
        # Floor + ceiling per contract. Floor at $5/ct (mid ≥ $0.05)
        # — penny options below this rarely fill but $0.05+ is
        # tradeable. Ceiling is the user-supplied cap.
        _MIN_MID_PER_CT = 5.0  # $0.05/share × 100
        # Diagnostic dump of ALL calls/puts in the bracket vicinity.
        _dump = []
        for c in candidates:
            if c.bid <= 0 or c.ask <= 0:
                continue
            mid = (c.bid + c.ask) / 2.0
            if mid <= 0:
                continue
            cost_per_ct = mid * 100.0
            otype_match = ((want_call and c.option_type == "call")
                            or ((not want_call) and c.option_type == "put"))
            if otype_match:
                _dump.append((round(c.strike, 1), c.option_type[:1].upper(),
                              round(mid, 3), round(cost_per_ct, 1)))
            # NOTE: spread filter intentionally DROPPED in cap-mode.
            # End-of-day far-OTM 0DTE options have naturally wide
            # spreads (40-70%); the normal 25% spread cap would
            # exclude exactly the strikes we need (low ITM-at-expiry
            # risk → IBKR allows the buy).
            if cost_per_ct > _max_premium_usd:
                continue
            if cost_per_ct < _MIN_MID_PER_CT:
                continue
            # option_type is "call" or "put" (built from contract.right
            # in market_stream._score_and_pick).
            if want_call and c.option_type != "call":
                continue
            if (not want_call) and c.option_type != "put":
                continue
            # Sort by mid ASC (cheapest first). On a 0DTE cash account
            # IBKR rejects ATM buys with Error 201 (projected post-
            # expiration margin deficit). Cheapest = farthest OTM =
            # near-zero ITM-at-expiry risk = IBKR allows the trade.
            eligible.append((mid, c))
        log.warning("[picker.cap] dump (strike, type, mid, 1ct): %s "
                    "→ eligible=%d cap=$%.2f",
                    _dump, len(eligible), _max_premium_usd)
        if eligible:
            eligible.sort(key=lambda t: t[0])
            best_mid, best = eligible[0]
            log.warning(
                "[picker.cap] picked %s strike=%.1f mid=$%.3f 1ct=$%.2f",
                best.osi_symbol, best.strike, best_mid, best_mid * 100.0,
            )
            return best
        log.warning(
            "[picker.cap] no eligible candidate; falling through to "
            "bracket logic (will likely fail).",
        )
    for c in candidates:
        if c.ask <= 0 or c.bid <= 0:
            continue
        _mid = (c.bid + c.ask) / 2.0
        _spread_pct = ((c.ask - c.bid) / _mid * 100.0) if _mid > 0 else 999.0
        if _spread_pct > _MAX_SPREAD_PCT:
            log.info("pick_best_option: dropped %s — spread %.0f%% > %.0f%% cap",
                     c.osi_symbol, _spread_pct, _MAX_SPREAD_PCT)
            continue
        if _max_premium_usd is not None and (_mid * 100.0) > _max_premium_usd:
            log.info(
                "pick_best_option: dropped %s — mid $%.2f × 100 = "
                "$%.2f exceeds cap $%.2f",
                c.osi_symbol, _mid, _mid * 100.0, _max_premium_usd,
            )
            continue
        if c.strike <= tsla_mid:
            if strike_below is None or c.strike > strike_below.strike:
                strike_below = c
        else:  # strike > tsla_mid
            if strike_above is None or c.strike < strike_above.strike:
                strike_above = c

    # Require both bracketing strikes
    if strike_below is None or strike_above is None:
        # Diagnostic: dump strike/bid/ask of all candidates so we can see
        # whether above-TSLA strikes are present but filtered out, or
        # missing from candidates entirely.
        strikes_with_quotes = sorted(
            [(c.strike, c.bid, c.ask) for c in candidates],
            key=lambda x: x[0],
        )
        log.warning(
            "Missing bracket: below=%s above=%s (TSLA=%.2f, %d candidates) "
            "all_strikes=%s",
            strike_below.strike if strike_below else "None",
            strike_above.strike if strike_above else "None",
            tsla_mid,
            len(candidates),
            [(s, b, a) for s, b, a in strikes_with_quotes],
        )
        return None

    # Calculate contracts for both
    calc_contracts(strike_below, buying_power, position_pct)
    calc_contracts(strike_above, buying_power, position_pct)

    # If neither is affordable, return None
    if strike_below.total_contracts == 0 and strike_above.total_contracts == 0:
        log.warning(
            "Both brackets unaffordable: below $%.2f (%s) above $%.2f (%s), BP=%.2f",
            strike_below.strike, strike_below.osi_symbol,
            strike_above.strike, strike_above.osi_symbol,
            buying_power,
        )
        return None

    bracket_width = strike_above.strike - strike_below.strike
    if bracket_width <= 0:
        interval_pos = 0.0
    else:
        interval_pos = (tsla_mid - strike_below.strike) / bracket_width
    interval_pos = max(0.0, min(1.0, interval_pos))

    prefer_upper = interval_pos >= UPPER_BRACKET_PICK_THRESHOLD
    preferred = strike_above if prefer_upper else strike_below
    fallback = strike_below if prefer_upper else strike_above

    best = preferred if preferred.total_contracts > 0 else fallback

    best.score = round(abs(best.delta or 0) * 100, 2)
    return best
