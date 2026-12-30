"""
Automatic runner structure-hold at TP2 (0.8.18, Kareem Dec 23 2026).

TREND_RIDER only. At the TP2 fill: time <= 11:30 ET, underlying on the
trade's side of VWAP, <= 0.35% from VWAP, composite re-scored STRONG
(>= +6), 9/21 EMA stack aligned when available. Pass -> trail/cascade/
BE off, technical invalidation LIVE, floor at the TP1 price, EOD still
closes. Fail -> existing trail/BE/cascade behavior unchanged.
"""
import logging
import os
import sys
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytz

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import account_risk  # noqa: E402
from services.strategy.exit_manager import ExitManager  # noqa: E402
from services.strategy.orb_engine import ORBEngine  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ET = pytz.timezone("America/New_York")
ORB = {"orh": 760.0, "orl": 755.0}
PASS_INPUTS = dict(
    underlying=765.0, vwap=764.0,                # CALL above VWAP, 0.13% away
    composite_total=8, composite_tier="STRONG",
    ema9=764.5, ema21=763.0,                     # stack aligned for a CALL
)


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _em(profile_key="TREND_RIDER", entry=1.00, qty=4, **over):
    profile = get_profile(profile_key, {
        "runner_mode": "trail", "runner_trail_pct": 0.20,
        "tp1_mult": 1.3, "tp2_mult": 1.6,
        "tp1_close_pct": 0.50, "tp2_close_pct": 0.35,
        "be_grace_seconds": 0, "sl_confirm_ticks": 2, **over,
    })
    em = ExitManager(entry, qty, ORB, "CALL", "15:58", profile, is_zero_dte=True)
    em._now = _Clock(ET.localize(datetime(2026, 12, 23, 10, 0)))
    em.entry_time = em._now()
    return em


def _tick(em, price, advance_s=0):
    if advance_s:
        em._now.t += timedelta(seconds=advance_s)
    a = em.evaluate(current_option_price=price, current_underlying_price=765.0)
    if a["type"] != "HOLD":
        em.update_qty(a["qty"])
    return a


def _to_tp2(em):
    """TP1 (+30%, sells 2) then TP2 (+60%, sells 1): 1 runner left,
    the live SPY RIDER shape."""
    _tick(em, 1.30)
    a = _tick(em, 1.30)
    assert a["reason"] == "TP1" and em.qty_remaining == 2
    a = _tick(em, 1.60)
    assert a["reason"] == "TP2" and em.qty_remaining == 1
    return em


def _decide(em, hour=10, minute=30, **over):
    inputs = {**PASS_INPUTS, **over}
    return em.decide_structure_hold(
        now_et=ET.localize(datetime(2026, 12, 23, hour, minute)), **inputs)


# ── enablement scope ─────────────────────────────────────────────────────

def test_structure_hold_default_on_trend_rider_only():
    assert get_profile("TREND_RIDER")["runner_structure_hold"] is True
    for key in ("SCALPER", "SL_10", "NO_STOP_LOSS", "REVERSAL", "MUSE_REVERSAL"):
        assert not get_profile(key).get("runner_structure_hold"), key


def test_disabled_profile_never_holds():
    em = _to_tp2(_em("SCALPER"))
    decision = _decide(em)
    assert decision["passed"] is False and decision["activated"] is False
    assert not em._structure_hold_active


# ── pass case ────────────────────────────────────────────────────────────

def test_pass_enters_structure_hold_with_tp1_floor_and_invalidation(caplog):
    em = _to_tp2(_em())
    with caplog.at_level(logging.INFO, logger="services.strategy.exit_manager"):
        decision = _decide(em)
    assert decision["passed"] and decision["activated"]
    assert all(v is True for v in decision["conditions"].values())
    assert em._structure_hold_active
    assert em._structure_hold_floor == pytest.approx(1.30)  # TP1 price
    # Invalidation tracker created + armed even though TREND_RIDER
    # normally runs with runner_exit_enabled off.
    assert em._runner_exit is not None and em._runner_exit.armed
    # Decision logged with inputs for later judging.
    assert "RUNNER_STRUCTURE_HOLD_DECISION" in caplog.text
    assert '"composite_total": 8' in caplog.text
    assert '"vwap_distance_pct": 0.1309' in caplog.text


def test_ema_unavailable_is_skipped_not_faked():
    em = _to_tp2(_em())
    decision = _decide(em, ema9=None, ema21=None)
    assert decision["conditions"]["ema_stack"] is None
    assert decision["activated"]


def test_trail_disabled_while_structure_hold_active():
    em = _to_tp2(_em())
    _decide(em)
    em.runner_trail = 1.50  # premium below the ratcheted trail floor
    a = _tick(em, 1.40, advance_s=120)  # past the 60s trail confirm
    assert a["type"] == "HOLD"
    assert em.qty_remaining == 1


def test_first_touch_of_tp1_no_longer_sells_the_runner():
    """0.8.21: the instant TP1 floor is gone — touching TP1 starts a clock
    (see test_runner_tp1_clock.py), it never sells."""
    em = _to_tp2(_em())
    _decide(em)
    for _ in range(4):
        a = _tick(em, 1.29)
        assert a["type"] == "HOLD", a
    assert em.qty_remaining == 1
    assert em._tp1_clock_start is not None


def test_tp1_clock_resets_confirm_counter_on_recovery():
    em = _to_tp2(_em())
    _decide(em)
    _tick(em, 1.29)
    assert em._tp1_clock_start is not None
    assert _tick(em, 1.45)["type"] == "HOLD"          # recovery < 15%: clock keeps running
    assert em._tp1_clock_start is not None
    assert _tick(em, 1.60)["type"] == "HOLD"          # > 15% above TP1 (1.495): cancelled
    assert em._tp1_clock_start is None


def test_invalidation_stays_live_during_structure_hold():
    em = _to_tp2(_em())
    _decide(em)
    # Closed 1m bar back inside the opening range (below ORH 760):
    # failed breakout, invalidation fires on its own.
    bar = SimpleNamespace(
        ts=ET.localize(datetime(2026, 12, 23, 10, 31)),
        open=761.0, high=761.5, low=758.5, close=759.0)
    fired = em.on_runner_bar(bar, zones=[], vwap=764.0)
    assert fired and fired["trigger"] == "orb_failed"
    a = _tick(em, 1.50)  # premium well above the TP1 floor
    assert a["type"] == "CLOSE_ALL" and a["reason"] == "RUNNER_INVALIDATION"


def test_eod_still_closes_structure_hold():
    em = _to_tp2(_em())
    _decide(em)
    em._now.t = ET.localize(datetime(2026, 12, 23, 15, 58))
    a = em.evaluate(current_option_price=2.50, current_underlying_price=770.0)
    assert a["type"] == "CLOSE_ALL" and a["reason"] == "EOD_CLOSE"


def test_manual_hold_overrides_structure_hold():
    em = _to_tp2(_em())
    _decide(em)
    em.apply_overrides(runner_hold_eod=True)
    assert not em._structure_hold_active
    # Premium through the old TP1 floor no longer sells (manual hold),
    # and invalidation is overridden too.
    assert _tick(em, 1.20)["type"] == "HOLD"


def test_restored_active_hold_from_profile_snapshot():
    # Restart path: exit_overrides snapshot carries active + a LEGACY
    # (0.8.18) floor — it must restore the hold but never re-arm the
    # instant TP1 floor.
    em = _em(runner_structure_hold_active=True, runner_structure_hold_floor=1.30)
    em.tp1_hit = True
    em.be_stop_active = True
    em.hard_stop = 1.00
    assert em._structure_hold_active
    assert em._runner_exit is not None  # invalidation tracker rebuilt
    for _ in range(3):
        assert _tick(em, 1.29)["type"] == "HOLD"


# ── fail cases: normal trail behavior unchanged ──────────────────────────

@pytest.mark.parametrize("over,hour,minute,failed", [
    (dict(), 11, 31, "time_le_1130"),                       # TP2 after 11:30
    (dict(underlying=763.0), 10, 30, "vwap_side"),          # CALL below VWAP
    (dict(underlying=768.0), 10, 30, "vwap_distance_le_035pct"),  # 0.52% away
    (dict(composite_total=5, composite_tier="MODERATE"), 10, 30, "composite_strong"),
    (dict(composite_total=None, composite_tier=None), 10, 30, "composite_strong"),
    (dict(vwap=None), 10, 30, "vwap_side"),
    (dict(ema9=762.0, ema21=763.0), 10, 30, "ema_stack"),   # stack against CALL
])
def test_each_fail_condition_leaves_normal_trail(over, hour, minute, failed):
    em = _to_tp2(_em())
    decision = _decide(em, hour=hour, minute=minute, **over)
    assert decision["passed"] is False and decision["activated"] is False
    assert decision["conditions"][failed] is False
    assert not em._structure_hold_active
    # Trail still manages the runner: below the ratcheted floor past the
    # confirm window (and below the TP1/TP2 midpoint that arms it).
    em.runner_trail = 1.50
    assert _tick(em, 1.40)["reason"] == "RUNNER_TRAIL_CONFIRMING"
    a = _tick(em, 1.40, advance_s=61)
    assert a["reason"] == "RUNNER_TRAIL_STOP"


def test_tp2_at_exactly_1130_can_hold():
    em = _to_tp2(_em())
    decision = _decide(em, hour=11, minute=30)
    assert decision["conditions"]["time_le_1130"] is True
    assert decision["activated"]


# ── engine hook at the TP2 fill ──────────────────────────────────────────

def test_engine_decides_and_persists_at_tp2_fill():
    account_risk.reset_for_tests()
    eng = ORBEngine.__new__(ORBEngine)
    eng.config = {"ticker": "SPY", "active": True}
    eng.ticker, eng.profile_key = "SPY", "TREND_RIDER"
    eng.profile = get_profile("TREND_RIDER")
    eng.strategy_id, eng.strategy_name, eng.paper = "s1", "SPY RIDER", True
    eng._tick_lock = threading.Lock()
    eng.debug, eng.logger, eng.notifier = MagicMock(), MagicMock(), MagicMock()
    eng._reset_session_state()
    eng.orh, eng.orl = ORB["orh"], ORB["orl"]
    eng.active_trade_id = "trade-1"
    eng._last_underlying_price = 765.0
    eng._live_session_vwap = lambda: 764.0
    eng._check_technicals_gate = lambda *a, **k: (
        True, False, {"mode": "composite",
                      "composite": {"total": 8, "tier": "STRONG"}})
    today = datetime.now(ET).date()
    bars = [SimpleNamespace(
        ts=ET.localize(datetime(today.year, today.month, today.day, 9, 30))
        + timedelta(minutes=i),
        close=760.0 + i * 0.2) for i in range(30)]  # rising: EMA9 > EMA21
    eng._hub = MagicMock()
    eng._hub.get_recent_bars = lambda ticker: bars
    eng._armed_levels_snapshot = lambda: None

    em = _to_tp2(_em())
    eng.exit_manager = em
    eng._active_trade_pnl, eng._active_trade_legs = 60.0, 1
    # TP2 fill finalize (partial close, runner remains). Clock is real
    # time here, so only assert the decision ran + persisted, not pass:
    # after 11:30 ET the time condition correctly fails.
    eng._finalize_exit({"type": "CLOSE_PARTIAL", "qty": 1, "reason": "TP2"},
                       "SPY261223C00765000", "CALL", 1, False, 765.0, 1.60, 1.00)
    assert em._structure_hold_decision is not None
    assert em._structure_hold_decision["composite_total"] == 8
    assert em._structure_hold_decision["ema9"] > em._structure_hold_decision["ema21"]
    patch = eng.logger.update_exit_levels.call_args.kwargs["exit_overrides_patch"]
    assert patch["runner_structure_hold_decision"] is em._structure_hold_decision
    emitted = " ".join(str(c) for c in eng.debug.emit.call_args_list)
    assert "Runner structure-hold at TP2" in emitted
