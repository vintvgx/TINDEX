"""
After-loss done-for-day (0.8.18, Kareem Dec 23 2026).

The first trade that fully closes net-negative (net across all legs)
latches its paper/live book done for the session: no new entries from
any strategy, no STRONG exception. Dec 14 backtest: +$899 saved,
PF 1.60 -> 2.33 on 38 paper trades.
"""
import os
import sys
import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import account_risk  # noqa: E402
from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.orb_engine import ORBEngine  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ORH, ORL = 764.02, 758.00


@pytest.fixture(autouse=True)
def clean_account_state():
    account_risk.reset_for_tests()
    yield
    account_risk.reset_for_tests()


# ── account_risk latch ───────────────────────────────────────────────────

def test_net_losing_close_latches_once():
    assert account_risk.record_trade_close(True, -176.0) is True
    assert account_risk.after_loss_latched(True)
    # A second losing close (another strategy's open position exiting)
    # does not re-fire the latch notification.
    assert account_risk.record_trade_close(True, -50.0) is False
    assert account_risk.after_loss_latched(True)


def test_winning_and_breakeven_closes_never_latch():
    assert account_risk.record_trade_close(True, 274.0) is False
    assert account_risk.record_trade_close(True, 0.0) is False
    assert not account_risk.after_loss_latched(True)


def test_paper_live_isolation():
    account_risk.record_trade_close(True, -100.0)
    assert account_risk.after_loss_latched(True)
    assert not account_risk.after_loss_latched(False)


def test_latch_resets_next_day():
    day1, day2 = date(2026, 12, 22), date(2026, 12, 23)
    account_risk.record_trade_close(True, -176.0, today=day1)
    assert account_risk.after_loss_latched(True, today=day1)
    assert not account_risk.after_loss_latched(True, today=day2)


def test_seed_from_closed_trades_rebuilds_latch_and_caps():
    rows = [
        # Paper: one net loser + one winner, day net -$300.
        {"paper_mode": True, "exit_time": "2026-12-22T15:30:00+00:00", "pnl": -574.0},
        {"paper_mode": True, "exit_time": "2026-12-22T16:00:00+00:00", "pnl": 274.0},
        # Paper open trade: ignored (partial legs not seeded).
        {"paper_mode": True, "exit_time": None, "pnl": 120.0},
        # Live: only a winner — no latch.
        {"paper_mode": False, "exit_time": "2026-12-22T15:30:00+00:00", "pnl": 90.0},
    ]
    summary = account_risk.seed_from_closed_trades(rows)
    assert account_risk.after_loss_latched(True)
    assert not account_risk.after_loss_latched(False)
    assert account_risk.realized_pnl(True) == -300.0
    # -$574 then +$274: the loss crossed the hard cap on the way, so the
    # restored mode is the strictest reached (HALTED), not the final
    # -$300's CONFIRMATION (PR #141 review) — same as record_pnl would
    # have latched live.
    assert account_risk.mode(True) == account_risk.HALTED
    assert account_risk.realized_pnl(False) == 90.0
    assert summary["paper"]["after_loss_done"] is True
    assert summary["live"]["after_loss_done"] is False


def test_seed_with_no_closed_trades_is_noop():
    assert account_risk.seed_from_closed_trades(
        [{"paper_mode": True, "exit_time": None, "pnl": -500.0}]) == {}
    assert not account_risk.after_loss_latched(True)
    assert account_risk.realized_pnl(True) == 0.0


# ── engine harness (mirrors test_account_daily_loss_caps) ────────────────

def _engine(paper=True, profile_key="TREND_RIDER"):
    eng = ORBEngine.__new__(ORBEngine)
    eng.config = {"ticker": "SPY", "active": True, "id": "s1", "strategy_name": "SPY TR",
                  "technicals_gate": {"enabled": True, "required": ["trend", "rsi", "vwap", "orb"],
                                      "mode": "composite", "watch": True}}
    eng.ticker, eng.profile_key = "SPY", profile_key
    eng.profile = get_profile(profile_key)
    eng.strategy_id, eng.strategy_name, eng.paper = "s1", "SPY TR", paper
    eng.bypass_breakout_window, eng.confirm_entry = True, False
    eng.capital_limit = None
    eng._tick_lock = threading.Lock()
    eng.debug, eng.logger, eng.notifier, eng._hub = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    eng.option_client, eng.stream_manager = None, None
    eng.limit_orders = MagicMock()
    eng._reset_session_state()
    eng.orh, eng.orl = ORH, ORL
    eng._find_ticker_conflict = lambda d: None
    return eng


def _finalize_close(eng, banked_pnl, final_leg_pnl, entry=1.00, qty=1):
    """Drive _finalize_exit for a full close whose earlier legs banked
    `banked_pnl` and whose final leg realizes `final_leg_pnl`."""
    eng.exit_manager = SimpleNamespace(qty_remaining=0)
    eng._active_trade_pnl = banked_pnl
    eng._active_trade_legs = 2
    eng._armed_levels_snapshot = lambda: None
    exit_premium = entry + final_leg_pnl / (qty * 100)
    eng._finalize_exit(
        {"type": "CLOSE_ALL", "qty": qty, "reason": "BREAKEVEN_STOP"},
        "SPY261223P00760000", "PUT", qty, True, 760.0, exit_premium, entry)


def test_tp1_banked_then_be_stop_net_positive_does_not_latch():
    eng = _engine()
    _finalize_close(eng, banked_pnl=150.0, final_leg_pnl=0.0)
    assert not account_risk.after_loss_latched(True)
    eng.notifier.notify_after_loss_done.assert_not_called()


def test_net_negative_across_legs_latches_and_notifies_once():
    eng = _engine()
    # TP1 banked +$60, runner leg loses $100: net -$40 -> latch, even
    # though one leg was a winner and the day total is only -$40.
    _finalize_close(eng, banked_pnl=60.0, final_leg_pnl=-100.0)
    assert account_risk.after_loss_latched(True)
    eng.notifier.notify_after_loss_done.assert_called_once()
    kwargs = eng.notifier.notify_after_loss_done.call_args.kwargs
    assert kwargs["net_pnl"] == pytest.approx(-40.0)
    assert kwargs["paper_mode"] is True


def test_winning_close_does_not_latch():
    eng = _engine()
    _finalize_close(eng, banked_pnl=60.0, final_leg_pnl=200.0)
    assert not account_risk.after_loss_latched(True)
    eng.notifier.notify_after_loss_done.assert_not_called()


# ── blocked entry paths ──────────────────────────────────────────────────

def test_latched_blocks_fresh_entry_before_contract_selection(monkeypatch):
    eng = _engine()
    select = MagicMock(return_value=None)
    monkeypatch.setattr(oe, "select_contract", select)
    account_risk.record_trade_close(True, -176.0)
    # gate_result=False is the STRONG/confirmed-watch hand-off: there is
    # no composite exception to the latch.
    eng._enter_trade("CALL", 765.0, gate_result=False)
    select.assert_not_called()
    emitted = " ".join(str(c) for c in eng.debug.emit.call_args_list)
    assert "after-loss done-for-day" in emitted


def test_latched_blocks_muse_entry_path(monkeypatch):
    # _muse_on_bar enters via _enter_trade(direction, close,
    # gate_result=False) — the same choke point, so MUSE is blocked too.
    eng = _engine(profile_key="MUSE_REVERSAL")
    select = MagicMock(return_value=None)
    monkeypatch.setattr(oe, "select_contract", select)
    account_risk.record_trade_close(True, -54.0)
    eng._enter_trade("PUT", 757.0, gate_result=False)
    select.assert_not_called()


def test_live_book_unaffected_by_paper_latch(monkeypatch):
    eng = _engine(paper=False)
    select = MagicMock(return_value=None)
    monkeypatch.setattr(oe, "select_contract", select)
    account_risk.record_trade_close(True, -176.0)  # paper only
    eng._enter_trade("CALL", 765.0, gate_result=False)
    select.assert_called_once()


# Fixed in-session clock for the pending-entry tests (PR #141 review): the
# session-bounds check expires a confirmation after 16:00 ET, so with the
# wall clock these tests only exercised the latch branch during market
# hours. 10:15 ET on a weekday is inside the breakout window.
NOW = oe.ET.localize(datetime(2026, 12, 23, 10, 15))


def _pending_engine():
    eng = _engine()
    eng.trading_client = MagicMock()
    pc = {
        "id": "pc1", "direction": "CALL", "contract_symbol": "SPY261223C00765000",
        "trigger_price": 765.0,
        "_contract": {"symbol": "SPY261223C00765000", "ask": 1.0, "bid": 0.95, "delta": 0.4},
        "_qty": 4, "_effective_profile": get_profile("TREND_RIDER"),
        "_gate_snapshot": None, "_auto_enter": True,
        "created_at": NOW.isoformat(),
        "expires_at": (datetime.now(oe.ET) + timedelta(days=1)).isoformat(),  # wall-clock TTL
        # (_pending_expired has no clock seam); only the session bounds use NOW
    }
    eng._pending_confirmation = pc
    return eng, pc


def test_pending_approval_blocked_after_latch():
    eng, _pc = _pending_engine()
    account_risk.record_trade_close(True, -176.0)
    with pytest.raises(RuntimeError, match="after-loss done-for-day"):
        eng.approve_pending_entry("pc1", now=NOW)
    eng.trading_client.submit_order.assert_not_called()
    assert eng._pending_confirmation is None  # resolved EXPIRED, not lingering


def test_auto_enter_pending_expires_after_latch():
    eng, _pc = _pending_engine()
    account_risk.record_trade_close(True, -176.0)
    assert eng._auto_enter_pending(now=NOW) is False
    eng.trading_client.submit_order.assert_not_called()
    assert eng._pending_confirmation is None


def test_gate_watch_stands_down_after_latch(monkeypatch):
    eng = _engine()
    eng._gate_watch = {
        "id": "w1", "kind": "breakout", "direction": "CALL", "level": ORH,
        "expires_at": datetime.now(oe.ET) + timedelta(hours=1),
        "expiry_reason": "2h without confirmation",
    }
    eng._gate_watch_generation = 0
    eng._gate_watch_inflight = False
    eng._pending_confirmation = None
    submit = MagicMock()
    monkeypatch.setattr(oe, "_WATCH_EXECUTOR", SimpleNamespace(submit=submit), raising=False)
    import services.strategy.gate_watch as gw
    monkeypatch.setattr(gw, "_WATCH_EXECUTOR", SimpleNamespace(submit=submit))
    account_risk.record_trade_close(True, -176.0)
    eng._on_bar_gate_watch(765.0)
    submit.assert_not_called()
    assert eng._gate_watch_inflight is False
