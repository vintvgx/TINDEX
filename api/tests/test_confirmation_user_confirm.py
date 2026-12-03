"""
Confirmation-mode user-confirm + no-timeout wait (0.8.08, 2026-12-03).

2026-12-02 evidence: two losses put the account at -$343 (soft cap -$250),
so the account was in CONFIRMATION mode — and the +7 CALL breakouts at
11:11 and 12:27 were blocked outright ("confirmation mode needs ≥+10 +
10 closes") with no way for the user to approve them. This change:

1. In confirmation mode a STRONG score below +10 — or the full score with
   the 10-close hold unmet — pauses for user confirmation instead of
   blocking. The pending re-check auto-enters once the gate reaches +10
   with the hold met (2 consecutive STRONG closes beyond the level).
2. Pending confirmations no longer expire on a timer. The wait ends only
   on user Approve/Skip, the price rejecting back into ORB range, or
   session end. The expiry → re-arm path (EXPIRED_REARMED) is gone.
3. Below STRONG (+5 or less) is still blocked outright — no prompt for a
   weak setup. Normal-mode STRONG (+6) auto-enter is unchanged.
"""
import os
import sys
import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import account_risk  # noqa: E402
from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.notifier import StrategyNotifier  # noqa: E402
from services.strategy.orb_engine import ORBEngine, PENDING_CONFIRMATION_NO_EXPIRY  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ET = oe.ET
ORH, ORL = 764.02, 758.00
CONTRACT = {"symbol": "SPY261112C00760000", "strike": 760, "ask": 1.19}


@pytest.fixture(autouse=True)
def clean_account_state():
    account_risk.reset_for_tests()
    yield
    account_risk.reset_for_tests()


def _gate(passed=True, needs_confirm=False, matched=7, tier="STRONG"):
    return {"mode": "composite", "passed": passed, "needs_confirm": needs_confirm,
            "matched": matched, "total": 14, "composite": {"tier": tier},
            "results": [{"key": k, "ok": passed, "skipped": False}
                        for k in ("rsi_intraday", "macd", "trend_intraday", "vwap", "orb")],
            "summary": f"{matched:+d}/14 {tier}"}


PLUS7 = (True, True, _gate(passed=True, needs_confirm=True, matched=7, tier="STRONG"))
PLUS10 = (True, False, _gate(passed=True, needs_confirm=False, matched=10, tier="STRONG"))
PLUS6 = (True, False, _gate(passed=True, needs_confirm=False, matched=6, tier="STRONG"))
PLUS5 = (False, False, _gate(passed=False, needs_confirm=False, matched=5, tier="MODERATE"))


def _engine(gate_results=None):
    eng = ORBEngine.__new__(ORBEngine)
    eng.config = {"ticker": "SPY", "active": True, "id": "s1", "strategy_name": "SPY TR",
                  "technicals_gate": {"enabled": True, "required": ["trend", "rsi", "vwap", "orb"],
                                      "mode": "composite", "watch": True}}
    eng.ticker, eng.profile_key, eng.profile = "SPY", "TREND_RIDER", get_profile("TREND_RIDER")
    eng.strategy_id, eng.strategy_name, eng.paper = "s1", "SPY TR", True
    eng.bypass_breakout_window, eng.confirm_entry = True, False
    eng.capital_limit = None
    # __init__-only attributes _reset_session_state doesn't set — _enter_trade
    # reads them once a contract is selected.
    eng.smart_contracts, eng.budget_otm_mode = False, False
    eng._tick_lock = threading.Lock()
    eng.debug, eng.logger, eng.notifier, eng._hub = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    eng.option_client, eng.stream_manager = None, None
    eng.limit_orders = MagicMock()
    eng._reset_session_state()
    eng.orh, eng.orl = ORH, ORL
    eng._find_ticker_conflict = lambda d: None
    eng._check_technicals_gate = MagicMock(side_effect=gate_results or [PLUS6])
    eng._execute_entry = MagicMock()
    eng._compute_confidence = lambda d, p: (75.0, {})
    # The DB echoes the payload back with an id — mirror that.
    eng.logger.create_pending_confirmation.side_effect = lambda payload: dict(payload, id="p1")
    return eng


def _confirm_mode():
    # -$300 trips the soft cap (-$250) without tripping the hard cap (-$400).
    account_risk.record_pnl(True, -300.0)
    assert account_risk.mode(True) == account_risk.CONFIRMATION


def _enter(eng, monkeypatch):
    """_enter_trade with contract selection stubbed to CONTRACT."""
    select = MagicMock(return_value=CONTRACT)
    monkeypatch.setattr(oe, "select_contract", select)
    eng._enter_trade("CALL", 765.0)
    return select


# ── 1. confirmation-mode +7 pauses for the user ──────────────────────────────

def test_confirmation_mode_plus7_breakout_pauses_for_user(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    select = _enter(eng, monkeypatch)

    select.assert_called_once()                     # contract selection ran
    eng._execute_entry.assert_not_called()          # nothing entered
    pc = eng._pending_confirmation
    assert pc is not None and pc["_auto_enter"] is True
    assert eng._gate_watch is None                 # no gate watch — the pending IS the wait
    assert pc["expires_at"] == PENDING_CONFIRMATION_NO_EXPIRY.isoformat()
    # The confirm push carries no expiry countdown anymore.
    kwargs = eng.notifier.notify_confirm_entry.call_args.kwargs
    assert kwargs["expires_in_min"] is None


def test_disabled_gate_confirmation_recheck_pauses_at_plus7(monkeypatch):
    # The gate never ran for this signal (disabled gate) — _enter_trade's
    # confirmation-mode re-check must still pause at +7, not enter directly.
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    eng.config["technicals_gate"] = {"enabled": False}
    _enter(eng, monkeypatch)

    eng._execute_entry.assert_not_called()
    pc = eng._pending_confirmation
    assert pc is not None and pc["_auto_enter"] is True
    assert eng._gate_watch is None


# ── 2. auto-enter respects +10 ───────────────────────────────────────────────

def test_confirmation_mode_auto_enters_at_plus10_with_hold(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7, PLUS10, PLUS10])
    _enter(eng, monkeypatch)
    assert eng._pending_confirmation is not None

    eng._recheck_pending_confirmation(765.0)   # +10 STRONG: confirming (1/2)
    eng._execute_entry.assert_not_called()
    eng._recheck_pending_confirmation(765.0)   # +10 STRONG: enter (2/2)
    eng._execute_entry.assert_called_once()
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "AUTO_ENTERED"
    assert eng._pending_confirmation is None


def test_confirmation_mode_plus7_recheck_does_not_auto_enter(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7, PLUS7, PLUS7])
    _enter(eng, monkeypatch)
    eng._recheck_pending_confirmation(765.0)
    eng._recheck_pending_confirmation(765.0)
    eng._execute_entry.assert_not_called()
    assert eng._pending_confirmation is not None   # still waiting


# ── 3. rejection into ORB range ends the wait ───────────────────────────────

def test_price_rejection_into_orb_range_ends_wait(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    _enter(eng, monkeypatch)
    assert eng._pending_confirmation is not None

    eng._on_bar_pending_confirmation(763.0)   # 1-min close back below ORH $764.02
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"
    eng._execute_entry.assert_not_called()
    assert eng._gate_watch is None            # no re-arm


def test_rejection_recheck_in_worker_ends_wait(monkeypatch):
    # The price moved back into ORB range between the hook and the worker —
    # the worker's own rejection re-check must end the wait, not enter.
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7, PLUS10])
    _enter(eng, monkeypatch)
    eng._recheck_pending_confirmation(763.0)   # below ORH, gate would say STRONG
    assert eng._pending_confirmation is None
    eng._execute_entry.assert_not_called()
    assert eng._gate_watch is None


# ── 4. no timer expiry ───────────────────────────────────────────────────────

def test_no_timer_expiry_pending_survives_past_old_ttl(monkeypatch):
    # PR #129 T4: the clock is pinned to a daytime instant — the old version
    # read the wall clock, so this failed whenever the suite ran after
    # 4:00 PM ET.
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    now = datetime.now(ET).replace(hour=10, minute=30, second=0, microsecond=0)
    pc["created_at"] = (now - timedelta(minutes=10)).isoformat()
    assert eng.expire_pending_if_stale(now=now) is False
    assert eng._pending_confirmation is not None
    assert eng._gate_watch is None


def test_session_end_sweep_expires_open_confirmation(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    pc["created_at"] = (datetime.now(ET) - timedelta(days=1)).isoformat()
    assert eng.expire_pending_if_stale() is True
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"


def test_session_end_sweep_expires_same_day_after_close(monkeypatch):
    # Same-day variant of the session-end rule: the clock pinned after
    # 4:00 PM ET expires a wait created earlier the same day (PR #129 T4).
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    now = datetime.now(ET).replace(hour=16, minute=5, second=0, microsecond=0)
    pc["created_at"] = (now - timedelta(hours=2)).isoformat()
    assert eng.expire_pending_if_stale(now=now) is True
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"


def test_user_skip_kills_wait_no_rearm(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    _enter(eng, monkeypatch)
    assert eng.skip_pending_entry("p1") == {"status": "ok"}
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "SKIPPED"
    assert eng._pending_confirmation is None
    assert eng._gate_watch is None
    eng._execute_entry.assert_not_called()


# ── 5. unchanged paths ───────────────────────────────────────────────────────

def test_normal_mode_plus6_enters_directly(monkeypatch):
    eng = _engine(gate_results=[PLUS6])
    _enter(eng, monkeypatch)
    eng._execute_entry.assert_called_once()
    assert eng._pending_confirmation is None


def test_confirmation_mode_plus5_still_blocked(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS5])
    select = _enter(eng, monkeypatch)
    select.assert_not_called()
    eng._execute_entry.assert_not_called()
    assert eng._pending_confirmation is None


def test_opt_in_confirm_entry_still_never_auto_enters(monkeypatch):
    # confirm_entry=True (opt-in approve-everything) pauses without
    # _auto_enter even in normal mode — 0.8.08 must not override that.
    eng = _engine(gate_results=[PLUS6])
    eng.confirm_entry = True
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    assert pc is not None and "_auto_enter" not in pc
    eng._execute_entry.assert_not_called()


# ── notifier: no expiry countdown ────────────────────────────────────────────

def _notifier():
    n = StrategyNotifier.__new__(StrategyNotifier)
    n._dispatch = MagicMock()
    return n


def test_notify_confirm_entry_omits_expiry_when_none():
    n = _notifier()
    n.notify_confirm_entry(ticker="SPY", direction="CALL", profile_key="TREND_RIDER",
                           confidence=75.0, contract=CONTRACT, pending_id="p1",
                           expires_in_min=None, paper_mode=True)
    body = n._dispatch.call_args.kwargs["body"]
    assert "expires in" not in body


def test_notify_confirm_entry_keeps_expiry_when_given():
    n = _notifier()
    n.notify_confirm_entry(ticker="SPY", direction="CALL", profile_key="TREND_RIDER",
                           confidence=75.0, contract=CONTRACT, pending_id="p1",
                           expires_in_min=5, paper_mode=True)
    body = n._dispatch.call_args.kwargs["body"]
    assert "expires in 5 min" in body


# ── 6. reversal confirmations use the VWAP-cross rule (PR #129 T1) ───────────

CONTRACT_PUT = {"symbol": "SPY261112P00760000", "strike": 760, "ask": 1.19}
MUSE_SNAPSHOT = {"mode": "muse_internal",
                 "summary": "MUSE internal gate: scorer fire + 3-bar VWAP hold + intraday technicals ≥5"}


def _muse_engine(vwap):
    """A MUSE_REVERSAL engine with a stubbed session VWAP (the real one
    reads the hub status, which the test harness can't provide)."""
    eng = _engine()
    eng.profile_key = "MUSE_REVERSAL"
    eng.profile = get_profile("MUSE_REVERSAL")
    eng._live_session_vwap = lambda: vwap
    return eng


def _pause_direct(eng, direction, trigger, contract, require_confirm=False):
    ORBEngine._pause_for_confirmation(
        eng, direction, trigger, contract, 3, dict(eng.profile),
        require_confirm=require_confirm, gate_snapshot=MUSE_SNAPSHOT)
    return eng._pending_confirmation


def test_muse_put_below_vwap_above_orl_survives_hook():
    # T1's example: VWAP=766, ORL=758, price=765 — a valid MUSE PUT below
    # VWAP but above ORL. The ORB rule would have expired it on an
    # unchanged close; the VWAP-cross rule keeps it waiting.
    eng = _muse_engine(766.0)
    _pause_direct(eng, "PUT", 765.00, CONTRACT_PUT)
    eng._on_bar_pending_confirmation(765.0)
    assert eng._pending_confirmation is not None
    eng._execute_entry.assert_not_called()


def test_muse_put_crossing_above_vwap_expires():
    eng = _muse_engine(766.0)
    _pause_direct(eng, "PUT", 765.00, CONTRACT_PUT)
    eng._on_bar_pending_confirmation(767.0)   # close back above session VWAP
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"
    eng._execute_entry.assert_not_called()


def test_muse_call_crossing_below_vwap_expires():
    eng = _muse_engine(766.0)
    _pause_direct(eng, "CALL", 767.00, CONTRACT)
    eng._on_bar_pending_confirmation(765.0)   # close back below session VWAP
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"


def test_muse_call_above_vwap_survives_hook():
    eng = _muse_engine(766.0)
    _pause_direct(eng, "CALL", 767.00, CONTRACT)
    eng._on_bar_pending_confirmation(767.0)
    assert eng._pending_confirmation is not None


def test_reversal_put_with_no_vwap_keeps_waiting():
    # No session VWAP available (hub hasn't published one) — fail open and
    # keep waiting rather than expiring on a rule that can't be evaluated.
    eng = _muse_engine(None)
    _pause_direct(eng, "PUT", 765.00, CONTRACT_PUT)
    eng._on_bar_pending_confirmation(765.0)   # above ORL — the ORB rule would expire it
    assert eng._pending_confirmation is not None


def test_breakout_put_above_orl_still_expires():
    # Control: a breakout setup (TREND_RIDER) still uses the ORB rule — a
    # PUT closing back above ORL is dead.
    eng = _engine()
    _pause_direct(eng, "PUT", 757.00, CONTRACT_PUT)
    eng._on_bar_pending_confirmation(759.0)   # close back above ORL $758.00
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"


# ── 7. session bounds gate approval and auto-enter (PR #129 T2) ──────────────

def _pinned_now(hour, minute=0):
    """A fixed ET instant today, for the bounds checks' clock injection."""
    return datetime.now(ET).replace(hour=hour, minute=minute, second=0, microsecond=0)


def _pending_with_window(eng, monkeypatch, now):
    """A confirmation-mode +7 pause whose created_at is 30 min before `now`."""
    _confirm_mode()
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    assert pc is not None
    pc["created_at"] = (now - timedelta(minutes=30)).isoformat()
    return pc


def test_approve_after_breakout_window_rejected(monkeypatch):
    # TREND_RIDER's window ends 12:45 ET (ORB close 9:45 + 180 min) — an
    # approval at 13:00 is out of bounds, the setup is dead.
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    now = _pinned_now(13, 0)
    _pending_with_window(eng, monkeypatch, now)
    result = eng.approve_pending_entry("p1", now=now)
    assert result["status"] == "error"
    assert "breakout window" in result["message"]
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"
    eng._execute_entry.assert_not_called()


def test_approve_within_window_ok(monkeypatch):
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    now = _pinned_now(12, 0)
    _pending_with_window(eng, monkeypatch, now)
    assert eng.approve_pending_entry("p1", now=now) == {"status": "ok"}
    eng._execute_entry.assert_called_once()


def test_approve_after_session_end_rejected(monkeypatch):
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    now = _pinned_now(16, 5)
    _pending_with_window(eng, monkeypatch, now)
    result = eng.approve_pending_entry("p1", now=now)
    assert result["status"] == "error"
    assert "session ended" in result["message"]
    assert eng._pending_confirmation is None
    eng._execute_entry.assert_not_called()


def test_approve_prior_day_created_rejected(monkeypatch):
    _confirm_mode()
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    _enter(eng, monkeypatch)
    pc = eng._pending_confirmation
    now = _pinned_now(10, 0)
    pc["created_at"] = (now - timedelta(days=1)).isoformat()
    result = eng.approve_pending_entry("p1", now=now)
    assert result["status"] == "error"
    assert "prior session" in result["message"]
    assert eng._pending_confirmation is None
    eng._execute_entry.assert_not_called()


def test_approve_session_skipped_rejected(monkeypatch):
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    now = _pinned_now(12, 0)
    _pending_with_window(eng, monkeypatch, now)
    eng.session_skipped = True
    result = eng.approve_pending_entry("p1", now=now)
    assert result["status"] == "error"
    assert "session skipped" in result["message"]
    assert eng._pending_confirmation is None
    eng._execute_entry.assert_not_called()


def test_approve_bypass_window_ignores_deadline(monkeypatch):
    # bypass_breakout_window strategies never had a window — the deadline
    # check skips them, same as _process_tick.
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = True
    now = _pinned_now(13, 0)
    _pending_with_window(eng, monkeypatch, now)
    assert eng.approve_pending_entry("p1", now=now) == {"status": "ok"}
    eng._execute_entry.assert_called_once()


def test_auto_enter_after_window_resolves_expired(monkeypatch):
    # The worker's auto-enter path enforces the same bounds — a +10
    # strengthening after the window must not enter.
    eng = _engine(gate_results=[PLUS7])
    eng.bypass_breakout_window = False
    now = _pinned_now(13, 0)
    _pending_with_window(eng, monkeypatch, now)
    assert eng._auto_enter_pending(now=now) is False
    assert eng._pending_confirmation is None
    assert eng.logger.update_pending_confirmation.call_args[0][1]["status"] == "EXPIRED"
    eng._execute_entry.assert_not_called()
