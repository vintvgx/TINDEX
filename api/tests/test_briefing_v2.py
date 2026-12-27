"""Tests for Briefing v2 (0.8.16): pertinence routing + /briefing routes.

Routing is pure (clock-injected): threshold boundary 6/7, quiet-hours
hold for 7-8, 9-10 override, tier mapping. Route tests run against an
in-memory fake Supabase and cover ingest outcomes incl. dedupe.

Run from api/: python -m pytest tests/test_briefing_v2.py
"""
import os
import sys
from datetime import datetime, time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytz
import pytest
from flask import Flask

os.environ["MUSE_API_KEY"] = "test-key"

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

for _mod in ("supabase", "supabase.lib", "supabase.lib.client_options"):
    sys.modules.setdefault(_mod, MagicMock())
sys.modules["supabase"].Client = MagicMock
sys.modules["supabase"].create_client = MagicMock(return_value=MagicMock())
sys.modules["supabase.lib.client_options"].ClientOptions = MagicMock

from services.briefing.routing import in_quiet_hours, route_news  # noqa: E402
import routes.briefing_routes as briefing_routes  # noqa: E402

ET = pytz.timezone("America/New_York")
MIDDAY = ET.localize(datetime(2026, 12, 15, 12, 0))
OVERNIGHT = ET.localize(datetime(2026, 12, 15, 23, 30))
EARLY = ET.localize(datetime(2026, 12, 15, 6, 59))


# ── Pure routing ────────────────────────────────────────────────────────────

def test_below_threshold_is_noted():
    d = route_news(6, threshold=7, now=MIDDAY)
    assert (d.outcome, d.tier) == ("noted", None)
    assert d.in_daily and not d.notified and not d.held


def test_at_threshold_notifies_general():
    d = route_news(7, threshold=7, now=MIDDAY)
    assert (d.outcome, d.tier) == ("notified", "general")
    assert d.notified and not d.in_daily


def test_eight_is_general_nine_and_ten_critical():
    assert route_news(8, now=MIDDAY).tier == "general"
    assert route_news(9, now=MIDDAY).tier == "critical"
    assert route_news(10, now=MIDDAY).tier == "critical"


def test_quiet_hours_hold_seven_and_eight():
    for score in (7, 8):
        d = route_news(score, now=OVERNIGHT)
        assert d.outcome == "held" and d.held and d.in_daily and not d.notified
    assert route_news(7, now=EARLY).outcome == "held"


def test_nine_ten_override_quiet_hours():
    for score in (9, 10):
        d = route_news(score, now=OVERNIGHT)
        assert d.outcome == "notified" and d.tier == "critical"


def test_quiet_hours_boundaries_wrap_midnight():
    start, end = time(22, 0), time(7, 0)
    at = lambda h, m=0: ET.localize(datetime(2026, 12, 15, h, m))
    assert in_quiet_hours(at(22), start, end)
    assert in_quiet_hours(at(0, 30), start, end)
    assert not in_quiet_hours(at(7), start, end)
    assert not in_quiet_hours(at(21, 59), start, end)


def test_quiet_hours_disabled_when_start_equals_end():
    assert not in_quiet_hours(OVERNIGHT, time(22, 0), time(22, 0))
    d = route_news(7, quiet_start=time(22, 0), quiet_end=time(22, 0),
                   now=OVERNIGHT)
    assert d.outcome == "notified"


def test_custom_threshold():
    assert route_news(7, threshold=8, now=MIDDAY).outcome == "noted"
    assert route_news(8, threshold=8, now=MIDDAY).outcome == "notified"


# ── Routes (fake Supabase) ──────────────────────────────────────────────────

class _FakeTable:
    """Just enough of the supabase-py query builder for briefing_routes,
    backed by a shared dict of table name -> list of row dicts."""

    def __init__(self, store, name):
        self._rows = store.setdefault(name, [])
        self._filters = []
        self._op = None
        self._payload = None
        self._limit = None
        self._order = None

    def select(self, *_a):
        self._op = "select"
        return self

    def insert(self, row):
        self._op, self._payload = "insert", row
        return self

    def upsert(self, row, on_conflict=None):
        self._op, self._payload = "upsert", (row, on_conflict)
        return self

    def update(self, row):
        self._op, self._payload = "update", row
        return self

    def eq(self, col, val):
        self._filters.append(lambda r, c=col, v=val: r.get(c) == v)
        return self

    def in_(self, col, vals):
        self._filters.append(lambda r, c=col, v=set(vals): r.get(c) in v)
        return self

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _matching(self):
        rows = [r for r in self._rows if all(f(r) for f in self._filters)]
        if self._order:
            col, desc = self._order
            rows.sort(key=lambda r: str(r.get(col) or ""), reverse=desc)
        return rows[: self._limit] if self._limit else rows

    def execute(self):
        if self._op == "insert":
            row = dict(self._payload)
            # Enforce the unique dedupe_key like Postgres would.
            if any(r.get("dedupe_key") == row.get("dedupe_key")
                   for r in self._rows if row.get("dedupe_key")):
                raise Exception("duplicate key value violates unique constraint")
            row.setdefault("id", f"id-{len(self._rows) + 1}")
            row.setdefault("created_at", "2026-12-15T12:00:00+00:00")
            self._rows.append(row)
            return SimpleNamespace(data=[row])
        if self._op == "upsert":
            row, conflict = self._payload
            keys = [k.strip() for k in (conflict or "").split(",") if k.strip()]
            for existing in self._rows:
                if keys and all(existing.get(k) == row.get(k) for k in keys):
                    existing.update(row)
                    return SimpleNamespace(data=[existing])
            row = dict(row)
            row.setdefault("id", f"id-{len(self._rows) + 1}")
            self._rows.append(row)
            return SimpleNamespace(data=[row])
        if self._op == "update":
            matched = self._matching()
            for r in matched:
                r.update(self._payload)
            return SimpleNamespace(data=matched)
        return SimpleNamespace(data=self._matching())


@pytest.fixture()
def env():
    store = {}
    client = MagicMock()
    client.table.side_effect = lambda name: _FakeTable(store, name)
    svc = SimpleNamespace(client=client)
    briefing_routes._notifier = None
    app = Flask(__name__)
    app.register_blueprint(briefing_routes.bp)
    app.register_blueprint(briefing_routes.muse_bp)
    with patch.object(briefing_routes, "get_supabase_service",
                      return_value=svc):
        yield app.test_client(), store
    briefing_routes._notifier = None


HEADERS = {"X-Muse-Key": "test-key"}


def _ingest(client, **over):
    body = {"ticker": "IREN", "headline": "GPU financing closes",
            "source": "PR Newswire", "score": 8, "rationale": "proof test"}
    body.update(over)
    return client.post("/briefing/news", json=body, headers=HEADERS)


def test_ingest_requires_key(env):
    client, _ = env
    resp = client.post("/briefing/news",
                       json={"ticker": "IREN", "headline": "x", "score": 8})
    assert resp.status_code == 401


def test_ingest_validates_score(env):
    client, _ = env
    assert _ingest(client, score=11).status_code == 400
    assert _ingest(client, score="8").status_code == 400
    assert _ingest(client, score=True).status_code == 400


def test_ingest_notified_dispatches_push(env):
    client, store = env
    with patch.object(briefing_routes, "_dispatch_push") as dispatch:
        # Midday ET is not guaranteed at test runtime; pin routing clock
        # by disabling quiet hours via settings instead.
        client.put("/briefing/settings", json={
            "quiet_hours_start": "22:00", "quiet_hours_end": "22:00"})
        resp = _ingest(client)
    assert resp.status_code == 201
    data = resp.get_json()["data"]
    assert data["outcome"] == "notified" and data["tier"] == "general"
    assert data["item"]["notified"] is True
    dispatch.assert_called_once()
    assert len(store["briefing_news_items"]) == 1


def test_ingest_below_threshold_noted_no_push(env):
    client, _ = env
    with patch.object(briefing_routes, "_dispatch_push") as dispatch:
        resp = _ingest(client, score=5, headline="Analyst tweaks target")
    data = resp.get_json()["data"]
    assert data["outcome"] == "noted" and data["tier"] is None
    assert data["item"]["in_daily"] is True
    dispatch.assert_not_called()


def test_ingest_duplicate_deduped(env):
    client, store = env
    client.put("/briefing/settings", json={
        "quiet_hours_start": "22:00", "quiet_hours_end": "22:00"})
    with patch.object(briefing_routes, "_dispatch_push"):
        first = _ingest(client)
        second = _ingest(client)  # same ticker+headline → same dedupe_key
    assert first.get_json()["data"]["outcome"] == "notified"
    assert second.get_json()["data"]["outcome"] == "duplicate"
    assert len(store["briefing_news_items"]) == 1


def test_push_failure_holds_item(env):
    client, store = env
    client.put("/briefing/settings", json={
        "quiet_hours_start": "22:00", "quiet_hours_end": "22:00"})
    with patch.object(briefing_routes, "_dispatch_push",
                      side_effect=RuntimeError("expo down")):
        resp = _ingest(client, score=9)
    data = resp.get_json()["data"]
    assert data["outcome"] == "held"
    row = store["briefing_news_items"][0]
    assert row["notified"] is False and row["held"] is True
    assert row["in_daily"] is True


def test_ingest_price_move_kind_and_validation(env):
    client, store = env
    with patch.object(briefing_routes, "_dispatch_push"):
        resp = _ingest(client, kind="price_move", score=7,
                       headline="IREN -8.2% intraday, no catalyst found")
    assert resp.status_code == 201
    assert resp.get_json()["data"]["item"]["kind"] == "price_move"
    feed = client.get("/briefing/news").get_json()["data"]
    assert feed[0]["kind"] == "price_move"
    # Default kind is news; bogus kinds are rejected.
    resp = _ingest(client, score=5, headline="Analyst tweaks target")
    assert resp.get_json()["data"]["item"]["kind"] == "news"
    assert _ingest(client, kind="rumor").status_code == 400
    assert _ingest(client, kind=7).status_code == 400
    assert len(store["briefing_news_items"]) == 2


def test_seed_fallback_carries_scoreboard_start_prices():
    seed = {(r["ticker"], r["kind"]): r
            for r in briefing_routes._SEED_TRACKED}
    assert seed[("OCGN", "holding")]["start_price"] == 0.8088
    assert seed[("SLS", "swap_candidate")]["start_price"] == 14.105
    assert seed[("MU", "swap_candidate")]["start_date"] == "2026-12-14"
    assert seed[("NBIS", "holding")]["start_price"] is None


def test_settings_round_trip_and_validation(env):
    client, _ = env
    got = client.get("/briefing/settings").get_json()["data"]
    assert got["pertinence_threshold"] == 7  # default before any PUT
    resp = client.put("/briefing/settings",
                      json={"pertinence_threshold": 8, "daily_time": "07:30"})
    assert resp.status_code == 200
    got = client.get("/briefing/settings").get_json()["data"]
    assert got["pertinence_threshold"] == 8 and got["daily_time"] == "07:30"
    assert client.put("/briefing/settings",
                      json={"pertinence_threshold": 0}).status_code == 400
    assert client.put("/briefing/settings",
                      json={"daily_time": "25:00"}).status_code == 400


def test_tracked_names_crud(env):
    client, _ = env
    resp = client.post("/briefing/tracked-names", json={
        "ticker": "SLS", "kind": "swap_candidate",
        "replaces_ticker": "OCGN", "reasoning": "won its binary"})
    assert resp.status_code == 200
    rows = client.get("/briefing/tracked-names").get_json()["data"]
    assert [r["ticker"] for r in rows] == ["SLS"]
    client.delete("/briefing/tracked-names/SLS?kind=swap_candidate")
    assert client.get("/briefing/tracked-names").get_json()["data"] == []
    assert client.post("/briefing/tracked-names",
                       json={"ticker": "SLS", "kind": "bogus"}).status_code == 400
    resp = client.post("/briefing/tracked-names", json={
        "ticker": "SLS", "kind": "swap_candidate",
        "replaces_ticker": "OCGN", "start_price": 14.105,
        "start_date": "2026-12-14"})
    assert resp.get_json()["data"]["start_price"] == 14.105
    assert client.post("/briefing/tracked-names", json={
        "ticker": "SLS", "kind": "swap_candidate",
        "start_price": -1}).status_code == 400
    assert client.post("/briefing/tracked-names", json={
        "ticker": "SLS", "kind": "swap_candidate",
        "start_date": "12/14/2026"}).status_code == 400


def test_daily_publish_and_latest(env):
    client, _ = env
    assert client.get("/briefing/daily").get_json()["data"] is None
    payload = {"portfolio": {"value": 61208, "pacing": {
                   "needed_per_month": 2900,
                   "contributions_per_month": 860, "market_owes": 2040}},
               "holdings": [{"ticker": "IREN"}],
               "swap_watch": [{"holding_ticker": "OCGN",
                               "candidate_ticker": "SLS",
                               "holding_since_start_pct": -2.0,
                               "candidate_since_start_pct": 5.0}],
               "attention": [], "upcoming": [], "notes": [],
               "checkpoints": [{"ticker": "IREN", "label": "$4B ARR",
                                "due": "2027-01-31", "status": "pending"}],
               "payday": {"is_payday": True,
                          "buys": [{"ticker": "VOO", "amount": 50}]}}
    resp = client.post("/briefing/daily",
                       json={"date": "2026-12-15", "payload": payload,
                             "silent": True},
                       headers=HEADERS)
    assert resp.status_code == 200
    latest = client.get("/briefing/daily").get_json()["data"]
    assert latest["date"] == "2026-12-15"
    assert latest["payload"]["portfolio"]["value"] == 61208
    assert latest["payload"]["version"] == "briefing-v2"
    assert latest["payload"]["checkpoints"][0]["status"] == "pending"
    assert latest["payload"]["payday"]["buys"][0]["ticker"] == "VOO"
    assert latest["payload"]["portfolio"]["pacing"]["market_owes"] == 2040
    assert client.post("/briefing/daily",
                       json={"payload": {"checkpoints": {}}},
                       headers=HEADERS).status_code == 400
    assert client.post("/briefing/daily",
                       json={"payload": {"payday": {"buys": {}}}},
                       headers=HEADERS).status_code == 400
    # Bad payload shape is rejected, and publish needs the key.
    assert client.post("/briefing/daily",
                       json={"payload": {"holdings": {}}},
                       headers=HEADERS).status_code == 400
    assert client.post("/briefing/daily",
                       json={"payload": payload}).status_code == 401


def test_push_data_carries_news_item_id(env):
    """Exact-context tap: the push payload must name the ingested item so
    the app can scroll to and highlight that exact card."""
    client, store = env
    client.put("/briefing/settings", json={
        "quiet_hours_start": "22:00", "quiet_hours_end": "22:00"})
    fake_notifier = MagicMock()
    with patch.object(briefing_routes, "_notifier", fake_notifier):
        resp = _ingest(client, score=8)
    assert resp.status_code == 201
    item_id = resp.get_json()["data"]["item"]["id"]
    assert item_id
    fake_notifier.notify_briefing_news.assert_called_once()
    kwargs = fake_notifier.notify_briefing_news.call_args.kwargs
    assert kwargs["data"]["news_item_id"] == item_id


def test_daily_publish_verdict_validation(env):
    """H/B/S confluence contract: verdict+confluence optional as a set,
    but malformed values are rejected with a clear error."""
    client, _ = env

    def publish(payload):
        return client.post("/briefing/daily",
                           json={"date": "2026-12-16", "payload": payload,
                                 "silent": True},
                           headers=HEADERS)

    # Well-formed verdicts on holdings and swap candidates publish and
    # round-trip untouched (payload is JSONB pass-through).
    ok = {"holdings": [{"ticker": "ONDS", "avg_cost": 9.72, "price": 3.73,
                        "day_pct": -1.2, "direction": "falling",
                        "direction_label": "falling 3w",
                        "verdict": "H", "confluence": 5,
                        "why": "Floor holds at 800 shares."},
                       {"ticker": "VOO", "verdict": "H", "confluence": 9}],
          "swap_watch": [{"holding_ticker": "OCGN", "candidate_ticker": "SLS",
                          "verdict": "B", "confluence": 5,
                          "why": "Already won its binary."}]}
    resp = publish(ok)
    assert resp.status_code == 200
    latest = client.get("/briefing/daily").get_json()["data"]
    assert latest["payload"]["holdings"][0]["verdict"] == "H"
    assert latest["payload"]["holdings"][0]["confluence"] == 5
    assert latest["payload"]["swap_watch"][0]["verdict"] == "B"

    # No verdict at all (pre-H/B/S payloads) still publishes.
    assert publish({"holdings": [{"ticker": "IREN"}]}).status_code == 200

    bad_cases = [
        ({"holdings": [{"ticker": "IREN", "verdict": "X",
                        "confluence": 5}]}, "verdict"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S"}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S",
                        "confluence": 0}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S",
                        "confluence": 11}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S",
                        "confluence": 7.5}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S",
                        "confluence": "7"}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "verdict": "S",
                        "confluence": True}]}, "confluence"),
        ({"holdings": [{"ticker": "IREN", "confluence": 99}]}, "confluence"),
        ({"swap_watch": [{"holding_ticker": "OCGN",
                          "candidate_ticker": "SLS",
                          "verdict": "buy", "confluence": 5}]}, "verdict"),
        ({"holdings": [{"ticker": "IREN", "direction": "up"}]}, "direction"),
        ({"holdings": ["IREN"]}, "object"),
    ]
    for payload, needle in bad_cases:
        resp = publish(payload)
        assert resp.status_code == 400, payload
        assert needle in resp.get_json()["error"], payload


# ── /muse aliases (Bandit's credential forwards /muse/* only) ───────────────

def test_muse_alias_daily_publish_and_auth(env):
    client, _ = env
    payload = {"portfolio": {"value": 61208},
               "holdings": [{"ticker": "IREN", "verdict": "H",
                             "confluence": 5, "direction": "falling"}]}
    # No key → 401, same as the original route.
    assert client.post("/muse/briefing/daily",
                       json={"payload": payload}).status_code == 401
    assert client.post("/muse/briefing/daily",
                       json={"payload": payload},
                       headers={"X-Muse-Key": "wrong"}).status_code == 401
    # Validation is the handler's, unchanged.
    assert client.post("/muse/briefing/daily",
                       json={"payload": {"holdings": {}}},
                       headers=HEADERS).status_code == 400
    resp = client.post("/muse/briefing/daily",
                       json={"date": "2026-12-15", "payload": payload,
                             "silent": True},
                       headers=HEADERS)
    assert resp.status_code == 200
    assert resp.get_json()["data"]["date"] == "2026-12-15"
    # Published through the alias, readable through the app route.
    latest = client.get("/briefing/daily").get_json()["data"]
    assert latest["date"] == "2026-12-15"
    assert latest["payload"]["portfolio"]["value"] == 61208


def test_muse_alias_news_ingest_auth_dedupe_and_push(env):
    client, store = env
    body = {"ticker": "IREN", "headline": "GPU financing closes",
            "source": "PR Newswire", "score": 8, "rationale": "proof test"}
    assert client.post("/muse/briefing/news", json=body).status_code == 401
    assert client.post("/muse/briefing/news",
                       json={**body, "score": 11},
                       headers=HEADERS).status_code == 400
    client.put("/briefing/settings", json={
        "quiet_hours_start": "22:00", "quiet_hours_end": "22:00"})
    with patch.object(briefing_routes, "_dispatch_push") as dispatch:
        first = client.post("/muse/briefing/news", json=body,
                            headers=HEADERS)
        # Same story via the original path dedupes against the alias row.
        second = _ingest(client)
        third = client.post("/muse/briefing/news", json=body,
                            headers=HEADERS)
    assert first.status_code == 201
    data = first.get_json()["data"]
    assert data["outcome"] == "notified" and data["tier"] == "general"
    assert data["item"]["notified"] is True
    dispatch.assert_called_once()
    assert second.get_json()["data"]["outcome"] == "duplicate"
    assert third.get_json()["data"]["outcome"] == "duplicate"
    assert len(store["briefing_news_items"]) == 1


# ── Road to $100K goal balances (0.8.19) ────────────────────────────────────

def test_goal_balances_seed_fallback_totals_and_last_updated(env):
    client, _ = env
    data = client.get("/briefing/goal-balances").get_json()["data"]
    assert data["seeded"] is True
    assert data["total"] == 59714
    assert data["goal_pct"] == 59.7
    assert data["liquid"] == 16458
    assert data["locked"] == 43256
    assert data["to_go"] == 40286
    # Freshest slice wins the line; stale 401(k) dates still ride along.
    assert data["last_updated"] == "2026-12-17"
    by_key = {a["account_key"]: a for a in data["accounts"]}
    assert by_key["voya_401k"]["as_of_date"] == "2026-10-01"
    assert by_key["voya_401k"]["stale"] is True
    assert by_key["robinhood_liquid"]["liquidity"] == "liquid"
    assert by_key["robinhood_roth"]["liquidity"] == "locked"
    assert by_key["voya_401k"]["share_pct"] == 54.5


def test_goal_balances_put_manual_edit_recomputes(env):
    client, store = env
    resp = client.put("/briefing/goal-balances", json={"accounts": [
        {"account_key": "voya_401k", "amount": 34000,
         "as_of_date": "2026-12-23"},
    ]})
    assert resp.status_code == 200
    row = store["goal_balances"][0]
    assert row["source"] == "manual" and row["amount"] == 34000
    # Unwritten slices fall back to their dated seed, never a silent $0:
    # 16458 + 545 + 34000 + 10181.
    data = resp.get_json()["data"]
    assert data["total"] == 61184
    assert data["last_updated"] == "2026-12-23"


def test_goal_balances_validation(env):
    client, _ = env
    bad = [
        {"accounts": [{"account_key": "voya_401k", "amount": -1,
                       "as_of_date": "2026-12-23"}]},
        {"accounts": [{"account_key": "voya_401k", "amount": "34000",
                       "as_of_date": "2026-12-23"}]},
        {"accounts": [{"account_key": "voya_401k", "amount": True,
                       "as_of_date": "2026-12-23"}]},
        {"accounts": [{"account_key": "voya_401k", "amount": 34000,
                       "as_of_date": "12/23/2026"}]},
        {"accounts": [{"account_key": "voya_401k", "amount": 34000,
                       "as_of_date": "2999-01-01"}]},
        {"accounts": [{"account_key": "checking", "amount": 1,
                       "as_of_date": "2026-12-23"}]},
        {"accounts": [{"account_key": "voya_401k", "amount": 1,
                       "as_of_date": "2026-12-23", "source": "plaid"}]},
        {"accounts": [{"account_key": "robinhood_liquid", "amount": 99999,
                       "as_of_date": "2026-12-23",
                       "source": "robinhood_daily"}]},
        {"accounts": []},
        {},
    ]
    for body in bad:
        assert client.put("/briefing/goal-balances",
                          json=body).status_code == 400, body


def test_goal_balances_muse_requires_key(env):
    client, _ = env
    assert client.get("/muse/briefing/goal-balances").status_code == 401
    assert client.patch("/muse/briefing/goal-balances", json={
        "account": "trowe_401k", "amount": 11000,
        "as_of_date": "2026-12-23"}).status_code == 401
    assert client.patch("/muse/briefing/goal-balances", json={
        "account": "trowe_401k", "amount": 11000,
        "as_of_date": "2026-12-23"},
        headers={"X-Muse-Key": "wrong"}).status_code == 401


def test_goal_balances_muse_screenshot_update(env):
    client, store = env
    # Seed all four through the Muse path, then update one from a
    # screenshot — source audit + last_updated must follow the write.
    seed = client.patch("/muse/briefing/goal-balances", headers=HEADERS, json={
        "accounts": [
            {"account": "robinhood_liquid", "amount": 16458,
             "as_of_date": "2026-12-17", "source": "seed"},
            {"account": "robinhood_roth", "amount": 545,
             "as_of_date": "2026-12-17", "source": "seed"},
            {"account": "voya_401k", "amount": 32530,
             "as_of_date": "2026-10-01", "source": "seed"},
            {"account": "trowe_401k", "amount": 10181,
             "as_of_date": "2026-10-01", "source": "seed"},
        ]})
    assert seed.status_code == 200
    resp = client.patch("/muse/briefing/goal-balances", headers=HEADERS, json={
        "account": "trowe_401k", "amount": 11250.75,
        "as_of_date": "2026-12-23"})
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert data["seeded"] is False
    assert data["last_updated"] == "2026-12-23"
    assert data["total"] == 60783.75
    by_key = {a["account_key"]: a for a in data["accounts"]}
    assert by_key["trowe_401k"]["source"] == "screenshot"
    assert by_key["trowe_401k"]["stale"] is False
    assert by_key["voya_401k"]["stale"] is True
    stored = {r["account_key"]: r for r in store["goal_balances"]}
    assert stored["trowe_401k"]["updated_at"]
    # Muse GET reads the same payload back.
    got = client.get("/muse/briefing/goal-balances",
                     headers=HEADERS).get_json()["data"]
    assert got["total"] == data["total"]


def test_goal_balances_muse_validation_matches_app(env):
    client, _ = env
    resp = client.patch("/muse/briefing/goal-balances", headers=HEADERS, json={
        "account": "voya_401k", "amount": -5, "as_of_date": "2026-12-23"})
    assert resp.status_code == 400


# ── Road to $100K 0.8.20: pace + snapshot status ────────────────────────────

def test_goal_balances_payload_has_pace_and_snapshot_status(env):
    from routes import briefing_routes as br
    from services.briefing import goal_snapshot as gs
    gs.LAST_RUN.clear()
    payload = br._goal_balances_payload(br._SEED_GOAL_BALANCES, seeded=True)
    pace = payload["pace"]
    assert pace["target_date"] == "2027-12-31"
    assert pace["months_left"] >= 1
    assert pace["monthly_needed"] == round(payload["to_go"] / pace["months_left"], 2)
    assert payload["snapshot"] is None          # nothing has run yet
    gs.LAST_RUN.update({"status": "fetch_failed", "date": "2026-12-28", "error": "mfa"})
    assert br._goal_balances_payload(br._SEED_GOAL_BALANCES)["snapshot"]["status"] == "fetch_failed"
    gs.LAST_RUN.clear()
