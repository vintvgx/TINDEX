"""
0.8.21 — final-runner exemption + TP1-clock exit (Kareem, Dec 30 2026).

Dec 30 SPY RIDER 734P x4 @ $0.44: TP1/TP2 at $0.725, structure-hold
active with 2 left; at 12:16 confluence invalidation sold BOTH at $2.19
and premium never came back near TP1 ($0.572). One of the two was a
managed contract, one the final runner — confluence must sell only the
managed one, and the runner's own exit is the TP1 clock (25 min at/below
TP1 AND 5 consecutive wrong-side-of-VWAP 5m closes), never premium alone.

Run from api/: python -m pytest tests/test_runner_tp1_clock.py
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.exit_manager import ExitManager  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ET = pytz.timezone("America/New_York")
ORB = {"orh": 740.0, "orl": 735.0}      # PUT breakout is below ORL 735
VWAP = 730.0                             # PUT: wrong side is a close ABOVE it
T0 = ET.localize(datetime(2026, 12, 30, 10, 32))


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _hold_em(qty=2, direction="PUT", entry=1.00, **over):
    """Post-TP1 runner with structure-hold active: entry 1.00 -> TP1 1.30,
    original stop 0.70 (30%), -50% outer floor 0.50, BE stop at 1.00."""
    profile = get_profile("TREND_RIDER", {
        "tp1_mult": 1.3, "tp2_mult": 1.6, "be_grace_seconds": 0,
        "sl_confirm_ticks": 2, **over})
    em = ExitManager(entry, 4, ORB, direction, "15:58", profile, is_zero_dte=True)
    em._now = _Clock(T0)
    em.entry_time = T0
    em.tp1_hit = em.tp2_hit = True
    em.qty_remaining = qty
    em.mark_breakeven(entry)
    em._activate_structure_hold()
    return em


def _tick(em, price, advance_s=0):
    if advance_s:
        em._now.t += timedelta(seconds=advance_s)
    return em.evaluate(current_option_price=price, current_underlying_price=731.0)


def _close_bar(minute_of_day_offset, close, vwap=VWAP, high=None, low=None):
    """A 1m bar whose end lands on a 5m boundary (start minute % 5 == 4),
    i.e. the bar that closes a 5-minute candle. offset = n-th 5m candle."""
    ts = ET.localize(datetime(2026, 12, 30, 10, 34)) + timedelta(minutes=5 * minute_of_day_offset)
    return SimpleNamespace(ts=ts, open=close, high=high or close + 0.1,
                           low=low or close - 0.1, close=close)


def _feed_5m(em, closes, start=0, vwap=VWAP, clock_vwap=VWAP):
    for i, c in enumerate(closes):
        em.on_runner_bar(_close_bar(start + i, c), zones=[], vwap=vwap, clock_vwap=clock_vwap)


WRONG = [731.0, 731.5, 732.0, 731.2, 731.8]     # PUT: all above VWAP 730
RIGHT = [728.0, 727.5, 728.2, 727.9, 728.4]     # PUT: trend side


def _run_clock(em, price, seconds, step=60):
    """Tick at `price` for `seconds`, returning the last action."""
    a = None
    for _ in range(0, seconds, step):
        a = _tick(em, price, advance_s=step)
        if a["type"] != "HOLD":
            return a
    return a


# ── 1. Final runner exempt from confluence invalidation ─────────────────────

def test_dec30_replay_qty2_confluence_sells_one_keeps_runner():
    em = _hold_em(qty=2)
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    a = _tick(em, 1.50)
    assert (a["type"], a["qty"], a["reason"]) == ("CLOSE_PARTIAL", 1, "RUNNER_INVALIDATION")
    assert a["type"] != "CLOSE_ALL"
    em.update_qty(a["qty"])
    assert em.qty_remaining == 1
    # Spent: it neither re-fires nor sells the runner on the next ticks.
    for _ in range(3):
        assert _tick(em, 1.50)["type"] == "HOLD"


def test_qty1_confluence_fire_is_a_hold():
    em = _hold_em(qty=1)
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    a = _tick(em, 1.50)
    assert a["type"] == "HOLD" and em.qty_remaining == 1
    assert em.runner_exit_sell_qty() == 0


def test_qty1_orb_failed_is_a_clear_reversal_and_sells():
    em = _hold_em(qty=1)
    # PUT: close back above ORL 735 (+buffer) = failed breakout.
    fired = em.on_runner_bar(_close_bar(0, 736.5), zones=[], vwap=VWAP, clock_vwap=VWAP)
    assert fired and fired["trigger"] == "orb_failed"
    a = _tick(em, 1.50)
    assert (a["type"], a["qty"], a["reason"]) == ("CLOSE_ALL", 1, "RUNNER_INVALIDATION")


def test_orb_failed_after_a_spent_confluence_still_sells_the_runner():
    em = _hold_em(qty=2)
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    a = _tick(em, 1.50)
    em.update_qty(a["qty"])                              # managed contract sold
    assert em.qty_remaining == 1
    fired = em.on_runner_bar(_close_bar(0, 736.5), zones=[], vwap=VWAP, clock_vwap=VWAP)
    assert fired and fired["trigger"] == "orb_failed"
    assert _tick(em, 1.50)["type"] == "CLOSE_ALL"


def test_orb_failed_with_two_left_sells_everything():
    em = _hold_em(qty=2)
    em.on_runner_bar(_close_bar(0, 736.5), zones=[], vwap=VWAP, clock_vwap=VWAP)
    a = _tick(em, 1.50)
    assert (a["type"], a["qty"]) == ("CLOSE_ALL", 2)


def test_profile_enabled_invalidation_also_spares_the_final_runner():
    # Not a structure-hold position: runner_exit_enabled alone.
    profile = get_profile("TREND_RIDER", {"runner_exit_enabled": True, "tp1_mult": 1.3})
    em = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    em._now = _Clock(T0)
    em.tp1_hit = True
    em.qty_remaining = 1
    em.mark_breakeven(1.00)
    em._runner_exit.arm()
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    assert not em._structure_hold_active
    assert _tick(em, 1.50)["type"] == "HOLD"


def test_manual_hold_to_eod_unchanged_invalidation_off():
    em = _hold_em(qty=2)
    em.apply_overrides(runner_hold_eod=True)
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    assert _tick(em, 1.50)["type"] == "HOLD"


# ── 2. TP1 clock ─────────────────────────────────────────────────────────────

def test_touching_tp1_starts_a_clock_and_never_sells():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)                                   # evidence already there
    a = _tick(em, 1.30)                                   # first touch
    assert a["type"] == "HOLD" and em._tp1_clock_start is not None
    assert _tick(em, 1.29, advance_s=60)["type"] == "HOLD"
    assert _tick(em, 1.29, advance_s=60)["type"] == "HOLD"


def test_clock_cancels_when_premium_re_asserts_above_15pct():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)
    _tick(em, 1.29)
    assert em._tp1_clock_start is not None
    _tick(em, 1.45, advance_s=300)                        # +11.5%: still running
    assert em._tp1_clock_start is not None
    _tick(em, 1.50, advance_s=300)                        # +15.4% over TP1 1.30: cancelled
    assert em._tp1_clock_start is None
    # Fresh clock: 25 minutes is counted from the NEW touch, not the old.
    a = _run_clock(em, 1.29, 24 * 60)
    assert a["type"] == "HOLD"


def test_theta_case_25min_below_tp1_but_closes_trend_side_holds():
    em = _hold_em(qty=2)
    _feed_5m(em, RIGHT)
    a = _run_clock(em, 1.10, 40 * 60)                     # well past 25 minutes
    assert a["type"] == "HOLD" and em.qty_remaining == 2
    assert em._tp1_clock_start is not None                # clock expired, not fired


def test_clock_fires_after_25min_plus_5_wrong_side_closes():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)
    a = _run_clock(em, 1.10, 24 * 60)
    assert a["type"] == "HOLD"                            # clock not yet up
    a = _run_clock(em, 1.10, 3 * 60)
    assert (a["type"], a["qty"], a["reason"]) == ("CLOSE_ALL", 2, "RUNNER_TP1_CLOCK")


def test_four_wrong_closes_is_not_enough_and_a_right_side_close_resets():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG[:4])
    assert _run_clock(em, 1.10, 30 * 60)["type"] == "HOLD"
    _feed_5m(em, [728.0], start=4)                        # right side: streak resets
    assert em._vwap_wrong_closes == []
    _feed_5m(em, WRONG[:4], start=5)
    assert _run_clock(em, 1.10, 5 * 60)["type"] == "HOLD"
    _feed_5m(em, [731.5], start=9)                        # fifth in a row
    assert _run_clock(em, 1.10, 3 * 60)["reason"] == "RUNNER_TP1_CLOCK"


def test_only_5m_boundary_bars_count_and_call_side_is_mirrored():
    em = _hold_em(qty=2, direction="CALL")
    mid = SimpleNamespace(ts=ET.localize(datetime(2026, 12, 30, 10, 33)),
                          open=728.0, high=728.1, low=727.9, close=728.0)
    em.on_runner_bar(mid, zones=[], vwap=VWAP, clock_vwap=VWAP)            # not a 5m close
    assert em._vwap_wrong_closes == []
    em.on_runner_bar(_close_bar(0, 728.0), zones=[], vwap=VWAP, clock_vwap=VWAP)   # CALL below VWAP = wrong
    assert len(em._vwap_wrong_closes) == 1
    em.on_runner_bar(_close_bar(1, 731.0), zones=[], vwap=VWAP, clock_vwap=VWAP)   # above = right side
    assert em._vwap_wrong_closes == []


def test_unknown_vwap_changes_nothing():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG[:3])
    em.on_runner_bar(_close_bar(3, 728.0), zones=[], vwap=None, clock_vwap=None)
    assert len(em._vwap_wrong_closes) == 3


def test_clock_decisions_are_logged(caplog):
    import logging
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)
    with caplog.at_level(logging.INFO, logger="services.strategy.exit_manager"):
        _tick(em, 1.29)
        _run_clock(em, 1.29, 27 * 60)
    assert "RUNNER_TP1_CLOCK_STARTED" in caplog.text
    assert "RUNNER_TP1_CLOCK_FIRE" in caplog.text and '"vwap_side": "wrong"' in caplog.text
    assert '"close": 731.0' in caplog.text               # the five closes are in the line
    em2 = _hold_em(qty=2)
    with caplog.at_level(logging.INFO, logger="services.strategy.exit_manager"):
        caplog.clear()
        _tick(em2, 1.29)
        _tick(em2, 1.55, advance_s=60)
    assert "RUNNER_TP1_CLOCK_CANCELLED" in caplog.text


# ── 3. Backstops ─────────────────────────────────────────────────────────────

def test_breakeven_stop_stays_suspended_and_original_stop_is_the_backstop():
    em = _hold_em(qty=2)
    assert em.hard_stop == pytest.approx(1.00)            # BE moved...
    assert em._runner_sl_level() == pytest.approx(0.70)   # ...original stop kept
    assert _tick(em, 0.95)["type"] == "HOLD"              # below BE, above orig stop
    assert _tick(em, 0.95)["type"] == "HOLD"


def test_original_stop_breach_starts_grace_recovery_cancels_expiry_sells():
    em = _hold_em(qty=2)
    assert _tick(em, 0.69)["type"] == "HOLD"              # confirm tick 1
    a = _tick(em, 0.69)
    assert a["reason"] == "RUNNER_SL_GRACE" and em._runner_sl_grace_start is not None
    # Recovery held for the profile's 60s window cancels it.
    _tick(em, 0.85, advance_s=10)                         # recovery window opens
    assert em._runner_sl_grace_start is not None
    _tick(em, 0.85, advance_s=30)                         # 30s into it: still pending
    assert em._runner_sl_grace_start is not None
    _tick(em, 0.85, advance_s=31)                         # held 61s: cancelled
    assert em._runner_sl_grace_start is None
    # New breach -> fresh 15 minutes; expiry sells everything left.
    _tick(em, 0.69)
    _tick(em, 0.69)
    assert _tick(em, 0.69, advance_s=14 * 60)["reason"] == "RUNNER_SL_GRACE"
    a = _tick(em, 0.69, advance_s=61)
    assert (a["type"], a["qty"], a["reason"]) == ("CLOSE_ALL", 2, "RUNNER_ORIGINAL_STOP")


def test_outer_floor_sells_immediately_inside_grace_and_clock():
    em = _hold_em(qty=2)
    _tick(em, 0.69)
    _tick(em, 0.69)                                       # grace running
    _tick(em, 1.29)                                       # (clock too, via a bounce)
    a = _tick(em, 0.49, advance_s=60)                     # -51%: floor
    assert a["type"] == "CLOSE_ALL" and a["reason"] == "HARD_STOP_FLOOR"


def test_user_stock_stop_still_applies_and_owns_the_premium_stop_slot():
    em = _hold_em(qty=2)
    em._sl_stock = 729.0
    assert _tick(em, 0.60)["type"] == "HOLD"              # premium stop not live
    assert em._runner_sl_grace_start is None


def test_eod_still_closes():
    em = _hold_em(qty=2)
    em._now.t = ET.localize(datetime(2026, 12, 30, 15, 58))
    assert _tick(em, 1.50)["reason"] == "EOD_CLOSE"


def test_original_stop_is_not_overwritten_by_the_breakeven_move():
    profile = get_profile("TREND_RIDER", {"runner_orig_stop": 0.66})
    em = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    assert em._orig_stop == pytest.approx(0.66)            # persisted value wins
    em.mark_breakeven(1.00)
    assert em._runner_sl_level() == pytest.approx(0.70)    # live pre-TP1 stop (BE guard)
    em2 = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    em2._be_guard = None                                   # restored w/o a guard
    assert em2._runner_sl_level() == pytest.approx(0.66)


def test_entry_persists_the_original_stop():
    import inspect
    assert '"runner_orig_stop"' in inspect.getsource(oe.ORBEngine)


# ── 4. Persistence / restart ────────────────────────────────────────────────

def test_restart_mid_clock_restores_clock_streak_and_sl_grace():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)
    _tick(em, 1.29)
    _tick(em, 0.69)
    _tick(em, 0.69)
    state = em.runner_persist_state()
    assert state["runner_tp1_clock_start"] and state["runner_sl_grace_start"]
    assert len(state["runner_vwap_wrong_closes"]) == 5

    profile = get_profile("TREND_RIDER", {
        "tp1_mult": 1.3, "tp2_mult": 1.6, "be_grace_seconds": 0, "sl_confirm_ticks": 2,
        "runner_structure_hold_active": True, "runner_orig_stop": 0.70, **state})
    r = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    r._now = _Clock(T0 + timedelta(minutes=26))
    r.tp1_hit = r.tp2_hit = True
    r.qty_remaining = 2
    r.be_stop_active = True
    r.hard_stop = 1.00
    assert r._structure_hold_active
    assert r._tp1_clock_start == em._tp1_clock_start
    assert len(r._vwap_wrong_closes) == 5
    assert r._runner_sl_grace_start == em._runner_sl_grace_start
    # Resumes mid-clock: back at TP1 after 26 min -> fires, no fresh 25 min.
    r.evaluate(1.29, 731.0)
    a = r.evaluate(1.29, 731.0)
    assert a["reason"] == "RUNNER_TP1_CLOCK"


def test_garbage_persisted_state_does_not_crash_construction():
    profile = get_profile("TREND_RIDER", {
        "runner_structure_hold_active": True, "runner_tp1_clock_start": "not-a-date",
        "runner_vwap_wrong_closes": "nope", "runner_sl_grace_start": 12})
    em = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    assert em._tp1_clock_start is None and em._vwap_wrong_closes == []


def test_legacy_tp1_floor_snapshot_does_not_rearm_the_instant_floor():
    profile = get_profile("TREND_RIDER", {
        "tp1_mult": 1.3, "tp2_mult": 1.6, "be_grace_seconds": 0, "sl_confirm_ticks": 2,
        "runner_structure_hold_active": True, "runner_structure_hold_floor": 1.30})
    em = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)
    em._now = _Clock(T0)
    em.tp1_hit = em.tp2_hit = True
    em.qty_remaining = 1
    em.be_stop_active = True
    em.hard_stop = 1.00
    for _ in range(5):
        assert em.evaluate(1.20, 731.0)["type"] == "HOLD"


def test_manual_hold_clears_clock_and_grace_state():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG)
    _tick(em, 1.29)
    em.apply_overrides(runner_hold_eod=True)
    assert em._tp1_clock_start is None and em._vwap_wrong_closes == []
    assert not em._structure_hold_active


def test_engine_persists_runner_state_only_on_change():
    em = _hold_em(qty=2)
    calls = []
    fake = SimpleNamespace(
        exit_manager=em, active_trade_id="t1",
        logger=SimpleNamespace(update_exit_levels=lambda **kw: calls.append(kw) or True))
    oe.ORBEngine._persist_runner_state(fake)
    oe.ORBEngine._persist_runner_state(fake)              # unchanged -> no second write
    assert len(calls) == 1
    _tick(em, 1.29)
    oe.ORBEngine._persist_runner_state(fake)
    assert len(calls) == 2
    assert calls[1]["exit_overrides_patch"]["runner_tp1_clock_start"]


def test_to_dict_exposes_clock_and_original_stop():
    em = _hold_em(qty=2)
    _tick(em, 1.29)
    sh = em.to_dict()["runner_structure_hold"]
    assert sh["clock"]["started_at"] and sh["clock"]["closes_needed"] == 5
    assert sh["original_stop"] == pytest.approx(0.70)


# ═══ 0.8.22 — CodeRabbit follow-ups from PR #150 (issue #151) ══════════════

from unittest.mock import MagicMock  # noqa: E402


def _fire_clock(em, hub_vwap, session_vwap, closes=WRONG):
    _tick(em, 1.29)                                   # TP1 touched -> clock starts
    em._now.t += timedelta(minutes=26)
    _feed_5m(em, closes, vwap=hub_vwap, clock_vwap=session_vwap)
    return _run_clock(em, 1.29, 180, step=60)


# 1. TP1 clock uses the per-bar SESSION VWAP, never the hub-status one ────────

def test_clock_follows_session_vwap_when_hub_vwap_disagrees_would_clear():
    # Hub VWAP 735 would call 731 closes "right side" for a PUT; the true
    # session VWAP is 730, so they ARE wrong-side -> the clock fires.
    a = _fire_clock(_hold_em(qty=2), hub_vwap=735.0, session_vwap=730.0)
    assert (a["type"], a["reason"]) == ("CLOSE_ALL", "RUNNER_TP1_CLOCK")


def test_clock_follows_session_vwap_when_hub_vwap_would_fire():
    # Hub VWAP 725 would call 731 closes wrong-side; the session VWAP is
    # 733, so they are on the trend side -> never fires.
    em = _hold_em(qty=2)
    a = _fire_clock(em, hub_vwap=725.0, session_vwap=733.0)
    assert a["type"] == "HOLD" and em._vwap_wrong_closes == []


def test_hub_vwap_alone_never_feeds_the_clock():
    em = _hold_em(qty=2)
    _feed_5m(em, WRONG, vwap=725.0, clock_vwap=None)
    assert em._vwap_wrong_closes == []


def test_callable_clock_vwap_resolved_only_on_5m_closes():
    em = _hold_em(qty=2)
    calls = []
    em.on_runner_bar(SimpleNamespace(ts=ET.localize(datetime(2026, 12, 30, 10, 33)),
                                     open=731, high=732, low=730, close=731.0),
                     zones=[], clock_vwap=lambda: calls.append(1) or VWAP)
    assert calls == []
    em.on_runner_bar(_close_bar(0, 731.0), zones=[], clock_vwap=lambda: calls.append(1) or VWAP)
    assert calls == [1] and len(em._vwap_wrong_closes) == 1


def test_restart_mid_clock_still_confirms_with_hub_vwap_none():
    em = _hold_em(qty=2)
    _tick(em, 1.29)
    em._now.t += timedelta(minutes=10)
    _feed_5m(em, WRONG[:3])
    patch = em.runner_persist_state()
    profile = get_profile("TREND_RIDER", {
        "tp1_mult": 1.3, "tp2_mult": 1.6, "be_grace_seconds": 0, "sl_confirm_ticks": 2,
        "runner_structure_hold_active": True, "runner_orig_stop": 0.70, **patch})
    r = ExitManager(1.00, 4, ORB, "PUT", "15:58", profile, is_zero_dte=True)   # fresh process
    r._now = _Clock(em._now.t)
    r.tp1_hit = r.tp2_hit = True
    r.qty_remaining = 2
    r.be_stop_active = True
    r.hard_stop = 1.00
    assert r._tp1_clock_start == em._tp1_clock_start and len(r._vwap_wrong_closes) == 3
    r._now.t += timedelta(minutes=16)
    # hub VWAP is None after a restart; the session VWAP comes from bars.
    _feed_5m(r, WRONG[3:], start=3, vwap=None, clock_vwap=VWAP)
    a = _run_clock(r, 1.29, 180)
    assert (a["type"], a["reason"]) == ("CLOSE_ALL", "RUNNER_TP1_CLOCK")


def _bars(n, px=731.0, vol=100, start=(9, 30)):
    t0 = ET.localize(datetime(2026, 12, 30, *start))
    return [SimpleNamespace(ts=t0 + timedelta(minutes=i), close=px + i * 0.1, volume=vol)
            for i in range(n)]


def _engine_for_vwap(hub_bars, rest_bars=None, rest_raises=False):
    fake = SimpleNamespace(ticker="SPY", _hub=SimpleNamespace(get_recent_bars=lambda t: hub_bars))
    fake._compute_vwap = oe.ORBEngine._compute_vwap
    if rest_raises:
        def _get(req):
            raise RuntimeError("alpaca down")
    else:
        def _get(req):
            return SimpleNamespace(data={"SPY": [
                SimpleNamespace(close=b.close, volume=b.volume, timestamp=b.ts) for b in (rest_bars or [])]})
    fake.stock_client = SimpleNamespace(get_stock_bars=_get)
    return fake


def test_engine_session_vwap_uses_full_session_hub_bars():
    bars = _bars(20)
    fake = _engine_for_vwap(bars)
    v = oe.ORBEngine._clock_session_vwap(fake, bars[-1])
    assert v == pytest.approx(sum(b.close for b in bars) / 20, abs=1e-3)


def test_engine_session_vwap_falls_back_to_rest_when_hub_lost_the_open():
    full = _bars(60)
    truncated = full[30:]                              # hub buffer rolled past 09:30
    fake = _engine_for_vwap(truncated, rest_bars=full)
    v = oe.ORBEngine._clock_session_vwap(fake, full[-1])
    assert v == pytest.approx(sum(b.close for b in full) / 60, abs=1e-3)


def test_engine_session_vwap_none_when_unavailable():
    full = _bars(60)
    fake = _engine_for_vwap(full[30:], rest_raises=True)
    assert oe.ORBEngine._clock_session_vwap(fake, full[-1]) is None


# 2. Preserve-one floor through the executor ──────────────────────────────────

def _exec_fake(em, ladder_fill=0):
    fake = MagicMock()
    fake.exit_manager = em
    fake.trade_taken = True
    fake.strategy_name, fake.profile_key = "S", "TREND_RIDER"
    fake.contract_symbol, fake.position = "SPY261230P00734000", "PUT"
    fake._ladder_reserved.return_value = 0
    ladder = MagicMock()
    ladder.has_working.return_value = True

    def _cancel(_cb):
        if ladder_fill:
            em.update_qty(ladder_fill)                # concurrent fill booked during cancel
        return []
    ladder.cancel_all.side_effect = _cancel
    fake.limit_orders = ladder
    return fake


def _confluence_action(em):
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    return _tick(em, 1.50)


def test_ladder_fill_during_cancel_cannot_sell_the_final_runner():
    em = _hold_em(qty=2)
    a = _confluence_action(em)
    assert (a["type"], a["qty"], a.get("preserve")) == ("CLOSE_PARTIAL", 1, 1)
    fake = _exec_fake(em, ladder_fill=1)              # the other contract fills meanwhile
    oe.ORBEngine._handle_exit_action(fake, a, 731.0, 1.50)
    fake.trading_client.submit_order.assert_not_called()
    assert em.qty_remaining == 1


def test_confluence_partial_still_sells_one_when_nothing_races():
    em = _hold_em(qty=2)
    a = _confluence_action(em)
    fake = _exec_fake(em, ladder_fill=0)
    oe.ORBEngine._handle_exit_action(fake, a, 731.0, 1.50)
    order = fake.trading_client.submit_order.call_args[0][0]
    assert order.qty == 1
    assert fake._reserve_exit_qty.call_args[0][0] is False        # not closing_all


def test_orb_failed_close_all_carries_no_preserve_floor():
    em = _hold_em(qty=2)
    em.on_runner_bar(_close_bar(0, 736.5), zones=[], vwap=VWAP, clock_vwap=VWAP)
    a = _tick(em, 1.50)
    assert a["type"] == "CLOSE_ALL" and "preserve" not in a


# 3. SL-grace HOLD must not block an orb_failed ───────────────────────────────

def _into_grace(em):
    _tick(em, 0.69)
    _tick(em, 0.69, advance_s=1)                      # 2 confirm ticks
    assert em._runner_sl_grace_start is not None
    assert _tick(em, 0.69, advance_s=30)["reason"] == "RUNNER_SL_GRACE"


def test_orb_failed_inside_sl_grace_sells_immediately_and_grace_does_not_resurrect():
    em = _hold_em(qty=2)
    _into_grace(em)
    em.on_runner_bar(_close_bar(0, 736.5), zones=[], vwap=VWAP, clock_vwap=VWAP)
    a = _tick(em, 0.69, advance_s=30)
    assert (a["type"], a["qty"], a["reason"]) == ("CLOSE_ALL", 2, "RUNNER_INVALIDATION")
    em.on_exit_submitted(a)
    assert em._runner_sl_grace_start is None
    assert em.runner_persist_state()["runner_sl_grace_start"] is None


def test_grace_stays_pending_when_confluence_sells_the_managed_contract():
    em = _hold_em(qty=2)
    _into_grace(em)
    em._runner_exit.fired = {"trigger": "confluence", "close": 733.0, "signals": {}}
    a = _tick(em, 0.69, advance_s=30)
    assert (a["type"], a["qty"]) == ("CLOSE_PARTIAL", 1)
    assert em._runner_sl_grace_start is not None


def test_grace_hold_unchanged_without_an_invalidation():
    em = _hold_em(qty=2)
    _into_grace(em)
    assert _tick(em, 0.69, advance_s=30)["reason"] == "RUNNER_SL_GRACE"


# 4. Confluence acknowledged only after the broker accepts the sale ───────────

def test_rejected_confluence_sale_retries_and_runner_stays_exempt():
    em = _hold_em(qty=2)
    first = _confluence_action(em)
    assert (first["type"], first["qty"]) == ("CLOSE_PARTIAL", 1)
    # Broker rejected: engine never acks, qty unchanged -> same sale next tick.
    again = _tick(em, 1.50, advance_s=1)
    assert (again["type"], again["qty"], again["reason"]) == ("CLOSE_PARTIAL", 1, "RUNNER_INVALIDATION")
    assert em._runner_exit.confluence_spent is False
    # Accepted this time: ack spends the signal, the final runner is exempt.
    em.on_exit_submitted(again)
    em.update_qty(1)
    assert em._runner_exit.confluence_spent is True
    assert _tick(em, 1.50, advance_s=1)["type"] == "HOLD"


def test_engine_acks_only_after_a_successful_submit():
    em = _hold_em(qty=2)
    a = _confluence_action(em)
    fake = _exec_fake(em)
    fake.limit_orders.has_working.return_value = False
    fake.trading_client.submit_order.side_effect = RuntimeError("rejected")
    oe.ORBEngine._handle_exit_action(fake, a, 731.0, 1.50)
    assert em._runner_exit.confluence_spent is False and em.qty_remaining == 2
    fake.trading_client.submit_order.side_effect = None
    oe.ORBEngine._handle_exit_action(fake, a, 731.0, 1.50)
    assert em._runner_exit.confluence_spent is True


# 5. Expired grace deadline kept until the exit succeeds ──────────────────────

def test_rejected_expired_grace_exit_retries_close_all_not_a_fresh_grace():
    em = _hold_em(qty=2)
    _into_grace(em)
    a = _tick(em, 0.69, advance_s=16 * 60)
    assert (a["type"], a["reason"]) == ("CLOSE_ALL", "RUNNER_ORIGINAL_STOP")
    for _ in range(3):                                 # broker keeps rejecting
        again = _tick(em, 0.69, advance_s=1)
        assert (again["type"], again["reason"]) == ("CLOSE_ALL", "RUNNER_ORIGINAL_STOP")
    em.on_exit_submitted(again)
    assert em._runner_sl_grace_start is None


def test_recovery_still_cancels_an_expired_unfilled_grace():
    em = _hold_em(qty=2)
    _into_grace(em)
    _tick(em, 0.69, advance_s=16 * 60)                 # expired, exit "rejected"
    for _ in range(3):
        a = _tick(em, 0.80, advance_s=30)              # recovered above the stop
    assert em._runner_sl_grace_start is None and a["type"] == "HOLD"


# 7. Persist key advances only after a successful write ───────────────────────

def test_persist_key_not_advanced_after_a_failed_write():
    em = _hold_em(qty=2)
    results = iter([False, True])
    calls = []
    fake = SimpleNamespace(
        exit_manager=em, active_trade_id="t1",
        logger=SimpleNamespace(update_exit_levels=lambda **kw: calls.append(kw) or next(results)))
    oe.ORBEngine._persist_runner_state(fake)           # fails
    oe.ORBEngine._persist_runner_state(fake)           # retried, succeeds
    oe.ORBEngine._persist_runner_state(fake)           # unchanged -> skipped
    assert len(calls) == 2
