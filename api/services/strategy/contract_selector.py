"""
0DTE contract selection.

Filter pipeline (hard — fail → discard):
  0. Expected-move tier (standard mode only): LARGE / MEDIUM / SMALL,
     read off the gate composite + how far the trigger closed past the
     level — shifts the delta/offset bands before scoring (see
     move_tier). LARGE leans OTM, SMALL leans near-ATM, MEDIUM is the
     profile bands unchanged.
  1. Strike: offset inside the tier-adjusted [offset_min, offset_max]
             window (budget mode: within _BUDGET_STRIKE_TOLERANCE of the
             fib extension anchor)
  1b. Live-price OTM (standard mode only): strike OTM vs trigger_price
      (the live price at entry) by at least MIN_LIVE_OTM ($0.25). The
      level anchor goes stale on a waterfall — the Nov 19 734P was 1.47
      OTM vs ORL but $1.06 ITM vs the $732.94 live price.
  2. Greeks present — contracts without delta are rejected on 0DTE
  3. Delta inside the tier-adjusted [delta_min, delta_max] range
             (budget mode: overridden by _BUDGET_DELTA_RANGES[fib_level])
  4. Ask > 0
  5. Bid/ask spread % ≤ max_spread_pct (profile override → default 0.25)
  5b. Ask ≤ max_entry_premium ($3.00 hard cap, all modes — Kareem
      2026-11-19; budget mode additionally caps at budget_max_ask when
      lower). The fallback below respects the same cap, so a day with no
      strict-filter survivor steps further OTM instead of buying an
      expensive contract.

  (Open interest is NOT filtered — it isn't returned by the option-chain snapshot;
   the bid/ask spread filter is the remaining liquidity proxy.)

Scoring (lower = better — determines which survivor is selected):
  Standard mode:
    • Delta distance from the tier-adjusted midpoint  (weight 1.0)
    • Offset distance from the tier-adjusted midpoint (weight 0.5)
    • Spread %                                        (weight 0.3)
    • VWAP misalignment penalty                      (weight 0.05 when price/direction disagree)
  Budget mode:
    • Distance from fib anchor strike      (weight 1.0)
    • Ask price fraction of budget cap     (weight 0.5)
    • Spread %                              (weight 0.3)

VWAP signal (soft — not a hard block):
  CALL favoured when trigger_price > session VWAP  (price above average, buyers in control)
  PUT  favoured when trigger_price < session VWAP  (price below average, sellers in control)
  Misalignment is logged as a warning and adds a small scoring penalty.

Note on trigger_price vs breakout_level:
  breakout_level (orh for CALL, orl for PUT) is the structural ORB boundary and
  is used as the strike anchor.  trigger_price is the actual tick that fired
  entry — it may be slightly past the boundary due to polling latency.  It is
  used for VWAP comparison but not for strike offset computation, to keep the
  anchor clean and reproducible.  The live-price OTM check (filter 1b) is the
  exception: it uses trigger_price as the live price, so a strike that's OTM
  vs the level but ITM vs the fill is rejected. On a waterfall the trigger can
  be dollars past the level (Nov 19: $2.53), and the level anchor alone can't
  see it.

Note on fib_levels:
  In standard mode, passed in for future use.
  In budget mode, the fib extension matching budget_fib_level is used as the
  strike anchor — targeting a strike that becomes near-ATM exactly when the
  underlying reaches the TP1 / TP2 / extension zone.

Note on minutes_since_orb_close (standard mode only, ignored in budget mode):
  When provided, narrows offset_max down and raises delta_min up as the
  session runs down — see _ORB_TO_CLOSE_MINUTES/_TOD_MAX_SHRINK below. An
  OTM strike needs time to work; the same window that's reasonable right
  after the open is a worse bet minted mid-afternoon on a same-day (every
  selection here is 0DTE) contract.
"""

import logging
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

# Default max spread fraction (ask - bid) / ask when profile omits "max_spread_pct"
_DEFAULT_MAX_SPREAD_PCT = 0.25

# Hard cap on the per-contract entry premium (Kareem, 2026-11-19 — no
# contract over $3.00, whatever the move). Nov 19 734P at $6.21 proved an
# expensive contract can eat a $4 move whole via IV crush: the premium is
# mostly time value inflated by 0DTE IV, and the crush offsets the
# intrinsic gain. Applies in every mode, not just budget mode. The $0.35
# premium floor is the bottom of the band; this is the top. For 0DTE SPY
# the cap doubles as an OTM control: anything over $3.00 is either ITM or
# very-near-ATM with spiked IV.
MAX_ENTRY_PREMIUM = 3.00

# Budget OTM mode: delta ranges per fib level (lower delta = further OTM)
_BUDGET_DELTA_RANGES = {
    "1.0":   (0.14, 0.26),
    "1.618": (0.08, 0.17),
    "2.618": (0.03, 0.09),
}
_BUDGET_STRIKE_TOLERANCE = 0.75  # |strike - fib_anchor| ≤ this to pass filter

# Expected-move tiers (2026-11-19, 0.8.06): OTM vs ITM is a function of
# expected move size, not a fixed preference. A big expected move wants OTM
# (cheaper, bigger % return, the move covers the distance); a small expected
# move needs near-ATM (needs the delta). The tier is read off the gate
# composite + how far the trigger closed past the level — both already known
# at selection. Thresholds are fit to three November days (Nov 17 +12/$1.09
# past → $9.40 move; Nov 18 +11/$0.59 past → reversal; Nov 19 +8/$2.53 past
# → $4.03 move); the December paper test validates them. ORB range, VWAP
# distance and VIX are candidates for a later tier revision, not v1.
_MOVE_TIER_LARGE_COMPOSITE = 10    # composite >= +10 ...
_MOVE_TIER_LARGE_EXTENSION = 1.00  # ... and trigger >= $1.00 past the level
_MOVE_TIER_SMALL_COMPOSITE = 5     # composite <= +5 (MODERATE) = small move
# tier: ((delta_min, delta_max), (offset_min, offset_max)); MEDIUM is None
# (= the profile bands, unchanged).
_TIER_BANDS = {
    "LARGE":  ((0.22, 0.34), (2.00, 3.50)),
    "MEDIUM": (None, None),
    "SMALL":  ((0.38, 0.52), (1.25, 2.00)),
}

# A contract must be OTM vs the LIVE price (trigger_price) by at least this
# much (standard mode). $0.25 is calibrated so the Nov 17 winner (736P,
# $0.40 OTM at entry) passes; a $0.50 minimum would have blocked it.
MIN_LIVE_OTM = 0.25


def move_tier(composite_total: Optional[int], trigger_price: float,
              breakout_level: float, direction: Optional[str] = None) -> str:
    """Expected-move tier from the gate composite + trigger extension.

    LARGE: composite >= +10 and the trigger closed >= $1.00 past the level
    (the big-move confluence). SMALL: composite <= +5 (MODERATE entries —
    the move is likely small). MEDIUM: everything else, including
    composite_total=None (no composite info — don't change behavior).

    With `direction`, the extension is signed — only distance PAST the level
    in the trade direction counts (a CALL trigger back below ORH, e.g. a
    delayed confirm-first entry, is not an extension). Without it, the
    absolute distance is used (legacy behavior).
    """
    if composite_total is None:
        return "MEDIUM"
    if direction == "CALL":
        extension = trigger_price - breakout_level
    elif direction == "PUT":
        extension = breakout_level - trigger_price
    else:
        extension = abs(trigger_price - breakout_level)
    if (composite_total >= _MOVE_TIER_LARGE_COMPOSITE
            and extension >= _MOVE_TIER_LARGE_EXTENSION):
        return "LARGE"
    if composite_total <= _MOVE_TIER_SMALL_COMPOSITE:
        return "SMALL"
    return "MEDIUM"

# ── Time-of-day strike/delta scaling (standard mode only) ────────────────────
# An OTM strike needs time to work — the same offset/delta window that's
# reasonable at 9:46am (a full session of runway) is a much worse bet minted
# at 1:45pm (under 2.5 hours before every contract in this codebase expires —
# selection is always same-day, see select_contract's expiration_date below,
# regardless of a profile's "swing" framing). This narrows the OTM allowance
# (lower offset_max) and raises the delta floor (more ATM-leaning) as the
# session runs down, rather than using the exact same static window all day.
# ETF options stop trading ~4:00pm ET regardless of ticker (see orb_engine.py
# EOD_CLOSE_TIMES) — 375 = minutes from ORB close (9:45am) to 4:00pm.
_ORB_TO_CLOSE_MINUTES = 375
# Caps how aggressively the window narrows — at time_frac=1.0 (session close)
# the window is still at least 40% of its original span, not fully collapsed
# to a single point, so a legitimate late-day entry can still find a match.
_TOD_MAX_SHRINK = 0.6


def _parse_occ_strike(symbol: str) -> Optional[float]:
    """
    Parse the strike from an OCC option symbol. Format:
    <ROOT><YYMMDD><C|P><strike × 1000, 8 digits>, e.g. IWM260610C00200000 → 200.0.
    Returns None when the trailing 8 digits aren't numeric.
    """
    try:
        return int(symbol[-8:]) / 1000.0
    except (ValueError, IndexError):
        return None


def select_contract(
    ticker: str,
    direction: str,
    trigger_price: float,
    orh: float,
    orl: float,
    fib_levels: dict,
    data_client,
    profile: dict,
    vwap: Optional[float] = None,
    budget_mode: bool = False,
    budget_max_ask: Optional[float] = None,
    budget_fib_level: str = "1.0",
    minutes_since_orb_close: Optional[float] = None,
    max_entry_premium: Optional[float] = None,
    composite_total: Optional[int] = None,
) -> dict | None:
    today          = date.today()
    option_type    = "call" if direction == "CALL" else "put"
    breakout_level = orh if direction == "CALL" else orl

    offset_min   = profile["strike_offset_min"]
    offset_max   = profile["strike_offset_max"]
    delta_min    = profile["target_delta_min"]
    delta_max    = profile["target_delta_max"]
    max_spread   = profile.get("max_spread_pct", _DEFAULT_MAX_SPREAD_PCT)

    # Hard premium cap (2026-11-19): no contract over $3.00, whatever the
    # move. `max_entry_premium=None` means the $3.00 default; pass
    # float("inf") to disable (tests only). Budget mode caps lower when
    # budget_max_ask is set — the effective cap is the min of the two.
    premium_cap = MAX_ENTRY_PREMIUM if max_entry_premium is None else max_entry_premium
    if budget_mode and budget_max_ask is not None:
        premium_cap = min(premium_cap, budget_max_ask)

    # ── Budget mode: override thresholds with fib-anchored OTM parameters ─────
    # (Open-interest floors are no longer applied — OI isn't available from the
    # option-chain snapshot; the bid/ask spread filter is the liquidity proxy.)
    if budget_mode:
        fib_dir_key         = f"up_{budget_fib_level}" if direction == "CALL" else f"dn_{budget_fib_level}"
        fib_anchor          = fib_levels.get(fib_dir_key, breakout_level)
        budget_delta_range  = _BUDGET_DELTA_RANGES.get(budget_fib_level, (0.08, 0.22))
        effective_delta_min = budget_delta_range[0]
        effective_delta_max = budget_delta_range[1]
        effective_offset_min = offset_min
        effective_offset_max = offset_max
    else:
        fib_anchor = None
        # ── Expected-move tier (dynamic targets, 0.8.06) ──
        # The tier shifts the scorer's target delta and the offset window:
        # LARGE leans OTM (lower delta, farther offset), SMALL leans
        # near-ATM (higher delta, nearer offset), MEDIUM is the profile
        # bands unchanged. The scorer's targets are the midpoints of these
        # bands, so they shift automatically — no scorer change needed.
        tier = move_tier(composite_total, trigger_price, breakout_level, direction)
        tier_bands = _TIER_BANDS[tier]
        if tier_bands[0] is not None:
            effective_delta_min, effective_delta_max = tier_bands[0]
            effective_offset_min, effective_offset_max = tier_bands[1]
        else:
            effective_delta_min = delta_min
            effective_delta_max = delta_max
            effective_offset_min = offset_min
            effective_offset_max = offset_max
        if tier != "MEDIUM":
            logger.info(
                "[ContractSelector] Expected-move tier %s (composite=%s, extension=$%.2f): "
                "delta [%.2f, %.2f], offset [%.2f, %.2f]",
                tier, composite_total, abs(trigger_price - breakout_level),
                effective_delta_min, effective_delta_max,
                effective_offset_min, effective_offset_max,
            )
        # ── Time-of-day narrowing — see _ORB_TO_CLOSE_MINUTES doc above ──
        # Applies to the tier bands (not the profile bands): a LARGE window
        # narrows from [2.00, 3.50], not from [1.25, 2.50]. The narrowing
        # is proportional, so the window width shrinks by at most 60% and
        # never collapses (LARGE keeps >= $0.60 of width at the close).
        if minutes_since_orb_close is not None:
            time_frac = max(0.0, min(1.0, minutes_since_orb_close / _ORB_TO_CLOSE_MINUTES))
            shrink    = time_frac * _TOD_MAX_SHRINK
            _off_max_before = effective_offset_max
            _d_min_before   = effective_delta_min
            effective_offset_max = effective_offset_max - (effective_offset_max - effective_offset_min) * shrink
            effective_delta_min  = effective_delta_min + (effective_delta_max - effective_delta_min) * shrink
            if shrink > 0:
                logger.info(
                    "[ContractSelector] TOD narrowing (%.0f min since ORB close, "
                    "frac=%.2f): offset_max %.2f→%.2f, delta_min %.2f→%.2f",
                    minutes_since_orb_close, time_frac, _off_max_before, effective_offset_max,
                    _d_min_before, effective_delta_min,
                )

    # ── VWAP soft confirmation ─────────────────────────────────────────────────
    # Logs misalignment; applies a small scoring penalty — does NOT block entry.
    vwap_aligned: Optional[bool] = None
    if vwap is not None:
        vwap_aligned = trigger_price > vwap if direction == "CALL" else trigger_price < vwap
        if not vwap_aligned:
            logger.warning(
                "[ContractSelector] VWAP misalignment: %s %s trigger=%.2f vwap=%.2f"
                " — proceeding with caution",
                ticker, direction, trigger_price, vwap,
            )

    # ── Fetch option chain ─────────────────────────────────────────────────────
    # INDICATIVE feed so the chain returns without an OPRA real-time entitlement;
    # the actual entry still passes verify_stream (real-time option WS) + a market order.
    try:
        from alpaca.data.requests import OptionChainRequest
        from alpaca.data.enums import OptionsFeed
        chain = data_client.get_option_chain(OptionChainRequest(
            underlying_symbol=ticker,
            expiration_date=today,
            type=option_type,
            feed=OptionsFeed.INDICATIVE,
        ))
    except Exception as exc:
        logger.error("[ContractSelector] Chain fetch failed: %s", exc)
        return None

    # ── Filters ──────────────────────────────────────────────────────────────────
    # NOTE: get_option_chain returns {symbol: OptionsSnapshot}; strike is parsed from
    # the OCC symbol, open interest is NOT available from this endpoint, and the
    # INDICATIVE feed frequently omits greeks. We therefore:
    #   • build `candidates` from the PREFERRED filters (strike window/fib + spread,
    #     and delta range ONLY when a delta is present — never reject for missing greeks)
    #   • build `all_valid` from EVERY live-quoted strike, as a guaranteed fallback so a
    #     confirmed breakout always gets a tradeable, near-the-money contract.
    candidates = []
    all_valid  = []
    for symbol, contract in chain.items():
        strike = _parse_occ_strike(symbol)
        if strike is None:
            continue

        # Valid live ask is the one true requirement (can't buy without an offer).
        q = getattr(contract, "latest_quote", None)
        ask = getattr(q, "ask_price", None) if q else None
        if not ask or float(ask) <= 0:
            continue
        ask_f = float(ask)
        bid_f = float(getattr(q, "bid_price", 0) or 0)
        spread_pct = (ask_f - bid_f) / ask_f if ask_f > 0 else 1.0
        # Signed offset: positive = OTM (in the trade direction), negative = ITM.
        # Using abs() here would let ITM strikes pass the offset window — a $295C
        # at distance 1.93 below ORH would score identically to a $299C at distance
        # 2.08 above ORH, causing the selector to choose the ITM contract.
        offset = (strike - breakout_level) if direction == "CALL" else (breakout_level - strike)

        raw_delta = contract.greeks.delta if getattr(contract, "greeks", None) else None
        delta = abs(raw_delta) if raw_delta is not None else None

        row = {
            "symbol":     symbol,
            "strike":     strike,
            "expiry":     str(today),
            "delta":      delta if delta is not None else 0.0,
            "ask":        ask_f,
            "bid":        bid_f,
            "spread_pct": round(spread_pct, 3),
            "oi":         None,
            "offset":     offset,
        }
        all_valid.append(row)

        # ── Preferred (strict) filters ──
        # 1. Strike: fib proximity in budget mode, offset window otherwise
        if budget_mode:
            if fib_anchor is not None and abs(strike - fib_anchor) > _BUDGET_STRIKE_TOLERANCE:
                continue
            # Budget strikes must still be OTM-or-ATM vs the LIVE price
            # (PR #139 review): the fib anchor + low delta range do NOT
            # guarantee far-OTM once price has run past the anchor, and
            # greeks are often absent so the delta filter can't save it.
            # ATM is allowed (live_offset == 0) — that is the Dec 15 F1
            # replay case budget mode exists for; ITM never is.
            live_offset = (trigger_price - strike) if direction == "PUT" else (strike - trigger_price)
            if live_offset < 0:
                continue
        else:
            # offset is signed: negative = ITM. offset_min is always positive,
            # so ITM strikes (offset < 0) are automatically rejected here.
            # effective_offset_max narrows later in the session — see the
            # time-of-day scaling above.
            if offset < effective_offset_min or offset > effective_offset_max:
                continue
            # 1b. Live-price OTM check (0.8.06): the strike must be OTM vs
            # the LIVE price (trigger_price) by at least MIN_LIVE_OTM, not
            # just vs the level. The level anchor goes stale on a waterfall
            # (Nov 19 734P: 1.47 OTM vs ORL but $1.06 ITM vs the $732.94
            # live price). This is the guarantee underneath the tier bands:
            # whatever the targets say, the pick is actually OTM at the
            # fill. Budget mode applies the weaker OTM-or-ATM bound
            # above (live_offset >= 0) instead of the $0.25 minimum.
            live_offset = (trigger_price - strike) if direction == "PUT" else (strike - trigger_price)
            if live_offset < MIN_LIVE_OTM:
                continue
        # 2. Delta range — enforced only when greeks are present (indicative feed omits them)
        if delta is not None and not (effective_delta_min <= delta <= effective_delta_max):
            continue
        # 3. Spread quality (liquidity proxy)
        if spread_pct > max_spread:
            continue
        # 3b. Hard premium cap — no contract over $3.00, whatever the move
        # (Kareem 2026-11-19; Nov 19 734P at $6.21). Budget mode caps lower
        # when budget_max_ask is set (premium_cap is already the min).
        if ask_f > premium_cap:
            continue

        candidates.append(row)

    # ── Fallback when nothing passed the preferred filters ───────────────────────
    if not candidates:
        if not all_valid:
            logger.warning("[ContractSelector] No live-quoted contracts for %s %s — cannot enter",
                           ticker, direction)
            return None

        # The fallback must respect the premium cap too — otherwise a day
        # with no strict-filter survivor would still buy an expensive
        # contract. Affordable = ask ≤ premium_cap in every mode (in budget
        # mode premium_cap is already min($3.00, budget_max_ask)).
        affordable = [c for c in all_valid if c["ask"] <= premium_cap]
        if not affordable:
            logger.warning("[ContractSelector] No affordable contract ≤ $%.2f for %s %s — skipping entry",
                           premium_cap, ticker, direction)
            return None
        if budget_mode:
            anchor = fib_anchor if fib_anchor is not None else breakout_level
            # Same OTM-or-ATM bound as the strict budget filter (PR #139
            # review): sorting affordable quotes by fib distance alone
            # would happily buy the ITM strike nearest the anchor.
            otm_or_atm = [c for c in affordable
                          if ((trigger_price - c["strike"]) if direction == "PUT"
                              else (c["strike"] - trigger_price)) >= 0]
            if not otm_or_atm:
                logger.warning("[ContractSelector] No affordable OTM/ATM budget contract for %s %s "
                               "— skipping entry rather than buying ITM", ticker, direction)
                return None
            otm_or_atm.sort(key=lambda c: (abs(c["strike"] - anchor), c["spread_pct"]))
            best = otm_or_atm[0]
        else:
            # Prefer the OTM side of the breakout in the trade direction, nearest the
            # money; fall back to nearest overall. Capital is sized downstream.
            # 0.8.06: prefer strikes that are OTM vs the LIVE price too — the
            # level anchor goes stale on a waterfall, and the fallback is
            # where a waterfall day lands. The pool is affordable AND live-OTM;
            # if none qualifies, skip the entry rather than buy ITM or over
            # the cap.
            live_otm = [c for c in affordable
                        if ((trigger_price - c["strike"]) if direction == "PUT"
                            else (c["strike"] - trigger_price)) >= MIN_LIVE_OTM]
            if not live_otm:
                logger.warning("[ContractSelector] No affordable live-OTM contract for %s %s — skipping entry",
                               ticker, direction)
                return None
            directional = [c for c in live_otm
                           if (c["strike"] >= breakout_level if direction == "CALL"
                               else c["strike"] <= breakout_level)]
            pool = directional or live_otm
            pool.sort(key=lambda c: (abs(c["strike"] - breakout_level), c["spread_pct"]))
            best = pool[0]

        logger.warning(
            "[ContractSelector] No contract passed strict filters for %s %s — fallback to "
            "nearest-the-money %s (strike=%.2f ask=%.2f spread=%.0f%% delta=%s)",
            ticker, direction, best["symbol"], best["strike"], best["ask"],
            best["spread_pct"] * 100, best["delta"] or "n/a",
        )
        return best

    # ── Scorer ─────────────────────────────────────────────────────────────────
    if budget_mode and fib_anchor is not None:
        # Budget mode: prefer strike nearest the fib anchor, then cheapest
        budget_cap = budget_max_ask or 1.0

        def _score(c: dict) -> float:
            fib_dist  = abs(c["strike"] - fib_anchor)
            ask_score = c["ask"] / budget_cap
            return fib_dist + ask_score * 0.5 + c["spread_pct"] * 0.3

    else:
        # Standard mode: profile-targeted — each profile scores toward its sweet
        # spot, narrowed by TOD scaling above when minutes_since_orb_close was given.
        target_delta  = (effective_delta_min + effective_delta_max) / 2
        target_offset = (effective_offset_min + effective_offset_max) / 2
        vwap_penalty  = 0.05 if vwap_aligned is False else 0.0

        def _score(c: dict) -> float:
            d_score = abs(c["delta"]      - target_delta)
            o_score = abs(c["offset"]     - target_offset)
            s_score = c["spread_pct"]
            return d_score + o_score * 0.5 + s_score * 0.3 + vwap_penalty

    candidates.sort(key=_score)
    best = candidates[0]
    logger.info(
        "[ContractSelector] Selected %s strike=%.2f delta=%.3f ask=%.2f "
        "spread=%.0f%% oi=%d vwap_aligned=%s budget=%s",
        best["symbol"], best["strike"], best["delta"],
        best["ask"], best["spread_pct"] * 100, best["oi"], vwap_aligned, budget_mode,
    )
    return best
