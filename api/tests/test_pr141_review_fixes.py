"""
Regression tests for the PR #141 review pass (0.8.18 follow-ups): seed
replay + boot seeding by close date, banked-leg restore on recovery,
in-flight priced-exit deferral of the after-loss latch, structure-hold
floor/cascade/persistence fixes, and pending-confirmation expiry.
"""
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import pytz

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import account_risk  # noqa: E402
from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.exit_manager import ExitManager  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402
from tests.test_after_loss_done import _engine, _finalize_close, _pending_engine, NOW  # noqa: E402
from tests.test_runner_structure_hold import _em, _tick, _to_tp2, _decide, ET  # noqa: E402


@pytest.fixture(autouse=True)
def clean_account_state():
    account_risk.reset_for_tests()
    yield
    account_risk.reset_for_tests()


# ── seed replay (account_risk) ───────────────────────────────────────────

def test_seed_replays_in_exit_order_even_if_rows_arrive_unsorted():
    rows = [
        {"paper_mode": True, "exit_time": "2026-12-22T16:00:00+00:00", "pnl": 274.0},
        {"paper_mode": True, "exit_time": "2026-12-22T15:30:00+00:00", "pnl": -574.0},
    ]
    account_risk.seed_from_closed_trades(rows)
    assert account_risk.realized_pnl(True) == -300.0
    assert account_risk.mode(True) == account_risk.HALTED  # strictest reached


def test_seed_winner_first_does_not_overstate_mode():
    rows = [
        {"paper_mode": True, "exit_time": "2026-12-22T15:00:00+00:00", "pnl": 300.0},
        {"paper_mode": True, "exit_time": "2026-12-22T16:00:00+00:00", "pnl": -574.0},
    ]
    account_risk.seed_from_closed_trades(rows)
    assert account_risk.realized_pnl(True) == -274.0
    assert account_risk.mode(True) == account_risk.CONFIRMATION  # never crossed -$400
    assert account_risk.after_loss_latched(True)


def test_seed_twice_is_idempotent():
    rows = [{"paper_mode": True, "exit_time": "2026-12-22T15:30:00+00:00", "pnl": -120.0}]
    account_risk.seed_from_closed_trades(rows)
    account_risk.seed_from_closed_trades(rows)
    assert account_risk.realized_pnl(True) == -120.0


# ── boot seed uses the close-date window and runs after recovery ─────────

def test_boot_seed_queries_by_close_window_and_runs_twice(monkeypatch):
    from routes import strategy_routes as sr
    calls = []
    fake = MagicMock()
    fake.get_trades_closed_between.side_effect = lambda a, b: calls.append((a, b)) or []
    monkeypatch.setattr(sr, "logger_svc", fake)
    order = []
    monkeypatch.setattr(sr, "_recover_open_positions_body", lambda: order.append("body"))
    real_seed = sr._seed_account_risk_from_db
    monkeypatch.setattr(sr, "_seed_account_risk_from_db",
                        lambda: (order.append("seed"), real_seed()))
    sr.recover_open_positions()
    assert order == ["seed", "body", "seed"]          # re-seeded AFTER recovery
    start, end = calls[0]
    s, e = datetime.fromisoformat(start), datetime.fromisoformat(end)
    assert s.tzinfo is not None and e - s in (timedelta(hours=24), timedelta(hours=23),
                                              timedelta(hours=25))  # ET day (DST-safe)
    assert s.astimezone(pytz.timezone("America/New_York")).hour == 0


def test_boot_seed_failure_never_blocks_recovery(monkeypatch):
    from routes import strategy_routes as sr
    fake = MagicMock()
    fake.get_trades_closed_between.side_effect = RuntimeError("db down")
    monkeypatch.setattr(sr, "logger_svc", fake)
    ran = []
    monkeypatch.setattr(sr, "_recover_open_positions_body", lambda: ran.append(1))
    sr.recover_open_positions()
    assert ran == [1]


# ── recovery restores banked legs for the net-P&L latch ──────────────────

def test_recover_position_restores_banked_legs():
    eng = _engine()
    eng.trading_client = MagicMock()
    eng.contract_symbol = None
    row = {
        "id": "t1", "direction": "PUT", "contract_symbol": "SPY261223P00760000",
        "ticker": "SPY", "profile": "TREND_RIDER", "entry_premium": 1.00,
        "qty_entered": 4, "qty_exited": 3, "pnl": 150.0,
        "exit_stages": [{"reason": "TP1"}, {"reason": "TP2"}],
        "trade_date": "2026-12-23", "entry_time": "2026-12-23T14:35:00+00:00",
        "orh": 764.02, "orl": 758.0, "tp1_premium": 1.3,
    }
    assert eng.recover_position(row) is True
    assert eng._active_trade_pnl == 150.0
    assert eng._active_trade_legs == 2
    # TP1 banked +$150, restart, runner BE-stops $5 under: net positive, no latch.
    eng.notifier = MagicMock()
    eng._armed_levels_snapshot = lambda: None
    eng.exit_manager = SimpleNamespace(qty_remaining=0)
    eng._finalize_exit({"type": "CLOSE_ALL", "qty": 1, "reason": "BREAKEVEN_STOP"},
                       row["contract_symbol"], "PUT", 1, True, 760.0, 0.95, 1.00)
    assert not account_risk.after_loss_latched(True)


# ── in-flight priced exit defers the net-based latch ─────────────────────

def _close_with_inflight(eng, banked, stop_leg, entry=1.00, qty=1):
    eng.exit_manager = SimpleNamespace(qty_remaining=0)
    eng._active_trade_pnl = banked
    eng._active_trade_legs = 1
    eng._armed_levels_snapshot = lambda: None
    exit_premium = entry + stop_leg / (qty * 100)
    eng._finalize_exit({"type": "CLOSE_ALL", "qty": qty, "reason": "HARD_STOP"},
                       "SPY261223P00760000", "PUT", qty, True, 760.0, exit_premium, entry)


def test_stop_landing_before_inflight_tp1_does_not_false_latch():
    eng = _engine()
    eng._begin_priced_exit()                      # TP1 priced exit still seeking a fill
    _close_with_inflight(eng, banked=0.0, stop_leg=-40.0)
    # Judged on the stop leg alone this would latch (-$40); it must wait.
    assert not account_risk.after_loss_latched(True)
    assert eng._deferred_full_close is not None
    # TP1 books +$150 late, then its worker ends -> net +$110, no latch.
    eng._active_trade_pnl += 150.0
    eng._end_priced_exit()
    eng._settle_deferred_full_close()
    assert not account_risk.after_loss_latched(True)
    eng.notifier.notify_after_loss_done.assert_not_called()
    assert eng._deferred_full_close is None
    assert eng._active_trade_pnl == 0.0


def test_deferred_net_negative_close_latches_and_notifies_once():
    eng = _engine()
    eng._begin_priced_exit()
    _close_with_inflight(eng, banked=0.0, stop_leg=-100.0)
    assert not account_risk.after_loss_latched(True)
    eng._active_trade_pnl += 30.0                 # TP1 only banked +$30: net -$70
    eng._end_priced_exit()
    eng._settle_deferred_full_close()
    assert account_risk.after_loss_latched(True)
    eng.notifier.notify_after_loss_done.assert_called_once()
    assert eng.notifier.notify_after_loss_done.call_args.kwargs["net_pnl"] == pytest.approx(-70.0)


def test_no_inflight_exit_settles_immediately():
    eng = _engine()
    _finalize_close(eng, banked_pnl=60.0, final_leg_pnl=-100.0)
    assert account_risk.after_loss_latched(True)
    assert eng._deferred_full_close is None


def test_priced_closer_does_not_defer_on_itself():
    eng = _engine()
    eng._begin_priced_exit()                      # this IS the closing priced exit
    eng.exit_manager = SimpleNamespace(qty_remaining=0)
    eng._active_trade_pnl, eng._active_trade_legs = 0.0, 1
    eng._armed_levels_snapshot = lambda: None
    eng._finalize_exit({"type": "CLOSE_ALL", "qty": 1, "reason": "TP2_FULL_CLOSE"},
                       "SPY261223P00760000", "PUT", 1, True, 760.0, 0.60, 1.00,
                       from_priced=True)
    assert account_risk.after_loss_latched(True)  # -$40, settled right away


def test_new_entry_settles_deferred_close_first():
    eng = _engine()
    eng._begin_priced_exit()
    _close_with_inflight(eng, banked=0.0, stop_leg=-100.0)
    eng._settle_deferred_full_close(force=True)   # what the entry path does
    assert account_risk.after_loss_latched(True)


# ── structure-hold floor / cascade / persistence ─────────────────────────

def test_confirmed_invalidation_not_delayed_by_floor_confirming():
    em = _to_tp2(_em())
    _decide(em)
    bar = SimpleNamespace(
        ts=ET.localize(datetime(2026, 12, 23, 10, 31)),
        open=761.0, high=761.5, low=758.5, close=759.0)   # back inside the range
    assert em.on_runner_bar(bar, zones=[], vwap=764.0)
    a = _tick(em, 1.29)                           # FIRST tick under the TP1 floor
    assert a["type"] == "CLOSE_ALL" and a["reason"] == "RUNNER_INVALIDATION"


def test_tp1_touch_holds_and_starts_the_clock_when_nothing_else_is_ready():
    # 0.8.21: replaces the 0.8.18 STRUCTURE_FLOOR_CONFIRMING behavior.
    em = _to_tp2(_em())
    _decide(em)
    assert _tick(em, 1.29)["type"] == "HOLD"
    assert em._tp1_clock_start is not None


def test_cascade_confirmation_cleared_while_hold_blocks_it():
    em = _to_tp2(_em())
    em._runner_hold_eod = True
    em._cascade_candidate = {"stale": True}
    em._cascade_fire_pending = True
    _tick(em, 1.50)
    assert em._cascade_fire_pending is False and em._cascade_candidate is None
    # Manual hold off: the stale confirmation must not fire a trim.
    em._runner_hold_eod = False
    a = _tick(em, 1.50)
    assert a["reason"] != "CASCADE_EXIT"


def test_restore_does_not_resurrect_structure_hold_under_manual_hold():
    em = _em(runner_structure_hold_active=True, runner_structure_hold_floor=1.30,
             runner_hold_eod=True)
    assert em._runner_hold_eod and not em._structure_hold_active


def test_patch_runner_hold_persists_structure_hold_off(monkeypatch):
    import inspect
    from routes import strategy_routes as sr
    src = inspect.getsource(sr)
    assert 'exit_overrides_patch["runner_structure_hold_active"] = False' in src


# ── TP2 structure-hold decision binding ──────────────────────────────────

def _tp2_engine():
    eng = _engine()
    eng.exit_manager = _to_tp2(_em())
    eng.active_trade_id = "trade-A"
    eng._last_underlying_price = 765.0
    eng._live_session_vwap = lambda: 764.0
    eng._check_technicals_gate = lambda *a, **k: (True, False, {
        "composite": {"CALL": {"total": 8, "tier": "STRONG"}, "tier": "STRONG"}})
    eng._hub.get_recent_bars = lambda t: []
    return eng


def test_structure_hold_persists_to_originating_trade_only():
    eng = _tp2_engine()
    # Active trade changes while the technicals gate wait runs.
    real_gate = eng._check_technicals_gate
    def swap_trade(*a, **k):
        eng.active_trade_id = "trade-B"
        return real_gate(*a, **k)
    eng._check_technicals_gate = swap_trade
    eng._maybe_structure_hold_at_tp2("CALL", 765.0)
    eng.logger.update_exit_levels.assert_not_called()


def test_structure_hold_persists_when_trade_unchanged():
    eng = _tp2_engine()
    eng._maybe_structure_hold_at_tp2("CALL", 765.0)
    eng.logger.update_exit_levels.assert_called_once()
    assert eng.logger.update_exit_levels.call_args.args[0] == "trade-A"


def test_structure_hold_uses_latest_underlying_not_request_price():
    eng = _tp2_engine()
    eng._last_underlying_price = 763.0            # crossed BELOW VWAP since the request
    eng._maybe_structure_hold_at_tp2("CALL", 765.0)  # request tick was above VWAP
    d = eng.exit_manager._structure_hold_decision
    assert d["underlying"] == 763.0
    assert d["conditions"]["vwap_side"] is False and not d["activated"]


# ── pending confirmation is expired, not left PENDING, on the latch ──────

def test_gate_watch_pending_recheck_expires_on_latch():
    eng, _pc = _pending_engine()
    eng._pending_recheck_generation = 0
    eng._pending_recheck_inflight = False
    eng._reset_auto_enter_streak = MagicMock()
    eng._pending_rejection_reason = lambda d, c: None
    account_risk.record_trade_close(True, -176.0)
    eng._on_bar_pending_confirmation(765.0)
    assert eng._pending_confirmation is None


def test_expire_helper_noop_without_pending():
    eng = _engine()
    eng._pending_confirmation = None
    eng._expire_pending_for_after_loss()   # must not raise


# ── notifier retry must not re-send to devices that already got the push ──

def test_notifier_retry_only_resends_to_failed_tokens(monkeypatch):
    from tests import test_notification_reliability as tn
    from services.strategy import notifier as notifier_mod
    monkeypatch.setattr(notifier_mod, "TIER_RETRY_BACKOFF_S", (0, 0))
    fake = tn._FakeSupabase(tokens=[
        {"expo_push_token": "ExponentPushToken[phone]", "notification_preferences": {}},
        {"expo_push_token": "ExponentPushToken[ipad]", "notification_preferences": {}},
    ])
    n = tn._notifier(fake)
    sent = []
    fail_ipad_once = {"left": 1}

    def post(url, json=None, **k):
        sent.append(json["to"])
        if json["to"].endswith("[ipad]") and fail_ipad_once["left"] > 0:
            fail_ipad_once["left"] -= 1
            return tn._Resp(status=500, text="boom")
        return tn._Resp(status=200, text="ok")

    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert sent.count("ExponentPushToken[phone]") == 1      # never re-sent
    assert sent.count("ExponentPushToken[ipad]") == 2       # retried once
