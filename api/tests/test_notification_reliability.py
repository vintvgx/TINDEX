"""
Notification reliability + hierarchy (0.8.09, 2026-12-07).

2026-12-07 evidence: the SPY 720P paper trade entered 10:51 AM ET and
exited in four legs (TP1 +$45, CASCADE +$44, trail +$17, trail +$10 =
+$116), but Kareem received ONLY the final leg's push (+$10). The
notify calls were all enqueued — the loss was downstream: _send_all
dropped silently on any Expo failure (no retry, no delivery record)
and _fetch_tokens returned [] silently on failure. This change:

1. Hierarchy: every dispatch carries a tier — CRITICAL (entry, any
   exit leg, confirm-entry prompt, trade-closed summary), GENERAL
   (session/gate/retest/level/capital/stream/etc.), INFO (reviews,
   digests, theses, Muse changes, zone/brief, test). Tier drives
   retry + delivery-logging policy; the P_* constants still order
   on-device delivery.
2. Retry with backoff in _send_all: CRITICAL 3 attempts (2s, 10s),
   GENERAL 2 attempts, INFO 1 attempt. Final give-up logs at ERROR.
3. CRITICAL attempts are recorded to notification_deliveries
   (best-effort — a missing table never breaks delivery).
4. notify_exit is decoupled from the log write in _finalize_exit.
5. A trade-closed summary (total + leg count) is sent on the final leg.
6. Tier preference gating (0.8.09 follow-up): GENERAL requires
   notification_preferences["general"] and INFO requires ["info"]
   (both default on); CRITICAL is never gated — even a
   "critical": false value is ignored. An opt-out is a skip, not a
   failure: no retry, no failed-delivery record, no ERROR log.
"""
import os
import sys
import queue
import threading
from datetime import datetime
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# orb_engine → trade_logger imports supabase at module load; stub it only
# where the package isn't installed (local runs).
try:
    import supabase  # noqa: F401
except ModuleNotFoundError:
    import types
    stub = types.ModuleType("supabase")
    stub.create_client = lambda *a, **k: None
    stub.Client = object
    sys.modules["supabase"] = stub

from services.strategy import account_risk  # noqa: E402
from services.strategy import notifier as notifier_mod  # noqa: E402
from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.notifier import StrategyNotifier  # noqa: E402
from services.strategy.orb_engine import ORBEngine  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

ET = oe.ET
CONTRACT = {"symbol": "SPY261207P00720000"}


@pytest.fixture(autouse=True)
def clean_account_state():
    account_risk.reset_for_tests()
    yield
    account_risk.reset_for_tests()


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr(notifier_mod, "TIER_RETRY_BACKOFF_S", (0, 0))


# ── Fakes ───────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status=200, text="ok"):
        self.status_code = status
        self.text = text


class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeTable:
    def __init__(self, fake, name):
        self._fake = fake
        self._name = name
        self._row = None

    def select(self, *a, **k):
        return self

    def neq(self, *a, **k):
        return self

    def in_(self, *a, **k):
        return self

    def insert(self, row):
        self._row = row
        return self

    def execute(self):
        if self._name == "user_profiles":
            if self._fake.fail_token_fetch_times > 0:
                self._fake.fail_token_fetch_times -= 1
                raise RuntimeError("supabase down")
            return _FakeResult(self._fake.tokens)
        if self._name == "notification_deliveries":
            if self._fake.fail_insert:
                raise RuntimeError("relation does not exist")
            self._fake.inserts.append(self._row)
            return _FakeResult([self._row])
        return _FakeResult([])


class _FakeSupabase:
    def __init__(self, tokens=None):
        self.tokens = tokens if tokens is not None else [
            {"expo_push_token": "ExponentPushToken[test]",
             "notification_preferences": {}}]
        self.inserts = []
        self.fail_token_fetch_times = 0
        self.fail_insert = False

    def table(self, name):
        return _FakeTable(self, name)


def _notifier(fake_sb):
    """StrategyNotifier without the drain thread — deterministic tests
    call _send_all directly and inspect the queue by hand."""
    n = StrategyNotifier.__new__(StrategyNotifier)
    n._sb = fake_sb
    n._queue = queue.PriorityQueue()
    n._seq = 0
    n._seq_lock = threading.Lock()
    return n


def _queued_tiers(n):
    """Drain the notifier's queue into [(tier, event_type), ...] in order."""
    out = []
    while not n._queue.empty():
        _pri, _seq, payload = n._queue.get_nowait()
        out.append((payload[6], payload[7]))
    return out


class _FailingPost:
    """requests.post stand-in: fails `fail_times` times, then succeeds."""

    def __init__(self, fail_times, fail_with="raise"):
        self.fail_times = fail_times
        self.fail_with = fail_with
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        if self.calls <= self.fail_times:
            if self.fail_with == "raise":
                raise ConnectionError("expo unreachable")
            return _Resp(status=500, text="expo error")
        return _Resp(status=200, text="ok")


# ── Retry policy ────────────────────────────────────────────────────────────

def test_critical_exit_retries_on_expo_failure_then_succeeds(monkeypatch, caplog):
    fake = _FakeSupabase()
    n = _notifier(fake)
    post = _FailingPost(fail_times=2)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert post.calls == 3
    assert len(fake.inserts) == 3
    assert [r["status"] for r in fake.inserts] == ["failed", "failed", "sent"]
    assert all(r["tier"] == "critical" for r in fake.inserts)


def test_critical_exit_gives_up_after_three_attempts_and_logs_error(monkeypatch, caplog):
    fake = _FakeSupabase()
    n = _notifier(fake)
    post = _FailingPost(fail_times=99)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    with caplog.at_level("ERROR", logger="services.strategy.notifier"):
        n._send_all("T", "B", {"strategy_id": "s1"},
                    tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert post.calls == 3
    assert len(fake.inserts) == 3
    assert all(r["status"] == "failed" for r in fake.inserts)
    assert "FAILED after 3 attempt(s)" in caplog.text


def test_general_retries_once_then_gives_up(monkeypatch):
    fake = _FakeSupabase()
    n = _notifier(fake)
    post = _FailingPost(fail_times=99)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {},
                tier=notifier_mod.TIER_GENERAL, event_type="session_armed")
    assert post.calls == 2
    # GENERAL attempts are log lines only — no delivery-table rows.
    assert fake.inserts == []


def test_info_single_attempt_no_retry(monkeypatch):
    fake = _FakeSupabase()
    n = _notifier(fake)
    post = _FailingPost(fail_times=99)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {},
                tier=notifier_mod.TIER_INFO, event_type="test_push")
    assert post.calls == 1
    assert fake.inserts == []


def test_critical_retries_transient_token_fetch_failure(monkeypatch):
    fake = _FakeSupabase()
    fake.fail_token_fetch_times = 1
    n = _notifier(fake)
    post = _FailingPost(fail_times=0)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_entry")
    assert post.calls == 1
    assert [r["status"] for r in fake.inserts] == ["failed", "sent"]


def test_delivery_log_survives_missing_table(monkeypatch):
    """A missing/unapplied notification_deliveries table must never break
    delivery itself — the insert fails silently and the push still lands."""
    fake = _FakeSupabase()
    fake.fail_insert = True
    n = _notifier(fake)
    post = _FailingPost(fail_times=0)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert post.calls == 1  # push still sent despite the failed insert


def test_non_200_response_counts_as_failure_and_retries(monkeypatch):
    fake = _FakeSupabase()
    n = _notifier(fake)
    post = _FailingPost(fail_times=1, fail_with="status")
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert post.calls == 2
    assert [r["status"] for r in fake.inserts] == ["failed", "sent"]


# ── Tier mapping ────────────────────────────────────────────────────────────

def test_tier_mapping_critical():
    n = _notifier(_FakeSupabase())
    n.notify_entry(ticker="SPY", direction="PUT", contract=CONTRACT, qty=4,
                   entry_premium=1.20, trade_id="t1", profile_key="TREND_RIDER")
    n.notify_exit(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                  exit_reason="TP1", pnl=45.0, qty=1, profile_key="TREND_RIDER")
    n.notify_confirm_entry(ticker="SPY", direction="PUT", profile_key="TREND_RIDER",
                           confidence=80, contract=CONTRACT, pending_id="p1")
    n.notify_trade_closed(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                          total_pnl=116.0, leg_count=4, profile_key="TREND_RIDER")
    tiers = _queued_tiers(n)
    # PriorityQueue drains in priority order, not insertion order — the
    # queue reorders by P_*; tier is what this test pins down.
    assert sorted(tiers) == sorted([
        ("critical", "trade_entry"),
        ("critical", "trade_exit"),
        ("critical", "confirm_entry"),
        ("critical", "trade_closed"),
    ])


def test_tier_mapping_general():
    n = _notifier(_FakeSupabase())
    n.notify_session_armed(ticker="SPY", orh=725.62, orl=722.19, profile_key="TREND_RIDER")
    n.notify_gate_watch_started(ticker="SPY", strategy_label="SPY TR", direction="PUT",
                                summary="+7 STRONG", expires_at=datetime.now(ET))
    n.notify_gate_watch_confirmed(ticker="SPY", strategy_label="SPY TR", direction="PUT",
                                  score="+10", confirm_first=False)
    n.notify_gate_watch_ended(ticker="SPY", strategy_label="SPY TR", direction="PUT",
                              reason="expired")
    n.notify_retest_watching(ticker="SPY", direction="PUT", level=722.19,
                             breakout_price=721.40, profile_key="TREND_RIDER")
    n.notify_no_contract(ticker="SPY")
    n.notify_entry_blocked_technicals(ticker="SPY", strategy_label="SPY TR",
                                      direction="PUT", summary="rsi 0/2")
    n.notify_stream_failed(ticker="SPY", contract_symbol=CONTRACT["symbol"])
    n.notify_level_confirmed(ticker="SPY", direction="bearish", level_low=722.19,
                             level_high=722.19, price=721.40, level_id="lvl1")
    n.notify_contract_price_alert(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                                  target_price=1.60, current_price=1.65, direction="above")
    n.notify_insufficient_capital(ticker="SPY", required=500, available=100)
    n.notify_position_recovered(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                                direction="PUT", qty=4, entry_premium=1.20)
    n.notify_sl_grace_started(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                              current_premium=0.80, hard_stop=0.84, grace_seconds=300)
    n.notify_timer_update(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                          current_pnl=45.0, entry_premium=1.20, current_premium=1.65)
    n.notify_expiry_reminder(contract_symbol=CONTRACT["symbol"], days_to_expiry=1,
                             milestone="one_day", qty=4, direction="PUT")
    n.notify_re_entry(ticker="SPY", direction="PUT", contract=CONTRACT, qty=1,
                      entry_premium=1.30, profile_key="TREND_RIDER")
    tiers = _queued_tiers(n)
    assert len(tiers) == 16
    assert all(t == "general" for t, _e in tiers)
    # PriorityQueue drains in priority order, not insertion order.
    assert sorted(e for _t, e in tiers) == sorted([
        "session_armed", "gate_watch_started", "gate_watch_confirmed",
        "gate_watch_ended", "retest_watching", "no_contract",
        "entry_blocked_technicals", "stream_failed", "level_confirmed",
        "contract_price_alert", "insufficient_capital", "position_recovered",
        "sl_grace_started", "timer_update", "expiry_reminder", "re_entry",
    ])


def test_tier_mapping_info():
    n = _notifier(_FakeSupabase())
    n.notify_start(provider="alpaca")
    n.notify_review_ready(review_date="2026-12-07", trade_count=1, net_pnl=116.0)
    n.notify_review_ready_combined(review_date="2026-12-07", total_trade_count=1,
                                   total_net_pnl=116.0)
    n.notify_market_digest_ready(digest_date="2026-12-07")
    n.notify_thesis_ready(ticker="SPY", user_id="u1")
    n.notify_muse_change(title="level added", body="SPY 720", user_id="u1")
    n.notify_zone_alert(title="zone", body="hit", user_ids=["u1"])
    n.notify_brief_event(title="brief", body="ready", user_ids=["u1"])
    n.notify_test(title="test", body="hello")
    tiers = _queued_tiers(n)
    assert len(tiers) == 9
    assert all(t == "info" for t, _e in tiers)


def test_trade_closed_summary_content():
    n = _notifier(_FakeSupabase())
    n.notify_trade_closed(ticker="SPY", contract_symbol=CONTRACT["symbol"],
                          total_pnl=116.0, leg_count=4, profile_key="TREND_RIDER",
                          strategy_id="s1", trade_id="t1")
    _pri, _seq, payload = n._queue.get_nowait()
    title, body, data = payload[0], payload[1], payload[2]
    assert "closed" in title and "+$116.00" in title and "4 legs" in title
    assert "+$116.00" in body
    assert data["total_pnl"] == 116.0 and data["leg_count"] == 4
    assert data["type"] == "trade_closed"


# ── Engine: _finalize_exit decoupling + close summary ───────────────────────

def _engine():
    eng = ORBEngine.__new__(ORBEngine)
    eng.config = {"ticker": "SPY", "active": True, "id": "s1", "strategy_name": "SPY TR",
                  "technicals_gate": {"enabled": True, "required": ["trend", "rsi", "vwap", "orb"],
                                      "mode": "composite", "watch": True}}
    eng.ticker, eng.profile_key, eng.profile = "SPY", "TREND_RIDER", get_profile("TREND_RIDER")
    eng.strategy_id, eng.strategy_name, eng.paper = "s1", "SPY TR", True
    eng.bypass_breakout_window, eng.confirm_entry = True, False
    eng.capital_limit = None
    eng.smart_contracts, eng.budget_otm_mode = False, False
    eng._tick_lock = threading.Lock()
    eng.debug, eng.logger, eng.notifier, eng._hub = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    eng.option_client, eng.stream_manager = None, None
    eng.limit_orders = MagicMock()
    eng._reset_session_state()
    # _reset_session_state leaves these unset on a __new__ engine; set them
    # explicitly the way a live trade would have them.
    eng.exit_manager = MagicMock()
    eng.exit_manager.qty_remaining = 0
    eng.exit_manager.hard_stop = 0.84
    # breakeven_level returns a MagicMock by default — pin it below the
    # hard stop so the breakeven branch in _finalize_exit is a no-op.
    eng.exit_manager.breakeven_level = MagicMock(return_value=0.50)
    eng._active_trade_pnl = 0.0
    eng._active_trade_legs = 0
    eng._session_realized_pnl = 0.0
    eng._overlay_realized_pnl = 0.0
    eng._session_halted = False
    eng._last_loss_by_direction = {}
    eng.active_trade_id = "trade-1"
    eng.trading_client = None
    eng._v2_exit_technicals = lambda p: ("", "")
    eng._armed_levels_snapshot = lambda: {}
    return eng


def _finalize(eng, reason, qty_closed, closing_all, exit_premium, entry_premium=1.20):
    eng._finalize_exit(
        {"reason": reason, "type": "CLOSE_PARTIAL"},
        CONTRACT["symbol"], "PUT", qty_closed, closing_all,
        720.36, exit_premium, entry_premium,
    )


def test_partial_leg_sends_exit_only_no_summary():
    eng = _engine()
    eng._active_trade_pnl = 0.0
    eng._active_trade_legs = 0
    _finalize(eng, "TP1", qty_closed=1, closing_all=False, exit_premium=1.65)
    eng.notifier.notify_exit.assert_called_once()
    eng.notifier.notify_trade_closed.assert_not_called()
    assert eng._active_trade_legs == 1


def test_final_leg_sends_exit_and_close_summary_with_total():
    eng = _engine()
    # Dec 7 SPY 720P shape: TP1 +$45, CASCADE +$44, trail +$17 banked,
    # then the final trail leg +$10 closes the trade.
    eng._active_trade_pnl = 106.0
    eng._active_trade_legs = 3
    _finalize(eng, "RUNNER_TRAIL_STOP", qty_closed=1, closing_all=True, exit_premium=1.30)
    eng.notifier.notify_exit.assert_called_once()
    eng.notifier.notify_trade_closed.assert_called_once()
    kwargs = eng.notifier.notify_trade_closed.call_args.kwargs
    assert kwargs["total_pnl"] == pytest.approx(116.0)
    assert kwargs["leg_count"] == 4
    assert kwargs["trade_id"] == "trade-1"


def test_notify_still_sent_when_log_exit_raises():
    """Decoupling (0.8.09): a log-write failure must never eat the push."""
    eng = _engine()
    eng.logger.log_exit = MagicMock(side_effect=Exception("supabase down"))
    _finalize(eng, "TP1", qty_closed=1, closing_all=False, exit_premium=1.65)
    eng.notifier.notify_exit.assert_called_once()


# ── Tier preference gating ──────────────────────────────────────────────────

def _tokens_with_prefs(prefs):
    return [{"expo_push_token": "ExponentPushToken[test]",
             "notification_preferences": prefs}]


def test_general_opt_out_blocks_general_but_not_critical():
    fake = _FakeSupabase(tokens=_tokens_with_prefs({"general": False}))
    n = _notifier(fake)
    assert n._fetch_tokens(tier=notifier_mod.TIER_GENERAL) == []
    assert n._fetch_tokens(tier=notifier_mod.TIER_INFO) == ["ExponentPushToken[test]"]
    assert n._fetch_tokens(tier=notifier_mod.TIER_CRITICAL) == ["ExponentPushToken[test]"]


def test_info_opt_out_blocks_info_but_not_critical_or_general():
    fake = _FakeSupabase(tokens=_tokens_with_prefs({"info": False}))
    n = _notifier(fake)
    assert n._fetch_tokens(tier=notifier_mod.TIER_INFO) == []
    assert n._fetch_tokens(tier=notifier_mod.TIER_GENERAL) == ["ExponentPushToken[test]"]
    assert n._fetch_tokens(tier=notifier_mod.TIER_CRITICAL) == ["ExponentPushToken[test]"]


def test_critical_false_preference_is_ignored():
    """CRITICAL can never be turned off — even an explicit
    "critical": false value is ignored and the push still goes out."""
    fake = _FakeSupabase(tokens=_tokens_with_prefs(
        {"critical": False, "general": False, "info": False}))
    n = _notifier(fake)
    assert n._fetch_tokens(tier=notifier_mod.TIER_CRITICAL) == ["ExponentPushToken[test]"]
    assert n._fetch_tokens(tier=notifier_mod.TIER_GENERAL) == []
    assert n._fetch_tokens(tier=notifier_mod.TIER_INFO) == []


def test_opt_out_is_a_skip_not_a_failure(monkeypatch, caplog):
    """An opted-out tier must not retry, record a failed delivery, or
    log an ERROR — it is a deliberate skip. CRITICAL to the same user
    still delivers."""
    fake = _FakeSupabase(tokens=_tokens_with_prefs({"general": False}))
    n = _notifier(fake)
    post = _FailingPost(fail_times=0)
    monkeypatch.setattr(notifier_mod.requests, "post", post)
    with caplog.at_level("ERROR", logger="services.strategy.notifier"):
        n._send_all("T", "B", {}, tier=notifier_mod.TIER_GENERAL,
                    event_type="session_armed")
    assert post.calls == 0
    assert fake.inserts == []
    assert "FAILED after" not in caplog.text
    n._send_all("T", "B", {"strategy_id": "s1"},
                tier=notifier_mod.TIER_CRITICAL, event_type="trade_exit")
    assert post.calls == 1
    assert [r["status"] for r in fake.inserts] == ["sent"]
