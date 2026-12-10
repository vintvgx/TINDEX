"""
ORB monitoring, options contract monitor, and unified service management routes.

Global service singletons (ORB_SERVICE, OPTIONS_MONITOR_SERVICE) live here so
they are never duplicated across the process.
"""

import asyncio
import json
import os
import threading
from datetime import datetime, timezone

import requests
from flask import Blueprint, jsonify, request

from log.logging_config import get_logger
from services.tindex.orb_service import OrbService
from services.alpaca.alpaca_streaming_service import AlpacaStreamingService
from services.tradier.tradier_streaming_service import TradierStreamingService
from services.alpaca.options_contract_monitor import (
    get_options_contract_monitor,
    reset_options_contract_monitor,
)
from services.supabase.supabase_service import get_supabase_service

logger = get_logger(__name__)

bp = Blueprint("monitoring", __name__)

# ── Global service state ──────────────────────────────────────────────────────

ORB_SERVICE = None
ORB_TASK = None

OPTIONS_MONITOR_SERVICE = None
OPTIONS_MONITOR_TASK = None

orb_lock = threading.Lock()
options_monitor_lock = threading.Lock()

# "Live since" per service, for the admin status screen — set on a genuine
# start (not on an "already running" no-op), cleared on stop. A plain dict is
# fine here: every read/write already happens under the matching service's
# own lock (orb_lock / options_monitor_lock).
SERVICE_LIVE_SINCE: dict[str, str] = {}


def _mark_live(name: str):
    SERVICE_LIVE_SINCE[name] = datetime.now(timezone.utc).isoformat()


def _mark_stopped(name: str):
    SERVICE_LIVE_SINCE.pop(name, None)


# ── Service factory ──────────────────────────────────────────────────────────

def get_orb_service(provider: str = "alpaca") -> OrbService:
    streaming = TradierStreamingService() if provider.lower() == "tradier" else AlpacaStreamingService()
    return OrbService(streaming)


# ── ORB routes ────────────────────────────────────────────────────────────────

def start_orb_service(provider: str = "alpaca", debug_mode: bool = False,
                       notify: bool = True) -> dict:
    """
    Core start logic shared by the /tindex/orb/start route and app.py's
    boot-time auto-start. A single entry point here means the two can never
    race each other into creating duplicate OrbService instances/threads —
    the whole check-then-create sequence is under orb_lock, not just the
    "already running" read.

    notify=False is used by app.py's boot-time auto-start — a silent
    self-heal (which could fire on any redeploy, not just once a day) should
    be logged, not re-sent as if it were the normal morning "ORB Service +
    Engine started" push. Only the explicit /tindex/orb/start route (the
    9:20 AM cron, or a manual call) notifies.
    """
    global ORB_SERVICE, ORB_TASK
    with orb_lock:
        if ORB_SERVICE and ORB_SERVICE.is_running:
            return {"success": True, "message": "ORB service already running", "already_running": True}

        ORB_SERVICE = get_orb_service(provider=provider)

        def run_orb():
            if ORB_SERVICE is not None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(ORB_SERVICE.start(debug_mode=debug_mode))

        ORB_TASK = threading.Thread(target=run_orb, daemon=True)
        ORB_TASK.start()
        _mark_live("orb")

    # Ensure strategy engines are live. The "started" notification used to be
    # sent via next(iter(_engines.values())).notifier — meaning it silently
    # never fired at all whenever _engines was empty (no saved strategies
    # configured, e.g. immediate-trade-only usage), since the whole call was
    # gated on _engines being non-empty first. StrategyNotifier only needs a
    # Supabase client, not an existing engine, so it's constructed directly
    # here instead — decoupled from whether any strategy exists.
    try:
        from services.strategy.scheduler import init_scheduler as _init_sched
        from services.strategy.notifier import StrategyNotifier
        from routes.strategy_routes import _engines
        for _eng in _engines.values():
            _init_sched(_eng)
        if notify:
            StrategyNotifier(get_supabase_service().client).notify_start(provider)
    except Exception as _e:
        logger.warning("[ORB Start] Engine check failed: %s", _e)

    message = "ORB Service + Engine started"
    if debug_mode:
        message += " (DEBUG MODE: Market hours check bypassed)"
    return {"success": True, "message": message, "debug_mode": debug_mode, "provider": provider}


@bp.route("/tindex/orb/start", methods=["POST"])
def start_orb_monitoring():
    try:
        debug_mode = request.args.get("debug", "").lower() == "true"
        provider = request.args.get("provider", "alpaca").lower()
        try:
            body = request.get_json(silent=True) or {}
            debug_mode = debug_mode or bool(body.get("debug", False))
            provider = body.get("provider", provider).lower()
        except Exception as e:
            logger.error("Failed to retrieve request data: %s", e)

        result = start_orb_service(provider=provider, debug_mode=debug_mode)
        return jsonify(result)

    except Exception as e:
        logger.error("Failed to start ORB monitoring: %s", e)
        return jsonify({"error": str(e)}), 500


@bp.route("/tindex/orb/stop", methods=["POST"])
def stop_orb_monitoring():
    global ORB_SERVICE
    try:
        with orb_lock:
            if ORB_SERVICE and ORB_SERVICE.is_running:
                asyncio.run(ORB_SERVICE.stop())
                ORB_SERVICE = None
                _mark_stopped("orb")
                return jsonify({"success": True, "message": "ORB monitoring stopped"})
        return jsonify({"message": "ORB service not running"})
    except Exception as e:
        logger.error("Failed to stop ORB monitoring: %s", e)
        return jsonify({"error": str(e)}), 500


# Seconds without a bar (during market hours) before the feed is considered
# stale rather than just quiet. Bars arrive roughly every 60s per ticker;
# 180s gives room for an occasional slow tick without false-alarming. Used by
# the /tindex/orb/status health check (surfaced on the admin status screen) —
# purely informational now that the auto-restart watchdog has been removed.
STALE_FEED_THRESHOLD_SEC = 180


def get_orb_health() -> dict:
    """
    Backing data for /tindex/orb/status and the admin status screen.

    is_running=True alone is NOT sufficient — the 2026-07-09 outage showed
    OrbService reporting itself as running (and firing the "started" push)
    while the underlying stream had gone silent. seconds_since_last_bar is
    the real liveness signal: a bar actually arriving proves data is flowing.
    """
    with orb_lock:
        if not (ORB_SERVICE and hasattr(ORB_SERVICE, "is_running") and ORB_SERVICE.is_running):
            return {"running": False, "healthy": False, "live_since": None}

        from services.utils.orb_data_hub import get_orb_data_hub
        hub = get_orb_data_hub()
        stale_secs = hub.seconds_since_last_bar()
        market_hours = ORB_SERVICE.is_market_hours()
        # Outside market hours (or before the first bar has ever arrived that
        # session) a quiet feed is expected, not an outage.
        stale = market_hours and (stale_secs is None or stale_secs > STALE_FEED_THRESHOLD_SEC)

        return {
            "running": True,
            "calculation_phase": getattr(ORB_SERVICE, "calculation_phase", False),
            "active_tickers": list(getattr(ORB_SERVICE, "active_tickers", set())),
            "orb_ranges_count": len(getattr(ORB_SERVICE, "orb_ranges", {})),
            "seconds_since_last_bar": stale_secs,
            "market_hours": market_hours,
            "healthy": not stale,
            "live_since": SERVICE_LIVE_SINCE.get("orb"),
        }


@bp.route("/tindex/orb/status", methods=["GET"])
def get_orb_status():
    return jsonify(get_orb_health())


# Automated force-restart (the "watchdog") was removed 2026-07-14. It was
# meant to recover a stale/dead feed, but ended up causing more damage than
# it prevented: every restart it triggered risked losing in-memory exit-
# management state for open positions (see
# docs/incidents/2026-07-14-position-lost-on-restart.md), and — until the
# same-day event-loop/connection-limit fixes — could itself hammer Alpaca's
# stream with duplicate connection attempts. The service has a known,
# fixed operating window (9:30-16:00 ET); the admin status screen
# (mobile: Profile → Admin → Service Status) plus existing push notifications
# now cover the "is something actually wrong" visibility this was meant to
# provide, with a human deciding whether/when to restart instead of an
# unattended process doing it every 2 minutes.


# ── Options contract monitor routes ──────────────────────────────────────────

def start_contracts_monitor_core(debug_mode: bool = False) -> dict:
    """
    Core start logic shared by the /contracts/monitor/start route and app.py's
    boot-time auto-start — same fix as start_orb_service /
    the boot self-heal in app.py (see start_orb_service's
    docstring for the 2026-07-09 incident this pattern exists to prevent).
    OPTIONS_MONITOR_SERVICE is a plain in-process global with no cron backstop,
    so a mid-session Railway restart (redeploy, platform restart, crash) wipes
    it to None with nothing to bring it back until someone notices tracked
    contracts have stopped being monitored and manually hits this route again.
    """
    global OPTIONS_MONITOR_SERVICE, OPTIONS_MONITOR_TASK

    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and OPTIONS_MONITOR_SERVICE.is_running:
            return {"message": "Options contract monitor already running", "already_running": True}

    OPTIONS_MONITOR_SERVICE = get_options_contract_monitor()
    if debug_mode:
        OPTIONS_MONITOR_SERVICE._is_market_hours = lambda: True

    def run_monitor():
        if OPTIONS_MONITOR_SERVICE is not None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(OPTIONS_MONITOR_SERVICE.start())

    OPTIONS_MONITOR_TASK = threading.Thread(target=run_monitor, daemon=True)
    OPTIONS_MONITOR_TASK.start()
    _mark_live("contracts")

    message = "Options contract monitor started"
    if debug_mode:
        message += " (DEBUG MODE: market hours check bypassed)"
    return {"success": True, "message": message, "debug_mode": debug_mode}


@bp.route("/contracts/monitor/start", methods=["POST"])
def start_contracts_monitor():
    debug_mode = request.args.get("debug", "").lower() == "true"
    try:
        body = request.get_json(silent=True) or {}
        debug_mode = debug_mode or bool(body.get("debug", False))
    except Exception:
        pass

    result = start_contracts_monitor_core(debug_mode=debug_mode)
    return jsonify(result)


@bp.route("/contracts/monitor/stop", methods=["POST"])
def stop_contracts_monitor():
    global OPTIONS_MONITOR_SERVICE
    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and OPTIONS_MONITOR_SERVICE.is_running:
            asyncio.run(OPTIONS_MONITOR_SERVICE.stop())
            reset_options_contract_monitor()
            OPTIONS_MONITOR_SERVICE = None
            _mark_stopped("contracts")
            return jsonify({"success": True, "message": "Options contract monitor stopped"})
    return jsonify({"message": "Options contract monitor not running"})


@bp.route("/contracts/monitor/status", methods=["GET"])
def get_contracts_monitor_status():
    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and hasattr(OPTIONS_MONITOR_SERVICE, "is_running") and OPTIONS_MONITOR_SERVICE.is_running:
            return jsonify({
                "running": True,
                "poll_interval_seconds": 300,
                "market_hours_only": True,
                "live_since": SERVICE_LIVE_SINCE.get("contracts"),
            })
    return jsonify({"running": False, "live_since": None})


# ── Unified service management ─────────────────────────────────────────────────

def _svc_start_orb(debug: bool = False, provider: str = "alpaca", **_) -> dict:
    global ORB_SERVICE, ORB_TASK
    with orb_lock:
        if ORB_SERVICE and ORB_SERVICE.is_running:
            return {"success": True, "message": "ORB already running", "was_running": True}
    svc = get_orb_service(provider=provider)
    ORB_SERVICE = svc

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(svc.start(debug_mode=debug))

    ORB_TASK = threading.Thread(target=_run, daemon=True)
    ORB_TASK.start()
    _mark_live("orb")

    try:
        from services.strategy.scheduler import init_scheduler as _init_sched
        from services.strategy.notifier import StrategyNotifier
        from routes.strategy_routes import _engines
        for _eng in _engines.values():
            _init_sched(_eng)
        # Same fix as start_orb_service() above: StrategyNotifier only needs
        # a Supabase client, not an existing engine, so it's constructed
        # directly rather than borrowed from next(iter(_engines.values())) —
        # that used to mean this never notified at all when _engines was
        # empty (no saved strategies configured).
        StrategyNotifier(get_supabase_service().client).notify_start(provider)
    except Exception as _e:
        logger.warning("[ORB Start] Engine check failed: %s", _e)

    msg = "ORB Service + Engine started"
    if debug:
        msg += " [debug]"
    return {"success": True, "message": msg, "was_running": False}


def _svc_stop_orb(**_) -> dict:
    global ORB_SERVICE
    with orb_lock:
        if ORB_SERVICE and ORB_SERVICE.is_running:
            asyncio.run(ORB_SERVICE.stop())
            ORB_SERVICE = None
            _mark_stopped("orb")
            return {"success": True, "message": "ORB monitoring stopped"}
    return {"success": True, "message": "ORB not running"}


def _svc_status_orb() -> dict:
    with orb_lock:
        if ORB_SERVICE and getattr(ORB_SERVICE, "is_running", False):
            return {
                "running": True,
                "calculation_phase": getattr(ORB_SERVICE, "calculation_phase", False),
                "active_tickers": list(getattr(ORB_SERVICE, "active_tickers", set())),
                "orb_ranges_count": len(getattr(ORB_SERVICE, "orb_ranges", {})),
                "live_since": SERVICE_LIVE_SINCE.get("orb"),
                "toggle": True,
            }
    return {"running": False, "live_since": None, "toggle": True}


def _svc_start_contracts(debug: bool = False, **_) -> dict:
    global OPTIONS_MONITOR_SERVICE, OPTIONS_MONITOR_TASK
    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and OPTIONS_MONITOR_SERVICE.is_running:
            return {"success": True, "message": "Contracts monitor already running", "was_running": True}
    svc = get_options_contract_monitor()
    OPTIONS_MONITOR_SERVICE = svc
    if debug:
        svc._is_market_hours = lambda: True

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(svc.start())

    OPTIONS_MONITOR_TASK = threading.Thread(target=_run, daemon=True)
    OPTIONS_MONITOR_TASK.start()
    _mark_live("contracts")
    msg = "Contracts monitor started"
    if debug:
        msg += " [debug]"
    return {"success": True, "message": msg, "was_running": False}


def _svc_stop_contracts(**_) -> dict:
    global OPTIONS_MONITOR_SERVICE
    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and OPTIONS_MONITOR_SERVICE.is_running:
            asyncio.run(OPTIONS_MONITOR_SERVICE.stop())
            reset_options_contract_monitor()
            OPTIONS_MONITOR_SERVICE = None
            _mark_stopped("contracts")
            return {"success": True, "message": "Contracts monitor stopped"}
    return {"success": True, "message": "Contracts monitor not running"}


def _svc_status_contracts() -> dict:
    with options_monitor_lock:
        if OPTIONS_MONITOR_SERVICE and getattr(OPTIONS_MONITOR_SERVICE, "is_running", False):
            return {
                "running": True,
                "poll_interval_seconds": 300,
                "market_hours_only": True,
                "live_since": SERVICE_LIVE_SINCE.get("contracts"),
                "toggle": True,
            }
    return {"running": False, "live_since": None, "toggle": True}


# ── Always-on infra streams ──────────────────────────────────────────────────
# No start/stop toggle by design: open positions' stop-loss/TP monitoring
# (option_quote_stream) and every live-price UI (price_stream, social_signals_
# stream) depend on these running continuously. A toggle here would be an
# easy way to accidentally blind a live trade — status-only, on purpose.

# Option quotes are subscribe-on-demand (a symbol only streams while a
# position is open or a verify_stream probe is in flight) — unlike the ORB
# bar feed, which flows continuously for every actively-monitored ticker
# regardless of position state. So "stale" only means anything when there's
# actually something subscribed; zero subscriptions with no recent quote is
# the normal idle state, not an outage. 60s (vs. the bar feed's 180s) — an
# open position's stop-loss/TP monitoring wants a much tighter bound than a
# once-a-minute bar cadence.
OPTION_STREAM_STALE_THRESHOLD_SEC = 60


def _in_use_option_symbols() -> set:
    """
    Contract symbols currently backing an OPEN position across every live
    engine (saved strategies + ad-hoc immediate-trade engines). Anything
    subscribed on the option stream that ISN'T in this set has no position
    depending on it — safe to unsubscribe (see clear_unused_option_subscriptions
    below). A verify_stream probe or a pending-order wait can also hold a
    subscription momentarily, but those self-unsubscribe on their own
    (see option_stream.py), so they're not a factor here.
    """
    try:
        from routes.strategy_routes import _all_engines
    except Exception:
        return set()
    return {
        eng.contract_symbol
        for _, eng in _all_engines()
        if getattr(eng, "trade_taken", False) and getattr(eng, "contract_symbol", None)
    }


def _get_option_stream_status() -> dict:
    try:
        from routes.strategy_routes import _stream_manager
        if _stream_manager is None:
            return {"running": False, "toggle": False}
        health = _stream_manager.get_health()
        age = health["last_quote_age_seconds"]
        stale = (
            health["running"] and health["subscribed_count"] > 0
            and (age is None or age > OPTION_STREAM_STALE_THRESHOLD_SEC)
        )
        in_use = _in_use_option_symbols()
        expired_set = set(health["expired_symbols"])
        per_symbol = health["symbols"]
        subscriptions = [
            {
                "symbol":                 sym,
                "in_use":                 sym in in_use,
                "expired":                sym in expired_set,
                "last_quote_age_seconds": per_symbol.get(sym, {}).get("last_quote_age_seconds"),
                "quote_count":            per_symbol.get(sym, {}).get("quote_count", 0),
            }
            for sym in health["subscribed_symbols"]
        ]
        return {
            "running":            health["running"],
            "toggle":             False,
            "subscribed_count":   health["subscribed_count"],
            "subscribed_symbols": health["subscribed_symbols"],
            "expired_count":      health["expired_count"],
            "expired_symbols":    health["expired_symbols"],
            "unused_count":       sum(1 for s in subscriptions if not s["in_use"]),
            "subscriptions":      subscriptions,
            "last_quote_age_seconds": age,
            "stale":              stale,
            # How close to a forced reconnect (see OptionStreamManager.
            # _force_reconnect) — resets to 0 the moment either a real
            # quote arrives or the reconnect itself fires.
            "consecutive_verify_failures": health["consecutive_verify_failures"],
            "last_reconnect_at":  health["last_reconnect_at"],
            "reconnect_count":    health["reconnect_count"],
        }
    except Exception as exc:
        return {"running": False, "toggle": False, "error": str(exc)}


@bp.route("/option-stream/status", methods=["GET"])
def get_option_stream_status():
    """
    Lightweight, focused option-stream health check — same role as
    /tindex/orb/status for the ORB hub, and deliberately separate from the
    big combined /services/status payload so the mobile app doesn't have
    to pull orb/contracts/price_stream/social state just to poll this.
    `last_reconnect_at`/`reconnect_count` are what let the ticker tape
    actually NOTICE a reconnect as a one-time event rather than only ever
    seeing a point-in-time snapshot of `consecutive_verify_failures` that
    may have already reset by the time a poll catches it.
    """
    return jsonify(_get_option_stream_status())


@bp.route("/services/option-stream/unsubscribe", methods=["POST"])
def unsubscribe_option_stream_symbol():
    """
    Force-unsubscribe one symbol from the option stream — the Service Status
    screen's per-row action. Removes ALL callbacks for the symbol (not just
    one), so if it's currently backing an open position's TP/SL monitoring
    this will blind that monitoring until something re-subscribes it (nothing
    does automatically). The frontend confirms before calling this for any
    symbol flagged in_use; this endpoint itself doesn't block it, since an
    admin may legitimately need to force-clear a wedged subscription even
    for an open position (e.g. about to manually flatten it anyway).
    """
    from routes.strategy_routes import _stream_manager
    if _stream_manager is None:
        return jsonify({"success": False, "message": "Option stream not running"}), 409
    data = request.get_json(silent=True) or {}
    symbol = (data.get("symbol") or "").strip()
    if not symbol:
        return jsonify({"success": False, "message": "symbol is required"}), 400
    was_in_use = symbol in _in_use_option_symbols()
    _stream_manager.unsubscribe(symbol)
    logger.info("[services/option-stream] admin unsubscribe symbol=%s was_in_use=%s", symbol, was_in_use)
    return jsonify({"success": True, "symbol": symbol, "was_in_use": was_in_use})


@bp.route("/services/option-stream/clear-unused", methods=["POST"])
def clear_unused_option_subscriptions():
    """
    Bulk-unsubscribe every symbol on the option stream that isn't backing an
    open position right now — the Service Status screen's "Clear Unused"
    button. Subscriptions are additive on Alpaca's side with no automatic
    expiry (see option_stream.py's HEALTH_LOG_INTERVAL_SEC comment), so this
    is the manual remediation for a connection that's slowly accumulated
    dead symbols (expired 0DTE contracts, closed swing positions) across
    weeks of uptime without a restart.
    """
    from routes.strategy_routes import _stream_manager
    if _stream_manager is None:
        return jsonify({"success": False, "message": "Option stream not running"}), 409
    health = _stream_manager.get_health()
    in_use = _in_use_option_symbols()
    unused = [sym for sym in health["subscribed_symbols"] if sym not in in_use]
    for sym in unused:
        _stream_manager.unsubscribe(sym)
    logger.info("[services/option-stream] admin clear-unused cleared=%d symbols=%s", len(unused), unused)
    return jsonify({"success": True, "cleared_count": len(unused), "cleared_symbols": unused})


def _get_price_stream_status() -> dict:
    try:
        from services.websocket.price_stream_service import price_stream
        return {
            "running": bool(getattr(price_stream, "_running", False)),
            "clients": len(getattr(price_stream, "_queues", [])),
            "toggle": False,
        }
    except Exception as exc:
        return {"running": False, "toggle": False, "error": str(exc)}


SERVICE_REGISTRY: dict = {
    "orb": (_svc_start_orb, _svc_stop_orb, _svc_status_orb),
    "contracts": (_svc_start_contracts, _svc_stop_contracts, _svc_status_contracts),
}


@bp.route("/services/start", methods=["POST"])
def start_services():
    body = request.get_json(silent=True) or {}
    debug = bool(body.get("debug", False)) or (request.args.get("debug", "").lower() == "true")
    provider = body.get("provider", body.get("orb_provider", "alpaca")).lower()
    requested = body.get("services", list(SERVICE_REGISTRY.keys()))

    logger.info("[services/start] triggered_by=%s services=%s debug=%s", body.get("triggered_by", "api"), requested, debug)

    results: dict = {}
    errors: list = []
    for name in requested:
        if name not in SERVICE_REGISTRY:
            results[name] = {"success": False, "message": f"Unknown service '{name}'"}
            errors.append(name)
            continue
        start_fn, _, _ = SERVICE_REGISTRY[name]
        try:
            results[name] = start_fn(debug=debug, provider=provider)
        except Exception as exc:
            logger.error("[services/start] %s failed: %s", name, exc, exc_info=True)
            results[name] = {"success": False, "message": str(exc)}
            errors.append(name)

    return jsonify({"success": not errors, "results": results, "errors": errors}), (207 if errors else 200)


@bp.route("/services/stop", methods=["POST"])
def stop_services():
    body = request.get_json(silent=True) or {}
    requested = body.get("services", list(SERVICE_REGISTRY.keys()))

    logger.info("[services/stop] triggered_by=%s services=%s", body.get("triggered_by", "api"), requested)

    results: dict = {}
    errors: list = []
    for name in requested:
        if name not in SERVICE_REGISTRY:
            results[name] = {"success": False, "message": f"Unknown service '{name}'"}
            errors.append(name)
            continue
        _, stop_fn, _ = SERVICE_REGISTRY[name]
        try:
            results[name] = stop_fn()
        except Exception as exc:
            logger.error("[services/stop] %s failed: %s", name, exc, exc_info=True)
            results[name] = {"success": False, "message": str(exc)}
            errors.append(name)

    return jsonify({"success": not errors, "results": results, "errors": errors}), (207 if errors else 200)


@bp.route("/services/status", methods=["GET"])
def get_services_status():
    """
    Backing data for the Profile → Admin → Service Status screen. Combines
    the toggle-able services (SERVICE_REGISTRY) with the always-on infra
    streams that active positions depend on (status-only, no toggle — see
    the comment above _get_option_stream_status). (Social signal ingest was
    removed 2026-10-12.)
    """
    status: dict = {}
    for name, (_, _, status_fn) in SERVICE_REGISTRY.items():
        try:
            status[name] = status_fn()
        except Exception as exc:
            logger.error("[services/status] %s error: %s", name, exc)
            status[name] = {"running": False, "error": str(exc)}

    status["option_quote_stream"] = _get_option_stream_status()
    status["price_stream"] = _get_price_stream_status()

    return jsonify(status)


# ── Railway deployment restart ───────────────────────────────────────────────
# Restarts the Railway deployment this backend runs on, without rebuilding.
# The Railway API token and deployment ID live in env vars (set in Railway);
# the app never sees the token. If either is unset the endpoint reports
# "not configured" instead of failing — the app shows that as an error and
# the server keeps running normally.

RAILWAY_GRAPHQL_URL = "https://backboard.railway.com/graphql/v2"


@bp.route("/admin/restart-server", methods=["POST"])
def restart_server():
    token = os.environ.get("RAILWAY_API_TOKEN")
    deployment_id = os.environ.get("RAILWAY_DEPLOYMENT_ID")
    if not token or not deployment_id:
        return jsonify({"success": False, "error": "server restart not configured"}), 503

    query = "mutation { deploymentRestart(id: %s) }" % json.dumps(deployment_id)
    try:
        resp = requests.post(
            RAILWAY_GRAPHQL_URL,
            headers={"Authorization": "Bearer %s" % token, "Content-Type": "application/json"},
            json={"query": query},
            timeout=15,
        )
    except requests.RequestException as exc:
        logger.error("[admin/restart-server] Railway request failed: %s", exc)
        return jsonify({"success": False, "error": "could not reach Railway: %s" % exc}), 502
    if resp.status_code != 200:
        logger.error("[admin/restart-server] Railway HTTP %s", resp.status_code)
        return jsonify({"success": False, "error": "Railway returned HTTP %s" % resp.status_code}), 502
    payload = resp.json()
    if payload.get("errors"):
        logger.error("[admin/restart-server] Railway errors: %s", payload["errors"])
        return jsonify({"success": False, "error": "Railway rejected the restart request"}), 502
    logger.info("[admin/restart-server] deployment restart requested")
    return jsonify({"success": True, "message": "Server restart requested — the backend will be back in about a minute."})
