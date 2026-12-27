"""Tests for the Road-to-$100K daily Robinhood snapshot (0.8.19).

Pure logic + fake Supabase: business-day/holiday skip, partial/zero
refusal, failure keeps stored values, manual-newer precedence, and
401(k) slices never touched.

Run from api/: python -m pytest tests/test_goal_snapshot.py
"""
import os
import sys
from datetime import date, datetime
from types import SimpleNamespace

import pytz
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.briefing.goal_snapshot import (  # noqa: E402
    classify_account, is_business_day, run_daily_snapshot, summarize_accounts,
)

ET = pytz.timezone("America/New_York")


@pytest.fixture(autouse=True)
def no_real_push(monkeypatch):
    """A failed snapshot pushes via StrategyNotifier (0.8.20) — never
    build a real one in tests; and start each test with no LAST_RUN."""
    from services.briefing import goal_snapshot as gs
    monkeypatch.setattr(gs, "_notify_failure", lambda result: None)
    gs.LAST_RUN.clear()
    yield
    gs.LAST_RUN.clear()


# Wed Dec 23, 2026 16:15 ET — a business day.
WED = ET.localize(datetime(2026, 12, 23, 16, 15))

BROKERAGE = [
    {"account_number": "11111395", "type": "margin"},
    {"account_number": "22228916", "type": "cash"},
]
EQUITIES = {"11111395": 12000.10, "22228916": 4457.90}


class _FakeTable:
    def __init__(self, store):
        self._rows = store.setdefault("goal_balances", [])
        self._op = self._payload = None

    def select(self, *_a):
        self._op = "select"
        return self

    def upsert(self, row, on_conflict=None):
        self._op, self._payload = "upsert", row
        return self

    def execute(self):
        if self._op == "upsert":
            for existing in self._rows:
                if existing["account_key"] == self._payload["account_key"]:
                    existing.update(self._payload)
                    return SimpleNamespace(data=[existing])
            self._rows.append(dict(self._payload))
            return SimpleNamespace(data=[self._payload])
        return SimpleNamespace(data=[dict(r) for r in self._rows])


def _sb(store):
    return SimpleNamespace(table=lambda _name: _FakeTable(store))


def _fetch_ok():
    return summarize_accounts(BROKERAGE, lambda n: EQUITIES[n])


# ── Business days ───────────────────────────────────────────────────────────

def test_business_day_weekend_and_holidays():
    assert is_business_day(date(2026, 12, 23))       # Wed
    assert is_business_day(date(2026, 12, 24))       # early close, still a session
    assert not is_business_day(date(2026, 12, 25))   # Christmas (Fri)
    assert not is_business_day(date(2026, 12, 26))   # Saturday
    assert not is_business_day(date(2026, 12, 27))   # Sunday
    assert not is_business_day(date(2027, 1, 1))     # New Year's (Fri)
    assert not is_business_day(date(2026, 4, 3))     # Good Friday 2026
    assert not is_business_day(date(2026, 11, 26))   # Thanksgiving
    assert is_business_day(date(2026, 12, 28))       # Mon after Christmas


def test_snapshot_skips_holiday_and_weekend_without_fetching():
    def boom():
        raise AssertionError("fetch must not run on a non-business day")
    for day in (25, 26, 27):
        result = run_daily_snapshot(
            now=ET.localize(datetime(2026, 12, day, 16, 15)),
            fetch_fn=boom, sb=_sb({}))
        assert result["status"] == "skipped_non_business_day"


# ── Summation guards ────────────────────────────────────────────────────────

def test_summarize_sums_both_brokerage_accounts():
    snap = _fetch_ok()
    assert snap == {"liquid": 16458.0, "roth": None, "brokerage_count": 2}


def test_summarize_refuses_single_account_partial_sum():
    with pytest.raises(ValueError, match="partial"):
        summarize_accounts(BROKERAGE[:1], lambda n: EQUITIES[n])


def test_summarize_refuses_zero_or_missing_equity():
    with pytest.raises(ValueError, match="zero"):
        summarize_accounts(BROKERAGE, lambda n: 0 if n.endswith("8916") else 100)
    with pytest.raises(ValueError):
        summarize_accounts(BROKERAGE, lambda n: None)


def test_summarize_refuses_unclassified_retirement():
    accounts = BROKERAGE + [{"account_number": "33336971",
                             "brokerage_account_type": "ira_traditional"}]
    with pytest.raises(ValueError, match="retirement"):
        summarize_accounts(accounts, lambda n: 100)


def test_classify_roth_only_on_explicit_label():
    assert classify_account({"brokerage_account_type": "ira_roth"}) == "roth"
    assert classify_account({"type": "margin"}) == "brokerage"
    assert classify_account({"type": "cash"}) == "brokerage"


def test_summarize_roth_when_explicitly_present():
    accounts = BROKERAGE + [{"account_number": "33336971",
                             "brokerage_account_type": "ira_roth"}]
    snap = summarize_accounts(
        accounts, lambda n: 545 if n.endswith("6971") else EQUITIES[n])
    assert snap["roth"] == 545 and snap["liquid"] == 16458.0


# ── Snapshot write behavior ─────────────────────────────────────────────────

def test_snapshot_writes_dated_liquid_only():
    store = {"goal_balances": [
        {"account_key": "voya_401k", "amount": 32530,
         "as_of_date": "2026-10-01", "source": "seed"},
    ]}
    result = run_daily_snapshot(now=WED, fetch_fn=_fetch_ok, sb=_sb(store))
    assert result["status"] == "written"
    rows = {r["account_key"]: r for r in store["goal_balances"]}
    assert rows["robinhood_liquid"]["amount"] == 16458.0
    assert rows["robinhood_liquid"]["as_of_date"] == "2026-12-23"
    assert rows["robinhood_liquid"]["source"] == "robinhood_daily"
    # 401(k) untouched; Roth not invented when unreachable.
    assert rows["voya_401k"]["amount"] == 32530
    assert "robinhood_roth" not in rows


def test_snapshot_fetch_failure_keeps_stored_value():
    store = {"goal_balances": [
        {"account_key": "robinhood_liquid", "amount": 16458,
         "as_of_date": "2026-12-17", "source": "seed"},
    ]}
    def fail():
        raise RuntimeError("mfa_required")
    result = run_daily_snapshot(now=WED, fetch_fn=fail, sb=_sb(store))
    assert result["status"] == "fetch_failed"
    row = store["goal_balances"][0]
    assert row["amount"] == 16458 and row["as_of_date"] == "2026-12-17"


def test_snapshot_partial_fetch_never_overwrites():
    store = {"goal_balances": [
        {"account_key": "robinhood_liquid", "amount": 16458,
         "as_of_date": "2026-12-17", "source": "seed"},
    ]}
    def partial():
        return summarize_accounts(BROKERAGE[:1], lambda n: EQUITIES[n])
    result = run_daily_snapshot(now=WED, fetch_fn=partial, sb=_sb(store))
    assert result["status"] == "fetch_failed"
    assert store["goal_balances"][0]["amount"] == 16458


def test_manual_newer_than_snapshot_wins():
    store = {"goal_balances": [
        {"account_key": "robinhood_liquid", "amount": 17000,
         "as_of_date": "2026-12-24", "source": "screenshot"},
    ]}
    result = run_daily_snapshot(now=WED, fetch_fn=_fetch_ok, sb=_sb(store))
    assert result["skipped_newer_manual"] == ["robinhood_liquid"]
    row = store["goal_balances"][0]
    assert row["amount"] == 17000 and row["source"] == "screenshot"
    # Next business day's snapshot overwrites it.
    thu = ET.localize(datetime(2026, 12, 24, 16, 15))
    result = run_daily_snapshot(now=thu, fetch_fn=_fetch_ok, sb=_sb(store))
    assert result["written"] == ["robinhood_liquid"]
    assert store["goal_balances"][0]["source"] == "robinhood_daily"


# ── 0.8.20: failure visibility ──────────────────────────────────────────────

def _failing_fetch():
    raise RuntimeError("mfa_required")


def test_failed_snapshot_pushes_once_and_records_last_run():
    from services.briefing import goal_snapshot as gs
    pushed = []
    result = run_daily_snapshot(now=WED, fetch_fn=_failing_fetch,
                                sb=_sb({"goal_balances": []}),
                                notify_fn=pushed.append)
    assert result["status"] == "fetch_failed"
    assert len(pushed) == 1 and pushed[0]["error"] == "mfa_required"
    assert gs.LAST_RUN["status"] == "fetch_failed" and gs.LAST_RUN["date"] == "2026-12-23"


def test_successful_and_skipped_snapshots_do_not_push():
    from services.briefing import goal_snapshot as gs
    pushed = []
    ok = run_daily_snapshot(now=WED, fetch_fn=_fetch_ok,
                            sb=_sb({"goal_balances": []}), notify_fn=pushed.append)
    assert ok["status"] == "written" and gs.LAST_RUN["status"] == "written"
    sat = ET.localize(datetime(2026, 12, 26, 16, 15))
    skipped = run_daily_snapshot(now=sat, fetch_fn=_failing_fetch,
                                 sb=_sb({"goal_balances": []}), notify_fn=pushed.append)
    assert skipped["status"] == "skipped_non_business_day"
    assert pushed == []


def test_later_success_clears_the_failure_note():
    from services.briefing import goal_snapshot as gs
    run_daily_snapshot(now=WED, fetch_fn=_failing_fetch,
                       sb=_sb({"goal_balances": []}), notify_fn=lambda r: None)
    assert gs.LAST_RUN["status"] == "fetch_failed"
    run_daily_snapshot(now=WED, fetch_fn=_fetch_ok,
                       sb=_sb({"goal_balances": []}), notify_fn=lambda r: None)
    assert gs.LAST_RUN["status"] == "written"
