"""
0.8.17 — runner hold-to-EOD + LARGE-tier selection fix (Dec 15, 2026).

Tier: composite +12 with $1.73 extension ran MEDIUM contract params
because _enter_trade read the gate composite nested by direction while
the gate stores it flat (CodeRabbit F2, PR #128) — composite_total was
always None. Plus F1: standard selection returning None skipped the
budget-OTM retry entirely.

Hold: Kareem PATCHed the hard stop off mid-trade trying to hold the
runner; the 20% trail (a separate system) sold anyway. runner_hold_eod
is the explicit per-position override: post-TP1, trail/cascade/
invalidation/BE stop don't sell; EOD close and the outer floor still do.
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy.contract_selector import move_tier, select_contract  # noqa: E402
from services.strategy.exit_manager import ExitManager  # noqa: E402
from services.strategy.orb_engine import composite_total_from_gate  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ET = pytz.timezone("America/New_York")
ORB = {"orh": 701.77, "orl": 699.68}


# ── F2: flat composite read ─────────────────────────────────────────────

def test_composite_total_reads_flat_gate_shape():
    gate = {"composite": {"direction": "PUT", "total": 12, "rows": []}}
    assert composite_total_from_gate(gate, "PUT") == 12


def test_composite_total_missing_is_none():
    assert composite_total_from_gate(None, "PUT") is None
    assert composite_total_from_gate({}, "PUT") is None
    assert composite_total_from_gate({"composite": {}}, "CALL") is None
    # MUSE-shaped snapshot (no composite key) stays None -> MEDIUM.
    assert composite_total_from_gate({"muse": {"score": 9}}, "PUT") is None


def test_composite_total_nested_fallback():
    gate = {"composite": {"PUT": {"total": 11}}}
    assert composite_total_from_gate(gate, "PUT") == 11


@pytest.mark.parametrize("composite,trigger,level,direction,expected", [
    (12, 697.95, 699.68, "PUT", "LARGE"),    # Dec 15 trade: +12, ext $1.73
    (10, 698.68, 699.68, "PUT", "LARGE"),    # boundary: +10, ext $1.00
    (12, 699.00, 699.68, "PUT", "MEDIUM"),   # strong but ext only $0.68
    (9, 697.95, 699.68, "PUT", "MEDIUM"),    # extension without composite
    (5, 699.20, 699.68, "PUT", "SMALL"),     # MODERATE leans near-ATM
    (6, 699.20, 699.68, "PUT", "MEDIUM"),
    (None, 697.95, 699.68, "PUT", "MEDIUM"),  # no composite -> unchanged
])
def test_move_tier_matrix(composite, trigger, level, direction, expected):
    assert move_tier(composite, trigger, level, direction) == expected


def _contract(ask):
    return SimpleNamespace(
        latest_quote=SimpleNamespace(ask_price=ask, bid_price=ask - 0.05),
        greeks=None,
    )


def _put_chain(rows):
    return {f"SPY261215P{int(s * 1000):08d}": _contract(a) for s, a in rows}


class _FakeClient:
    def __init__(self, chain):
        self._chain = chain

    def get_option_chain(self, _request):
        return self._chain


def test_dec15_levels_large_picks_further_otm_than_medium():
    # Offset is anchored to the BREAKOUT LEVEL, not spot: at Dec 15's
    # ORL $699.68 the LARGE window [2.00, 3.50] is strikes 696.18-697.68
    # and MEDIUM [1.25, 2.50] is 697.18-698.43. With trigger $698.60
    # (extension $1.08) LARGE leans to the 697P, MEDIUM takes the 698P.
    # (At the actual Dec 15 trigger $697.95 both windows contain only
    # the 697P — the tier fix alone would not have changed that strike;
    # see audit. The regression that matters is composite reaching the
    # selector at all.)
    chain = _put_chain([(698, 2.60), (697, 2.14), (696, 1.72)])
    profile = get_profile("TREND_RIDER")
    medium = select_contract("SPY", "PUT", 698.60, 701.77, 699.68, {},
                             _FakeClient(chain), profile, composite_total=None)
    large = select_contract("SPY", "PUT", 698.60, 701.77, 699.68, {},
                            _FakeClient(chain), profile, composite_total=12)
    assert medium["strike"] == 698.0
    assert large["strike"] == 697.0
    assert large["ask"] < medium["ask"]


# ── F1: budget retry reachable when standard selection is None ─────────

def test_budget_selector_replays_coderabbit_example():
    # PUT trigger $733.00, ORL $735.47, buying power $200: 734P $2.50 is
    # ITM vs live, 733P $1.50 is $0.00 OTM vs live — standard selection
    # returns None (live-OTM minimum); budget mode must still find 733P.
    chain = _put_chain([(734, 2.50), (733, 1.50)])
    profile = get_profile("TREND_RIDER")
    standard = select_contract("SPY", "PUT", 733.00, 739.77, 735.47, {},
                               _FakeClient(chain), profile)
    assert standard is None
    budget = select_contract("SPY", "PUT", 733.00, 739.77, 735.47, {},
                             _FakeClient(chain), profile,
                             budget_mode=True, budget_max_ask=2.00,
                             budget_fib_level="1.0")
    assert budget is not None
    assert budget["strike"] == 733.0


# ── Runner hold-to-EOD ──────────────────────────────────────────────────

class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _em(entry=2.22, qty=4, **over):
    profile = get_profile("TREND_RIDER", {
        "runner_mode": "trail", "runner_trail_pct": 0.20,
        "tp1_mult": 1.3, "tp2_mult": 1.6,
        "tp1_close_pct": 0.25, "tp2_close_pct": 0.25,
        "be_grace_seconds": 0, **over,
    })
    em = ExitManager(entry, qty, ORB, "PUT", "15:58", profile,
                     is_zero_dte=True)
    em._now = _Clock(ET.localize(datetime(2026, 12, 15, 10, 0)))
    em.entry_time = em._now()
    return em


def _tick(em, price, advance_s=0):
    if advance_s:
        em._now.t += timedelta(seconds=advance_s)
    a = em.evaluate(current_option_price=price, current_underlying_price=697.0)
    if a["type"] != "HOLD":
        em.update_qty(a["qty"])
    return a


def _to_runner(em):
    """TP1 + TP2 filled, 2 runners left (Dec 15 shape)."""
    _tick(em, 2.91)
    a = _tick(em, 2.91)
    assert a["reason"] == "TP1"
    a = _tick(em, 3.60)          # through TP2 level 3.552
    assert a["reason"] == "TP2"
    assert em.qty_remaining == 2


def test_hold_on_trail_and_be_do_not_sell_runner():
    em = _em()
    _to_runner(em)
    changed = em.apply_overrides(runner_hold_eod=True)
    assert changed["runner_hold_eod"] is True
    # Bounce: premium collapses through trail floor AND breakeven.
    for price in (2.70, 2.40, 2.22, 1.90, 1.60):
        a = _tick(em, price, advance_s=120)
        assert a["type"] == "HOLD", (price, a)
    assert em.qty_remaining == 2


def test_hold_off_rearms_trail_from_peak():
    em = _em()
    _to_runner(em)               # peak >= 3.60
    em.apply_overrides(runner_hold_eod=True)
    _tick(em, 2.70, advance_s=120)
    em.apply_overrides(runner_hold_eod=False)
    # Floor re-armed at peak x 0.8 (>= 2.88); price 2.70 is below it,
    # fresh 60s confirm, then one contract sells.
    a = _tick(em, 2.70)
    assert a["reason"] == "RUNNER_TRAIL_CONFIRMING"
    a = _tick(em, 2.65, advance_s=61)   # past the 60s trail confirm
    assert a["reason"] == "RUNNER_TRAIL_STOP"
    assert em.qty_remaining == 1


def test_hold_on_outer_floor_still_sells():
    # Floor is a separate toggle: hold does not disable it.
    em = _em(sl_outer_floor_pct=0.50, sl_floor_enabled=True)
    _to_runner(em)
    em.apply_overrides(runner_hold_eod=True)
    a = _tick(em, 1.10, advance_s=60)   # below 2.22 x 0.5 = 1.11
    assert a["reason"] == "HARD_STOP_FLOOR"
    assert a["type"] == "CLOSE_ALL"


def test_hold_on_eod_close_still_fires():
    em = _em()
    _to_runner(em)
    em.apply_overrides(runner_hold_eod=True)
    em._now.t = ET.localize(datetime(2026, 12, 15, 15, 58))
    a = _tick(em, 2.50)
    assert a["reason"] == "EOD_CLOSE"


def test_hold_pre_tp1_hard_stop_still_protects():
    em = _em(sl_grace_enabled=False)
    em.apply_overrides(runner_hold_eod=True)
    # Below hard stop 2.22 x 0.7 = 1.554, sl_confirm_ticks=2.
    _tick(em, 1.50)
    a = _tick(em, 1.50)
    assert a["reason"] == "HARD_STOP"


def test_hold_survives_profile_roundtrip():
    # Persisted exit_overrides -> get_profile must not drop the key.
    profile = get_profile("TREND_RIDER", {"runner_hold_eod": True})
    assert profile["runner_hold_eod"] is True
    em = _em(runner_hold_eod=True)
    assert em.to_dict()["runner_hold_eod"] is True


# ── PR #139 CodeRabbit findings ─────────────────────────────────────────

def test_budget_retry_rejects_itm_only_chain():
    # PUT trigger $733.00: every affordable strike is ITM vs live price.
    # Budget mode must return None, never buy ITM (finding 1).
    chain = _put_chain([(734, 1.50), (735, 1.90)])
    profile = get_profile("TREND_RIDER")
    budget = select_contract("SPY", "PUT", 733.00, 739.77, 735.47, {},
                             _FakeClient(chain), profile,
                             budget_mode=True, budget_max_ask=2.00,
                             budget_fib_level="1.0")
    assert budget is None


def test_budget_retry_prefers_otm_over_nearer_itm():
    # 734P sits nearer the fib anchor but is ITM vs trigger $733.00;
    # the OTM 732P must win in both strict and fallback paths.
    chain = _put_chain([(734, 1.50), (732, 1.20)])
    profile = get_profile("TREND_RIDER")
    budget = select_contract("SPY", "PUT", 733.00, 739.77, 735.47,
                             {"dn_1.0": 734.0},
                             _FakeClient(chain), profile,
                             budget_mode=True, budget_max_ask=2.00,
                             budget_fib_level="1.0")
    assert budget is not None
    assert budget["strike"] == 732.0


def test_budget_retry_call_rejects_itm():
    # CALL mirror: strike below trigger is ITM.
    chain = {f"SPY261215C{int(s * 1000):08d}": _contract(a)
             for s, a in [(732, 1.50), (731, 1.90)]}
    profile = get_profile("TREND_RIDER")
    budget = select_contract("SPY", "CALL", 733.00, 730.53, 724.23, {},
                             _FakeClient(chain), profile,
                             budget_mode=True, budget_max_ask=2.00,
                             budget_fib_level="1.0")
    assert budget is None


def test_validate_before_mutate_hold_plus_sl_reenable():
    # Finding 5 exact payload: hold on + SL re-enable with no stop price
    # must raise AND leave hold/timers untouched.
    em = _em()
    _to_runner(em)
    em.apply_overrides(sl_enabled=False)
    assert em.hard_stop == 0.0
    with pytest.raises(ValueError, match="stop-loss price"):
        em.apply_overrides(runner_hold_eod=True, sl_enabled=True)
    assert em._runner_hold_eod is False
    # Valid hold-only request still succeeds.
    changed = em.apply_overrides(runner_hold_eod=True)
    assert changed["runner_hold_eod"] is True


def test_validate_before_mutate_tp_reenable():
    em = _em()
    em.apply_overrides(tp_enabled=False)
    em.tp1 = em.entry_premium  # no valid TP1 to re-enable with
    with pytest.raises(ValueError, match="TP1 price"):
        em.apply_overrides(runner_hold_eod=True, tp_enabled=True)
    assert em._runner_hold_eod is False


def test_hold_on_clears_be_countdown_and_route_persists_clear():
    # Finding 4: in-memory clear + route persists be_grace_start=None so
    # recovery cannot resurrect the countdown (source-level check on the
    # PATCH path, mirroring be_grace_cancelled handling).
    em = _em(be_grace_seconds=60)
    _to_runner(em)
    em._be_grace_start = em._now()
    em.apply_overrides(runner_hold_eod=True)
    assert em._be_grace_start is None
    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "routes", "strategy_routes.py")).read()
    hold_block = src.split('if "runner_hold_eod" in changed:')[1].split('if "sl_stock_price"')[0]
    assert 'exit_overrides_patch["be_grace_start"] = None' in hold_block
