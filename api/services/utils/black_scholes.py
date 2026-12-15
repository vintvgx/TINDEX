"""
Plain Black-Scholes option pricing for the Simulated Returns feature — see
docs/SIMULATED_RETURNS_PLAN.md for the full design/caveats.

European-style, stdlib-only (math.erf for the normal CDF — no py_vollib/
QuantLib/scipy dependency). A documented simplification for equity options
(technically American/early-exercisable), same tradeoff Robinhood's own
curve shape suggests they're making too. IV is held flat across the whole
grid rather than interpolated from a smile/surface — directionally honest,
not vol-crush-aware.
"""

import math
from datetime import date, timedelta
from typing import Literal, TypedDict

OptionType = Literal["CALL", "PUT"]

DEFAULT_SPOT_RANGE_PCT = 0.10
DEFAULT_RISK_FREE_RATE = 0.043  # short-term T-bill yield, hand-refreshed — see plan doc §3
GRID_SPOT_POINTS = 41  # odd count so the center point lands exactly on current_spot


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def black_scholes_price(
    spot: float,
    strike: float,
    years_to_expiry: float,
    volatility: float,
    risk_free_rate: float,
    option_type: OptionType,
) -> float:
    """
    Theoretical price of one option contract's underlying share (not x100).
    At years_to_expiry <= 0, the formula is undefined/meaningless — falls
    back to intrinsic value, which is what a contract is actually worth at
    expiration.
    """
    if years_to_expiry <= 0 or volatility <= 0 or spot <= 0 or strike <= 0:
        if option_type == "CALL":
            return max(0.0, spot - strike)
        return max(0.0, strike - spot)

    sqrt_t = math.sqrt(years_to_expiry)
    d1 = (
        math.log(spot / strike) + (risk_free_rate + 0.5 * volatility ** 2) * years_to_expiry
    ) / (volatility * sqrt_t)
    d2 = d1 - volatility * sqrt_t

    discount = math.exp(-risk_free_rate * years_to_expiry)
    if option_type == "CALL":
        return spot * _norm_cdf(d1) - strike * discount * _norm_cdf(d2)
    return strike * discount * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def black_scholes_delta(
    spot: float,
    strike: float,
    years_to_expiry: float,
    volatility: float,
    risk_free_rate: float,
    option_type: OptionType,
) -> float:
    """Signed Black-Scholes delta: CALL in [0, 1], PUT in [-1, 0].

    At years_to_expiry <= 0 or volatility <= 0 the model collapses to the
    expiry step function (1 / 0.5 / 0 by moneyness), mirroring
    black_scholes_price's intrinsic-value fallback.
    """
    if spot <= 0 or strike <= 0:
        return 0.0
    if years_to_expiry <= 0 or volatility <= 0:
        call_delta = 1.0 if spot > strike else 0.5 if spot == strike else 0.0
    else:
        sqrt_t = math.sqrt(years_to_expiry)
        d1 = (
            math.log(spot / strike)
            + (risk_free_rate + 0.5 * volatility ** 2) * years_to_expiry
        ) / (volatility * sqrt_t)
        call_delta = _norm_cdf(d1)
    return call_delta if option_type == "CALL" else call_delta - 1.0


def implied_volatility(
    price: float,
    spot: float,
    strike: float,
    years_to_expiry: float,
    risk_free_rate: float,
    option_type: OptionType,
    *,
    lo: float = 0.01,
    hi: float = 5.0,
) -> float | None:
    """Volatility that reprices the contract at `price`, by bisection.

    Black-Scholes price is monotonic in volatility, so bisection is exact
    and branch-free. A premium at/below the low-vol model price (deep
    ITM/OTM, or a stale print under intrinsic) returns `lo`; a premium
    above the high-vol model price returns `hi` — the caller gets the
    nearest representable delta instead of a failure. None only for
    inputs no volatility can price (non-positive price/spot/strike/time).
    """
    if price <= 0 or spot <= 0 or strike <= 0 or years_to_expiry <= 0:
        return None
    if price <= black_scholes_price(spot, strike, years_to_expiry, lo,
                                     risk_free_rate, option_type):
        return lo
    if price >= black_scholes_price(spot, strike, years_to_expiry, hi,
                                     risk_free_rate, option_type):
        return hi
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if black_scholes_price(spot, strike, years_to_expiry, mid,
                               risk_free_rate, option_type) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


# |delta| bounds for an ESTIMATE: a near-0 delta would project premium
# lines absurdly far across the chart, and a near-1 delta pretends to a
# precision the estimate does not have.
ESTIMATED_DELTA_MIN_ABS = 0.01
ESTIMATED_DELTA_MAX_ABS = 0.99
# Time floor for the estimate: inside the last minutes of a 0DTE contract
# the true delta goes binary; flooring T keeps the estimate a usable
# projection slope instead of a step function.
ESTIMATED_DELTA_MIN_YEARS = 10.0 / (365.0 * 24.0 * 60.0)  # 10 minutes


def estimated_delta(
    *,
    spot: float,
    strike: float,
    premium: float,
    years_to_expiry: float,
    option_type: OptionType,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> float | None:
    """Delta estimated from the live premium when no greeks are available.

    Inverts Black-Scholes for the IV the current premium implies, then
    reads delta off that IV — so the estimate is anchored to what the
    contract actually trades at right now, not a moneyness heuristic.
    Signed like a real delta (PUT negative), clamped to
    ±[ESTIMATED_DELTA_MIN_ABS, ESTIMATED_DELTA_MAX_ABS]. None when spot,
    strike, or premium is missing/non-positive (nothing to anchor to).
    Display-only: callers must label it estimated and never feed exits.
    """
    if not all(math.isfinite(v) and v > 0 for v in (spot, strike, premium)):
        return None
    years = max(years_to_expiry, ESTIMATED_DELTA_MIN_YEARS)
    iv = implied_volatility(premium, spot, strike, years,
                            risk_free_rate, option_type)
    if iv is None:
        return None
    delta = black_scholes_delta(spot, strike, years, iv,
                                risk_free_rate, option_type)
    magnitude = min(max(abs(delta), ESTIMATED_DELTA_MIN_ABS),
                    ESTIMATED_DELTA_MAX_ABS)
    return magnitude if option_type == "CALL" else -magnitude


class SimulatedReturnsGrid(TypedDict):
    dates: list[str]
    spot_prices: list[float]
    pnl: list[list[float]]
    max_loss: float
    risk_free_rate_used: float


def build_simulated_returns_grid(
    *,
    current_spot: float,
    strike: float,
    expiration_date: date,
    volatility: float,
    current_contract_price: float,
    cost_basis: float,
    quantity: int,
    option_type: OptionType,
    spot_range_pct: float = DEFAULT_SPOT_RANGE_PCT,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    today: date | None = None,
) -> SimulatedReturnsGrid:
    """
    Builds the full (date x spot) P&L grid in one shot, so the mobile
    client can slice/re-slice locally (e.g. dragging the price ruler)
    without a round-trip per interaction.

    Anchoring: the raw Black-Scholes model rarely lands exactly on the
    contract's real current market price (model vs. reality drift is
    normal). Rather than showing a "now" P&L that visibly disagrees with
    the live price already shown elsewhere in the app, the whole grid is
    shifted by a constant dollar offset so the model's (today, current_spot)
    point exactly equals current_contract_price. This preserves the
    model's shape (decay curve, delta/gamma behavior across spot) while
    keeping the anchor point honest.

    dates run from `today` (defaults to date.today()) through
    `expiration_date` inclusive, one point per calendar day — matches the
    smooth daily decay in the reference Robinhood screenshots. The final
    date (expiration itself) always prices at pure intrinsic value, not
    the Black-Scholes formula (T=0 there is exact, not an approximation).
    """
    today = today or date.today()
    dte = max((expiration_date - today).days, 0)
    dates = [today + timedelta(days=i) for i in range(dte + 1)]

    half_range = current_spot * spot_range_pct
    if GRID_SPOT_POINTS == 1:
        spot_prices = [current_spot]
    else:
        step = (2 * half_range) / (GRID_SPOT_POINTS - 1)
        spot_prices = [
            current_spot - half_range + step * i for i in range(GRID_SPOT_POINTS)
        ]

    # Anchor offset: raw model price today at the current spot, vs. the
    # contract's actual current market price.
    years_now = dte / 365.0
    model_now_price = black_scholes_price(
        spot=current_spot,
        strike=strike,
        years_to_expiry=years_now,
        volatility=volatility,
        risk_free_rate=risk_free_rate,
        option_type=option_type,
    )
    anchor_offset = current_contract_price - model_now_price

    pnl: list[list[float]] = []
    for i, d in enumerate(dates):
        days_left = (expiration_date - d).days
        years_to_expiry = 0.0 if days_left <= 0 else days_left / 365.0
        row = []
        for spot in spot_prices:
            theo = black_scholes_price(
                spot=max(spot, 0.01),
                strike=strike,
                years_to_expiry=years_to_expiry,
                volatility=volatility,
                risk_free_rate=risk_free_rate,
                option_type=option_type,
            )
            # Only the anchor point's own drift is corrected, not a fresh
            # offset per cell — everywhere else the model's own shape
            # (decay, delta across spot) is trusted as-is. The expiration
            # column is intrinsic value by construction and deliberately
            # NOT anchored — real contracts converge to intrinsic value at
            # expiry regardless of today's live-quote drift.
            anchored = theo if days_left <= 0 else theo + anchor_offset
            row.append(round((anchored - cost_basis) * 100 * quantity, 2))
        pnl.append(row)

    max_loss = round(-cost_basis * 100 * quantity, 2)

    return {
        "dates": [d.isoformat() for d in dates],
        "spot_prices": [round(s, 2) for s in spot_prices],
        "pnl": pnl,
        "max_loss": max_loss,
        "risk_free_rate_used": risk_free_rate,
    }
