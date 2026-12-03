"""
Session-end cleanup for pending confirmations (CodeRabbit PR #129 T3).

Since 0.8.08 there is no timer expiry: a confirmation still open at the
4 PM close must be expired by the sweep, not left PENDING overnight — and
rows whose engine no longer exists need a DB-level end-of-session path.
The sweep's old market-hours early-return skipped both, and the bulk
expiry only compared expires_at, which every new row holds at the 2999
sentinel. These tests pin the two halves of that fix: the bulk pass
expires rows whose session has passed, and the sweep route runs the
session-end cleanup even outside market hours.
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.strategy import orb_engine as oe  # noqa: E402
from services.strategy.trade_logger import TradeLogger  # noqa: E402

ET = oe.ET

flask = pytest.importorskip("flask")

import routes.strategy_routes as sr  # noqa: E402


class _FakeQuery:
    """Minimal stand-in for one Supabase postgrest query chain."""

    def __init__(self, calls, rows):
        self._calls = calls
        self._rows = rows

    def update(self, patch):
        self._calls.append(("update", patch))
        return self

    def eq(self, col, val):
        self._calls.append(("eq", col, val))
        return self

    def lt(self, col, val):
        self._calls.append(("lt", col, val))
        return self

    def execute(self):
        return SimpleNamespace(data=list(self._rows))


class _FakeClient:
    """Records one _FakeQuery per .table() call; each query returns the
    next entry of rows_per_query."""

    def __init__(self, rows_per_query=None):
        self.queries = []
        self._rows = rows_per_query or []
        self._n = 0

    def table(self, name):
        calls = []
        self.queries.append((name, calls))
        rows = self._rows[self._n] if self._n < len(self._rows) else []
        self._n += 1
        return _FakeQuery(calls, rows)


def _logger(rows_per_query=None):
    lg = TradeLogger.__new__(TradeLogger)
    lg.client = _FakeClient(rows_per_query)
    return lg


def _cutoff(now, hour, minute=0):
    """The session-end cutoff the bulk pass should use for `now`."""
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0) \
        .astimezone(timezone.utc).isoformat()


# ── bulk expiry: session-based cutoff ─────────────────────────────────────────

def test_bulk_expiry_before_close_only_targets_prior_day_rows():
    lg = _logger()
    now = datetime.now(ET).replace(hour=10, minute=30, second=0, microsecond=0)
    assert lg.expire_stale_pending_confirmations(now=now) == 0
    assert len(lg.client.queries) == 2
    assert all(name == "orb_pending_confirmations" for name, _ in lg.client.queries)
    # pass 1: legacy timer rows (expires_at in the past)
    assert any(c[0] == "lt" and c[1] == "expires_at" for c in lg.client.queries[0][1])
    # pass 2: session-passed rows — cutoff is today 00:00 ET, so a same-day
    # row is never touched during market hours.
    assert ("lt", "created_at", _cutoff(now, 0)) in lg.client.queries[1][1]


def test_bulk_expiry_after_close_targets_todays_rows():
    lg = _logger()
    now = datetime.now(ET).replace(hour=16, minute=30, second=0, microsecond=0)
    assert lg.expire_stale_pending_confirmations(now=now) == 0
    assert ("lt", "created_at", _cutoff(now, 16)) in lg.client.queries[1][1]


def test_bulk_expiry_counts_both_passes():
    lg = _logger(rows_per_query=[[{"id": "a"}], [{"id": "b"}, {"id": "c"}]])
    assert lg.expire_stale_pending_confirmations() == 3


# ── sweep route: session-end cleanup outside market hours ────────────────────

def _sweep_setup(monkeypatch, market_hours):
    eng = MagicMock()
    eng.expire_pending_if_stale.return_value = True
    eng.expire_gate_watch_if_stale.return_value = True
    monkeypatch.setattr(sr, "_all_engines", lambda: [("s1", eng)])
    monkeypatch.setattr(sr, "is_market_hours", lambda: market_hours)
    fake_logger = SimpleNamespace(
        expire_stale_pending_confirmations=MagicMock(return_value=2),
        expire_stale_gate_watches=MagicMock(return_value=1))
    monkeypatch.setattr(sr, "logger_svc", fake_logger)
    app = flask.Flask(__name__)
    app.register_blueprint(sr.strategy_bp)
    return app.test_client(), eng, fake_logger


def test_sweep_runs_session_cleanup_outside_market_hours(monkeypatch):
    client, eng, fake_logger = _sweep_setup(monkeypatch, market_hours=False)
    r = client.post("/strategy/pending-confirmations/sweep", json={})
    assert r.status_code == 200
    data = r.get_json()
    assert data["engine_expired"] == 1
    assert data["bulk_expired"] == 2
    assert data["skipped"] == "outside market hours"
    # gate watches do NOT ride the outside-hours sweep
    eng.expire_gate_watch_if_stale.assert_not_called()
    fake_logger.expire_stale_gate_watches.assert_not_called()


def test_sweep_runs_gate_watches_in_market_hours(monkeypatch):
    client, eng, fake_logger = _sweep_setup(monkeypatch, market_hours=True)
    r = client.post("/strategy/pending-confirmations/sweep", json={})
    assert r.status_code == 200
    data = r.get_json()
    assert data["engine_expired"] == 1
    assert data["bulk_expired"] == 2
    assert data["watches_expired"] == 2   # 1 live engine + 1 bulk
    assert "skipped" not in data
