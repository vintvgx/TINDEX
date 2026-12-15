"""
Estimated-delta leak fix (2026-12-14 review): conversion requires real
greeks, and provenance is conversion-time evidence — never the delta
cache at save time.

Run from api/:  python -m pytest tests/test_exit_conversion_provenance.py
"""
import os
import sys
import threading
import types

import pytest

flask = pytest.importorskip("flask")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import routes.strategy_routes as sr  # noqa: E402
from services.strategy.exit_manager import ExitManager  # noqa: E402
from services.strategy.profiles import get_profile  # noqa: E402

SPEC = {"tp1_mult": 1.30, "min_tp1_dollars": 0.0, "tp2_mult": 1.90, "min_tp2_dollars": 0.0,
        "tp1_close_pct": 0.50, "tp2_close_pct": 0.35}


def _em():
    return ExitManager(1.00, 4, {"orh": 770.0, "orl": 766.0}, "CALL", "23:59",
                       get_profile("TREND_RIDER", dict(SPEC)), is_zero_dte=False)


@pytest.fixture
def setup(monkeypatch):
    em = _em()
    engine = types.SimpleNamespace(
        exit_manager=em, active_trade_id="t1", _tick_lock=threading.Lock(),
        _current_option_price=1.20, _last_underlying_price=768.0,
        _overlay_delta=None, _overlay_delta_source=None, _overlay_delta_at=0.0,
        # Save-time display delta is ESTIMATED in these tests: provenance
        # must still reflect conversion-time evidence, in both directions.
        _overlay_delta_for_display=lambda mid: (-0.66, "estimated", 0.0),
        _ladder_with_stock=lambda e, mid, display_delta=None: e.ladder(),
        debug=types.SimpleNamespace(emit=lambda *a, **k: None))
    monkeypatch.setattr(sr, "_resolve_any_engine", lambda sid: engine)
    events, overrides = [], []
    monkeypatch.setattr(sr, "logger_svc", types.SimpleNamespace(
        update_exit_levels=lambda **kw: True,
        log_v2_event=lambda tid, ev: events.append(ev) or True,
        log_v2_override=lambda tid, ov: overrides.append(ov) or True))
    app = flask.Flask(__name__)
    app.register_blueprint(sr.strategy_bp)
    return app.test_client(), em, engine, events, overrides


def _drain():
    sr._EXIT_PERSIST_POOL.submit(lambda: None).result(timeout=5)


def test_rung_provenance_is_conversion_time_evidence(setup):
    client, em, engine, events, overrides = setup
    r = client.patch("/strategy/configs/s1/exits", json={"tp_rungs": [{
        "id": "a", "premium": 1.60, "qty": 1, "stock_price": 770.0,
        "conversion_delta": 0.42, "conversion_delta_source": "chain",
    }]})
    assert r.status_code == 200
    _drain()
    # VERIFIED from the conversion-time chain greeks — even though the
    # save-time display delta was estimated.
    assert len(events) == 1
    assert events[0]["code"] == "TP_LINE_SET" and events[0]["p"] == "VERIFIED"
    assert events[0]["evidence"]["delta"] == pytest.approx(0.42)
    assert events[0]["evidence"]["delta_source"] == "chain"
    # Evidence is provenance only: never stored on the executable rung.
    stored = em.rungs_public()[0]
    assert "conversion_delta" not in stored
    assert "conversion_delta_source" not in stored
    # PATCH response: estimated display delta, explicitly not eligible.
    exit_state = r.get_json()["exit_state"]
    assert exit_state["delta_source"] == "estimated"
    assert exit_state["delta_conversion_eligible"] is False


def test_missing_evidence_never_upgraded_by_save_time_greeks(setup):
    client, em, engine, events, overrides = setup
    # Real greeks are live at save time now…
    engine._overlay_delta_for_display = lambda mid: (0.42, "snapshot", 5.0)
    r = client.patch("/strategy/configs/s1/exits", json={"tp_rungs": [{
        "id": "a", "premium": 1.60, "qty": 1, "stock_price": 770.0,
    }]})
    assert r.status_code == 200
    _drain()
    # …but a direct-premium edit carries no conversion evidence, so it
    # logs ENGINE with no delta claimed — never retroactively VERIFIED.
    assert len(events) == 1
    assert events[0]["p"] == "ENGINE"
    assert events[0]["evidence"]["delta"] is None
    assert events[0]["evidence"]["delta_source"] is None
    assert r.get_json()["exit_state"]["delta_conversion_eligible"] is True


def test_estimated_conversion_is_rejected(setup):
    client, em, engine, events, overrides = setup
    r = client.patch("/strategy/configs/s1/exits", json={"tp_rungs": [{
        "id": "a", "premium": 1.60, "qty": 1, "stock_price": 770.0,
        "conversion_delta": 0.66, "conversion_delta_source": "estimated",
    }]})
    assert r.status_code == 400
    assert "real greeks" in r.get_json()["message"]
    assert em.rungs_public() == []          # nothing applied

    r = client.patch("/strategy/configs/s1/exits", json={
        "tp1": 1.45, "tp1_conversion_delta": 0.66,
        "tp1_conversion_delta_source": "estimated",
    })
    assert r.status_code == 400
    assert em.tp1 != pytest.approx(1.45)


def test_stock_only_and_direct_premium_still_save_while_estimated(setup):
    client, em, engine, events, overrides = setup
    # Stock-only line: no conversion, no delta needed.
    r = client.patch("/strategy/configs/s1/exits", json={"tp_rungs": [{
        "id": "a", "premium": None, "qty": 1, "stock_price": 770.0,
    }]})
    assert r.status_code == 200
    _drain()
    assert events[0]["p"] == "ENGINE"
    # Direct premium engine TP: also no conversion.
    r = client.patch("/strategy/configs/s1/exits", json={"tp1": 1.45})
    assert r.status_code == 200
    _drain()
    assert em.tp1 == pytest.approx(1.45)
    assert overrides and "evidence" not in overrides[-1]


def test_engine_tp_conversion_evidence_logged(setup):
    client, em, engine, events, overrides = setup
    r = client.patch("/strategy/configs/s1/exits", json={
        "tp1": 1.45, "tp1_conversion_delta": 0.42,
        "tp1_conversion_delta_source": "snapshot",
    })
    assert r.status_code == 200
    _drain()
    assert len(overrides) == 1
    assert overrides[0]["field"] == "tp1"
    assert overrides[0]["evidence"]["delta"] == pytest.approx(0.42)
    assert overrides[0]["evidence"]["delta_source"] == "snapshot"
    assert overrides[0]["evidence"]["provenance"] == "VERIFIED"


def test_log_rung_events_defensive_against_estimated_evidence(monkeypatch):
    events = []
    monkeypatch.setattr(sr, "logger_svc", types.SimpleNamespace(
        log_v2_event=lambda tid, ev: events.append(ev) or True))
    sr._log_rung_events("t1", {}, [{"id": "a", "premium": 1.6, "qty": 1,
                                    "stock_price": 770.0, "source": "edit-card"}],
                        {"a": {"delta": 0.66, "delta_source": "estimated"}})
    assert events[0]["p"] == "ENGINE"
