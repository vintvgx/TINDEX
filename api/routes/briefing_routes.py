"""
Briefing v2 routes ("Your Book", 0.8.16) — holdings Daily + scored news.

  GET    /briefing/settings          threshold / quiet hours / daily time
  PUT    /briefing/settings          partial update (app Settings view)
  GET    /briefing/tracked-names     holdings + Swap Watch candidates
  POST   /briefing/tracked-names     add/update one {ticker, kind, ...}
  DELETE /briefing/tracked-names     {ticker, kind} (or /<ticker>?kind=)
  POST   /briefing/news              ingest one scored item (Muse key) —
                                     >= threshold pushes (9-10 CRITICAL,
                                     7-8 GENERAL, quiet-hours hold for
                                     7-8), < threshold becomes a Daily
                                     note. Deduped on dedupe_key.
  GET    /briefing/news              feed, newest first
  POST   /briefing/daily             publish a Daily (Muse key)
  GET    /briefing/daily             latest Daily (null until first one)
  GET    /briefing/goal-balances     Road to $100K allocation slices
  PUT    /briefing/goal-balances     in-app manual balance edit
  GET    /muse/briefing/goal-balances   same read (Muse key)
  PATCH  /muse/briefing/goal-balances   screenshot update (Muse key;
                                     Kareem's standing instruction
                                     Dec 23, 2026: "anytime I send a
                                     screenshot, make the change")

Publish/ingest also answer under /muse (POST /muse/briefing/daily,
POST /muse/briefing/news — same handlers, same auth). Bandit's stored
credential only forwards /muse/* paths (authd surrogate), so without
the aliases the Daily generator cannot reach the publish route at all.
The app-facing /briefing/* routes stay as they are.

Ingest/publish auth mirrors POST /muse/market-digest/publish: shared
secret in MUSE_API_KEY via X-Muse-Key / Bearer. The app-facing reads
and settings writes follow the other app routes (no per-request auth).
v1 brief/digest endpoints are untouched; cutover is a later PR.
"""

import hashlib
import hmac
import math
import os
import re
from datetime import date, datetime, timezone

import pytz
from flask import Blueprint, jsonify, request

from log.logging_config import get_logger
from services.briefing.routing import (
    DEFAULT_DAILY_TIME, DEFAULT_QUIET_END, DEFAULT_QUIET_START,
    DEFAULT_THRESHOLD, parse_time, route_news,
)
from services.supabase.supabase_service import get_supabase_service

logger = get_logger(__name__)
bp = Blueprint("briefing", __name__, url_prefix="/briefing")
# Alias blueprint for the two Muse-key writes (see module docstring).
# Routes are defined at the bottom of this module, delegating to the
# same publish_daily / ingest_news handlers — identical auth,
# validation, dedupe, and push routing by construction.
muse_bp = Blueprint("briefing_muse", __name__, url_prefix="/muse/briefing")

ET = pytz.timezone("America/New_York")
_TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
_KINDS = ("holding", "swap_candidate")
_NEWS_KINDS = ("news", "price_move")

_DEFAULT_SETTINGS = {
    "pertinence_threshold": DEFAULT_THRESHOLD,
    "quiet_hours_start": DEFAULT_QUIET_START.strftime("%H:%M"),
    "quiet_hours_end": DEFAULT_QUIET_END.strftime("%H:%M"),
    "daily_time": DEFAULT_DAILY_TIME.strftime("%H:%M"),
}

# Read fallback before the 20261214 migration is applied, so the Brief
# tab shows the seeded book instead of an error. Writes still fail
# loudly until the tables exist. Mirrors the migration seed.
# Swap scoreboard baselines, Dec 14, 2026 (ALETHIA ~15:34 ET).
_START_PRICES = {
    "OCGN": 0.8088, "SLS": 14.105, "NVDA": 125.19, "AAPL": 331.47,
    "ONDS": 3.7345, "AVAV": 132.31, "IREN": 11.62, "VST": 129.09,
    "DRAM": 40.215, "MU": 769.00,
}
_START_DATE = "2026-12-14"

_SEED_TRACKED = [
    {"ticker": t, "kind": "holding", "replaces_ticker": None,
     "reasoning": None, "active": True,
     "start_price": _START_PRICES.get(t),
     "start_date": _START_DATE if t in _START_PRICES else None}
    for t in ("IREN", "NBIS", "ONDS", "OCGN", "DRAM", "NCLD", "JEPQ",
              "VOO", "NVDA", "SPCX", "JNJ")
] + [
    {"ticker": "SLS", "kind": "swap_candidate", "replaces_ticker": "OCGN",
     "reasoning": "SLS already won its binary (REGAL Phase 3); OCGN still fights the Nasdaq cure clock. Caveat: +770% in 12 months — not cheap.",
     "active": True,
     "start_price": _START_PRICES["SLS"], "start_date": _START_DATE},
    {"ticker": "AAPL", "kind": "swap_candidate", "replaces_ticker": "NVDA",
     "reasoning": "Conviction was Jensen; Jensen became the risk. AAPL is the boring house (Services, FCF, buybacks). Caveat: ~38x earnings.",
     "active": True,
     "start_price": _START_PRICES["AAPL"], "start_date": _START_DATE},
    {"ticker": "AVAV", "kind": "swap_candidate", "replaces_ticker": "ONDS",
     "reasoning": "Record quarter, $2.0B funded backlog, profitable vs ONDS' unproven margins. Caveat: +34% in a week, FCF negative.",
     "active": True,
     "start_price": _START_PRICES["AVAV"], "start_date": _START_DATE},
    {"ticker": "VST", "kind": "swap_candidate", "replaces_ticker": "IREN",
     "reasoning": "Own the power, not the promise: operating generation into AI demand, ~15x earnings. Caveat: −20% YTD, cyclical.",
     "active": True,
     "start_price": _START_PRICES["VST"], "start_date": _START_DATE},
    {"ticker": "MU", "kind": "swap_candidate", "replaces_ticker": "DRAM",
     "reasoning": "DRAM is a 0.65%/yr wrapper ~74% three stocks; MU direct at ~11x, HBM leader. Caveat: +170% YTD, memory cycle.",
     "active": True,
     "start_price": _START_PRICES["MU"], "start_date": _START_DATE},
]


def _sb():
    return get_supabase_service().client


def _ok(data, status=200):
    return jsonify({"success": True, "data": data}), status


def _err(message, status=400):
    return jsonify({"success": False, "error": message}), status


def _require_muse_key():
    """Same contract as routes/muse.py. Returns an error response or None."""
    expected = os.getenv("MUSE_API_KEY", "")
    if not expected:
        return _err("Muse API is disabled — MUSE_API_KEY is not set on the server", 503)
    provided = request.headers.get("X-Muse-Key", "").strip()
    if not provided:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = auth.removeprefix("Bearer ").strip()
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        logger.warning("[briefing] rejected %s — bad or missing key", request.path)
        return _err("Invalid or missing Muse API key", 401)
    return None


def _settings_row() -> dict:
    """Current settings, normalized to HH:MM strings. Falls back to
    defaults when the table is missing/unseeded (pre-migration)."""
    try:
        rows = (_sb().table("briefing_settings").select("*")
                .eq("id", 1).limit(1).execute().data or [])
    except Exception as e:
        logger.warning("[briefing] settings read failed, using defaults: %s", e)
        rows = []
    if not rows:
        return dict(_DEFAULT_SETTINGS)
    row = rows[0]
    return {
        "pertinence_threshold": int(row.get("pertinence_threshold") or DEFAULT_THRESHOLD),
        "quiet_hours_start": parse_time(row.get("quiet_hours_start"), DEFAULT_QUIET_START).strftime("%H:%M"),
        "quiet_hours_end": parse_time(row.get("quiet_hours_end"), DEFAULT_QUIET_END).strftime("%H:%M"),
        "daily_time": parse_time(row.get("daily_time"), DEFAULT_DAILY_TIME).strftime("%H:%M"),
    }


# ── Settings ────────────────────────────────────────────────────────────────

@bp.route("/settings", methods=["GET"])
def get_settings():
    return _ok(_settings_row())


@bp.route("/settings", methods=["PUT"])
def put_settings():
    body = request.get_json(silent=True) or {}
    update = {}
    if "pertinence_threshold" in body:
        v = body["pertinence_threshold"]
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 10:
            return _err("pertinence_threshold must be an integer 1-10")
        update["pertinence_threshold"] = v
    for key in ("quiet_hours_start", "quiet_hours_end", "daily_time"):
        if key in body:
            raw = str(body[key]).strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw):
                return _err(f"{key} must be HH:MM (24h)")
            update[key] = raw
    if not update:
        return _err("no settings fields to update")
    update["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        _sb().table("briefing_settings").upsert(
            {"id": 1, **update}, on_conflict="id").execute()
    except Exception as e:
        logger.error("[briefing] settings update failed: %s", e, exc_info=True)
        return _err(f"failed to save settings: {e}", 500)
    return _ok(_settings_row())


# ── Tracked names ───────────────────────────────────────────────────────────

@bp.route("/tracked-names", methods=["GET"])
def list_tracked_names():
    try:
        rows = (_sb().table("briefing_tracked_names").select("*")
                .eq("active", True).order("kind").order("ticker")
                .execute().data or [])
    except Exception as e:
        logger.warning("[briefing] tracked-names read failed, using seed: %s", e)
        rows = [dict(r) for r in _SEED_TRACKED]
    return _ok(rows)


@bp.route("/tracked-names", methods=["POST"])
def upsert_tracked_name():
    body = request.get_json(silent=True) or {}
    ticker = (body.get("ticker") or "").strip().upper()
    kind = (body.get("kind") or "holding").strip().lower()
    if not _TICKER_RE.match(ticker):
        return _err("ticker is required (1-10 chars, A-Z 0-9 . -)")
    if kind not in _KINDS:
        return _err(f"kind must be one of {_KINDS}")
    replaces = (body.get("replaces_ticker") or "").strip().upper() or None
    if replaces and not _TICKER_RE.match(replaces):
        return _err("replaces_ticker is not a valid ticker")
    row = {
        "ticker": ticker,
        "kind": kind,
        "replaces_ticker": replaces,
        "reasoning": (body.get("reasoning") or "").strip() or None,
        "active": bool(body.get("active", True)),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if "start_price" in body:
        v = body["start_price"]
        if v is not None and (isinstance(v, bool)
                              or not isinstance(v, (int, float)) or v <= 0):
            return _err("start_price must be a positive number")
        row["start_price"] = v
    if "start_date" in body:
        v = body["start_date"]
        if v is not None:
            try:
                v = str(date.fromisoformat(str(v)))
            except ValueError:
                return _err("start_date must be YYYY-MM-DD")
        row["start_date"] = v
    try:
        saved = (_sb().table("briefing_tracked_names")
                 .upsert(row, on_conflict="ticker,kind").execute().data or [])
    except Exception as e:
        logger.error("[briefing] tracked-name upsert failed: %s", e, exc_info=True)
        return _err(f"failed to save tracked name: {e}", 500)
    return _ok(saved[0] if saved else row)


def _delete_tracked(ticker: str, kind: str):
    ticker = (ticker or "").strip().upper()
    kind = (kind or "holding").strip().lower()
    if not _TICKER_RE.match(ticker):
        return _err("ticker is required")
    if kind not in _KINDS:
        return _err(f"kind must be one of {_KINDS}")
    try:
        # Soft-delete: history (news items) keeps its ticker context and
        # re-adding is an upsert away.
        _sb().table("briefing_tracked_names").update(
            {"active": False,
             "updated_at": datetime.now(timezone.utc).isoformat()}
        ).eq("ticker", ticker).eq("kind", kind).execute()
    except Exception as e:
        logger.error("[briefing] tracked-name delete failed: %s", e, exc_info=True)
        return _err(f"failed to remove tracked name: {e}", 500)
    return _ok({"ticker": ticker, "kind": kind, "active": False})


@bp.route("/tracked-names", methods=["DELETE"])
def delete_tracked_name():
    body = request.get_json(silent=True) or {}
    return _delete_tracked(body.get("ticker") or request.args.get("ticker", ""),
                           body.get("kind") or request.args.get("kind", "holding"))


@bp.route("/tracked-names/<ticker>", methods=["DELETE"])
def delete_tracked_name_path(ticker):
    return _delete_tracked(ticker, request.args.get("kind", "holding"))


# ── News ────────────────────────────────────────────────────────────────────

def _dedupe_key(ticker: str, headline: str, provided) -> str:
    if provided and str(provided).strip():
        return str(provided).strip()[:200]
    normalized = re.sub(r"\W+", " ", headline.lower()).strip()
    return hashlib.sha256(f"{ticker}:{normalized}".encode()).hexdigest()


_notifier = None


def _dispatch_push(item: dict, tier: str):
    """Enqueue the push through StrategyNotifier's tier hierarchy
    (alert_router is zone-alert-specific; the hierarchy lives in the
    notifier). Raises on failure so the caller can hold the item."""
    global _notifier
    if _notifier is None:
        from services.strategy.notifier import StrategyNotifier
        _notifier = StrategyNotifier(_sb())
    _notifier.notify_briefing_news(
        ticker=item["ticker"], headline=item["headline"],
        score=item["score"], tier=tier,
        user_id=os.getenv("MUSE_USER_ID", "") or None,
        data={"news_item_id": item.get("id"), "url": item.get("url")},
    )


@bp.route("/news", methods=["POST"])
def ingest_news():
    denied = _require_muse_key()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    ticker = (body.get("ticker") or "").strip().upper()
    headline = (body.get("headline") or "").strip()
    score = body.get("score")
    if not _TICKER_RE.match(ticker):
        return _err("ticker is required (1-10 chars, A-Z 0-9 . -)")
    if not headline:
        return _err("headline is required")
    if isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 10:
        return _err("score must be an integer 1-10")
    kind = (body.get("kind") or "news")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    if kind not in _NEWS_KINDS:
        return _err(f"kind must be one of {_NEWS_KINDS}")

    settings = _settings_row()
    decision = route_news(
        score,
        threshold=settings["pertinence_threshold"],
        quiet_start=parse_time(settings["quiet_hours_start"], DEFAULT_QUIET_START),
        quiet_end=parse_time(settings["quiet_hours_end"], DEFAULT_QUIET_END),
        now=datetime.now(ET),
    )
    row = {
        "ticker": ticker,
        "headline": headline,
        "source": (body.get("source") or "").strip() or None,
        "url": (body.get("url") or "").strip() or None,
        "score": score,
        "kind": kind,
        "rationale": (body.get("rationale") or "").strip() or None,
        "notified": decision.notified,
        "held": decision.held,
        "in_daily": decision.in_daily,
        "dedupe_key": _dedupe_key(ticker, headline, body.get("dedupe_key")),
        "published_at": body.get("published_at") or None,
    }
    try:
        saved = _sb().table("briefing_news_items").insert(row).execute().data or []
    except Exception as e:
        # Unique dedupe_key → same story already ingested. Return the
        # existing row instead of erroring; the watcher may re-see a
        # story from another source on the next sweep.
        try:
            existing = (_sb().table("briefing_news_items").select("*")
                        .eq("dedupe_key", row["dedupe_key"]).limit(1)
                        .execute().data or [])
        except Exception:
            existing = []
        if existing:
            return _ok({"outcome": "duplicate", "item": existing[0]})
        logger.error("[briefing] news insert failed: %s", e, exc_info=True)
        return _err(f"failed to store news item: {e}", 500)

    item = saved[0] if saved else row
    outcome = decision.outcome
    if decision.notified:
        try:
            _dispatch_push(item, decision.tier)
        except Exception as e:
            # Push never enqueued — don't claim notified. Hold it for
            # the Daily's attention section instead of losing it.
            logger.error("[briefing] push dispatch failed for %s: %s",
                         ticker, e, exc_info=True)
            outcome = "held"
            item = {**item, "notified": False, "held": True, "in_daily": True}
            try:
                _sb().table("briefing_news_items").update(
                    {"notified": False, "held": True, "in_daily": True}
                ).eq("id", item["id"]).execute()
            except Exception:
                logger.warning("[briefing] held-state update failed", exc_info=True)
    return _ok({"outcome": outcome, "tier": decision.tier, "item": item},
               status=201)


@bp.route("/news", methods=["GET"])
def list_news():
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), 200))
    except ValueError:
        return _err("limit must be an integer")
    try:
        q = (_sb().table("briefing_news_items").select("*")
             .order("created_at", desc=True).limit(limit))
        ticker = (request.args.get("ticker") or "").strip().upper()
        if ticker:
            q = q.eq("ticker", ticker)
        rows = q.execute().data or []
    except Exception as e:
        logger.warning("[briefing] news read failed, returning empty: %s", e)
        rows = []
    return _ok(rows)


# ── Daily ───────────────────────────────────────────────────────────────────

_DAILY_LIST_KEYS = ("attention", "holdings", "swap_watch", "upcoming",
                    "notes", "checkpoints")
_VERDICTS = ("H", "B", "S")
_DIRECTIONS = ("rising", "falling", "flat")


def _validate_verdicts(payload):
    """H/B/S confluence contract: holdings[] and swap_watch[] items may
    carry verdict (H|B|S) + confluence (int 1-10, how imperative) + why.
    Optional as a set — old payloads without them publish fine — but a
    present verdict must be well-formed, and a present confluence must
    be in range even without a verdict. Returns an error string or None.
    """
    for key in ("holdings", "swap_watch"):
        for i, item in enumerate(payload.get(key) or []):
            if not isinstance(item, dict):
                return f"payload.{key}[{i}] must be an object"
            verdict = item.get("verdict")
            confluence = item.get("confluence")
            if verdict is not None and verdict not in _VERDICTS:
                return (f"payload.{key}[{i}].verdict must be one of "
                        f"H, B, S (got {verdict!r})")
            if verdict is not None and confluence is None:
                return (f"payload.{key}[{i}].confluence is required "
                        f"when verdict is present (int 1-10)")
            if confluence is not None and (
                    isinstance(confluence, bool)
                    or not isinstance(confluence, int)
                    or not 1 <= confluence <= 10):
                return (f"payload.{key}[{i}].confluence must be an "
                        f"int 1-10 (got {confluence!r})")
            direction = item.get("direction")
            if direction is not None and direction not in _DIRECTIONS:
                return (f"payload.{key}[{i}].direction must be one of "
                        f"rising, falling, flat (got {direction!r})")
    return None


@bp.route("/daily", methods=["POST"])
def publish_daily():
    denied = _require_muse_key()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    payload = body.get("payload")
    if not isinstance(payload, dict):
        return _err("payload must be a JSON object")
    if "portfolio" in payload and not isinstance(payload["portfolio"], dict):
        return _err("payload.portfolio must be an object")
    pacing = (payload.get("portfolio") or {}).get("pacing")
    if pacing is not None and not isinstance(pacing, dict):
        return _err("payload.portfolio.pacing must be an object")
    payday = payload.get("payday")
    if payday is not None:
        if not isinstance(payday, dict):
            return _err("payload.payday must be an object")
        if "buys" in payday and not isinstance(payday["buys"], list):
            return _err("payload.payday.buys must be an array")
    for key in _DAILY_LIST_KEYS:
        if key in payload and not isinstance(payload[key], list):
            return _err(f"payload.{key} must be an array")
    verdict_error = _validate_verdicts(payload)
    if verdict_error:
        return _err(verdict_error)
    payload = {
        "version": payload.get("version", "briefing-v2"),
        "portfolio": payload.get("portfolio") or {},
        **{key: payload.get(key) or [] for key in _DAILY_LIST_KEYS},
        **({"macro": payload["macro"]} if payload.get("macro") else {}),
        **({"payday": payday} if payday is not None else {}),
    }
    raw_date = body.get("date")
    try:
        daily_date = date.fromisoformat(raw_date) if raw_date else datetime.now(ET).date()
    except ValueError:
        return _err(f"Invalid date: {raw_date}")
    silent = bool(body.get("silent", False))
    try:
        saved = (_sb().table("briefing_dailies").upsert({
            "date": str(daily_date),
            "payload": payload,
            "published_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict="date").execute().data or [])
    except Exception as e:
        logger.error("[briefing] daily publish failed: %s", e, exc_info=True)
        return _err(f"failed to publish daily: {e}", 500)

    # The generator names the notes/held items this Daily consumed;
    # clear their queue flags so they don't repeat tomorrow.
    consumed = body.get("consumed_news_ids") or []
    if isinstance(consumed, list) and consumed:
        try:
            (_sb().table("briefing_news_items")
             .update({"in_daily": False, "held": False})
             .in_("id", [str(i) for i in consumed]).execute())
        except Exception as e:
            logger.warning("[briefing] consumed-notes clear failed: %s", e)

    if not silent:
        try:
            global _notifier
            if _notifier is None:
                from services.strategy.notifier import StrategyNotifier
                _notifier = StrategyNotifier(_sb())
            _notifier.notify_briefing_daily(
                str(daily_date),
                user_id=os.getenv("MUSE_USER_ID", "") or None)
        except Exception as e:
            logger.warning("[briefing] daily push failed (non-fatal): %s", e)
    return _ok({"date": str(daily_date), "silent": silent,
                "daily": saved[0] if saved else None})


@bp.route("/daily", methods=["GET"])
def latest_daily():
    try:
        rows = (_sb().table("briefing_dailies").select("*")
                .order("date", desc=True).limit(1).execute().data or [])
    except Exception as e:
        logger.warning("[briefing] daily read failed, returning null: %s", e)
        rows = []
    return _ok(rows[0] if rows else None)


# ── Road to $100K goal balances (0.8.19) ────────────────────────────────────
# Allocation slices for the $100K-by-Dec-2027 goal: liquid Robinhood
# distinct from locked retirement money, every slice dated (his Dec 17,
# 2026 requirement — a stale 401(k) must never masquerade as current).
# Robinhood liquid auto-snapshots once per business day after the close
# (services/briefing/goal_snapshot.py, source='robinhood_daily'). The
# Roth IRA is unreachable via robin_stocks and Voya/T. Rowe have no
# feed, so those slices are manual: edited in-app (PUT,
# source='manual') or by Bandit from a screenshot Kareem sends
# (PATCH /muse/..., source='screenshot').

GOAL_TARGET = 100000
GOAL_TARGET_DATE = date(2027, 12, 31)   # "$100K by Dec 2027"
GOAL_STALE_DAYS = 45

# Fixed account set, display order. Labels/liquidity are server-owned so
# a client can't relabel locked money as liquid.
_GOAL_ACCOUNTS = (
    ("robinhood_liquid", "Robinhood", "liquid"),
    ("robinhood_roth", "RH Roth IRA", "locked"),
    ("voya_401k", "COMPASS / Voya", "locked"),
    ("trowe_401k", "T. Rowe (DEKA)", "locked"),
)
_GOAL_KEYS = tuple(k for k, _, _ in _GOAL_ACCOUNTS)
_GOAL_SOURCES = ("screenshot", "manual", "seed", "robinhood_daily")

# Read fallback before the 20261223 migration is applied, mirroring its
# seed (RH Dec 17, 2026 Plaid; 401(k)s Oct 1, 2026 screenshots — stale,
# and the as_of_date says so). Writes fail loudly until the table exists.
_SEED_GOAL_BALANCES = [
    {"account_key": "robinhood_liquid", "label": "Robinhood",
     "liquidity": "liquid", "amount": 16458, "as_of_date": "2026-12-17",
     "source": "seed"},
    {"account_key": "robinhood_roth", "label": "RH Roth IRA",
     "liquidity": "locked", "amount": 545, "as_of_date": "2026-12-17",
     "source": "seed"},
    {"account_key": "voya_401k", "label": "COMPASS / Voya",
     "liquidity": "locked", "amount": 32530, "as_of_date": "2026-10-01",
     "source": "seed"},
    {"account_key": "trowe_401k", "label": "T. Rowe (DEKA)",
     "liquidity": "locked", "amount": 10181, "as_of_date": "2026-10-01",
     "source": "seed"},
]


def _goal_balances_payload(rows, seeded=False):
    """Normalize stored rows into the card payload: fixed order, computed
    total/liquid/locked/goal %, per-slice share + stale flag, and
    last_updated = freshest as_of_date (per-slice dates still ride along
    so the freshest can't hide a stale 401(k))."""
    by_key = {r.get("account_key"): r for r in rows or []}
    today = datetime.now(ET).date()
    accounts = []
    for key, label, liquidity in _GOAL_ACCOUNTS:
        row = by_key.get(key) or {}
        try:
            amount = float(row.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        as_of_raw = str(row.get("as_of_date") or "")[:10] or None
        try:
            as_of = date.fromisoformat(as_of_raw) if as_of_raw else None
        except ValueError:
            as_of, as_of_raw = None, None
        accounts.append({
            "account_key": key,
            "label": label,
            "liquidity": liquidity,
            "amount": round(amount, 2),
            "as_of_date": as_of_raw,
            "source": row.get("source") if row.get("source") in _GOAL_SOURCES else "manual",
            "stale": bool(as_of and (today - as_of).days > GOAL_STALE_DAYS),
            "updated_at": row.get("updated_at"),
        })
    total = round(sum(a["amount"] for a in accounts), 2)
    liquid = round(sum(a["amount"] for a in accounts
                       if a["liquidity"] == "liquid"), 2)
    for a in accounts:
        a["share_pct"] = round(a["amount"] / total * 100, 1) if total else 0.0
    dated = [a["as_of_date"] for a in accounts if a["as_of_date"]]
    to_go = round(max(0.0, GOAL_TARGET - total), 2)
    # Pace (0.8.20): the monthly contribution+growth needed to land on the
    # target by the goal date, from today's total. Whole months remaining
    # (min 1) — a straight-line figure, not a forecast.
    months_left = max(1, (GOAL_TARGET_DATE.year - today.year) * 12
                      + (GOAL_TARGET_DATE.month - today.month)
                      + (1 if GOAL_TARGET_DATE.day >= today.day else 0))
    pace = {
        "target_date": str(GOAL_TARGET_DATE),
        "months_left": months_left if today <= GOAL_TARGET_DATE else 0,
        "monthly_needed": (round(to_go / months_left, 2)
                           if today <= GOAL_TARGET_DATE else None),
    }
    from services.briefing.goal_snapshot import LAST_RUN
    return {
        "pace": pace,
        "snapshot": dict(LAST_RUN) or None,
        "goal_target": GOAL_TARGET,
        "goal_pct": round(total / GOAL_TARGET * 100, 1),
        "total": total,
        "liquid": liquid,
        "locked": round(total - liquid, 2),
        "to_go": to_go,
        "last_updated": max(dated) if dated else None,
        "seeded": seeded,
        "accounts": accounts,
    }


def _read_goal_balances():
    try:
        rows = (_sb().table("goal_balances").select("*").execute().data or [])
    except Exception as e:
        logger.warning("[briefing] goal-balances read failed, using seed: %s", e)
        return _goal_balances_payload(_SEED_GOAL_BALANCES, seeded=True)
    if not rows:
        return _goal_balances_payload(_SEED_GOAL_BALANCES, seeded=True)
    # A missing slice falls back to its dated seed, never a silent $0.
    merged = {r["account_key"]: dict(r) for r in _SEED_GOAL_BALANCES}
    merged.update({r.get("account_key"): r for r in rows})
    return _goal_balances_payload(list(merged.values()))


def _validate_goal_updates(body, default_source, allowed_sources):
    """Shared validation for in-app PUT and Muse PATCH. Accepts
    {accounts: [{account|account_key, amount, as_of_date, source?}, ...]}
    or a single such object. Returns (rows, error_response)."""
    if not isinstance(body, dict):
        return None, _err("body must be a JSON object")
    items = body.get("accounts")
    if items is None and (body.get("account") or body.get("account_key")):
        items = [body]
    if not isinstance(items, list) or not items:
        return None, _err("accounts must be a non-empty array")
    today = datetime.now(ET).date()
    rows, seen = [], set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return None, _err(f"accounts[{i}] must be an object")
        key = item.get("account_key") or item.get("account")
        if key not in _GOAL_KEYS:
            return None, _err(f"accounts[{i}].account must be one of {_GOAL_KEYS}")
        if key in seen:
            return None, _err(f"duplicate account {key}")
        seen.add(key)
        amount = item.get("amount")
        if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or amount < 0):
            return None, _err(f"accounts[{i}].amount must be a non-negative number")
        raw_date = item.get("as_of_date")
        try:
            as_of = date.fromisoformat(str(raw_date))
        except (TypeError, ValueError):
            return None, _err(f"accounts[{i}].as_of_date must be YYYY-MM-DD")
        if as_of > today:
            return None, _err(f"accounts[{i}].as_of_date cannot be in the future")
        source = item.get("source") or default_source
        if source not in allowed_sources:
            return None, _err(
                f"accounts[{i}].source must be one of {allowed_sources}")
        label, liquidity = next((l, q) for k, l, q in _GOAL_ACCOUNTS if k == key)
        rows.append({
            "account_key": key,
            "label": label,
            "liquidity": liquidity,
            "amount": round(float(amount), 2),
            "as_of_date": str(as_of),
            "source": source,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    return rows, None


def _write_goal_balances(rows):
    for row in rows:
        _sb().table("goal_balances").upsert(
            row, on_conflict="account_key").execute()
    return _read_goal_balances()


@bp.route("/goal-balances", methods=["GET"])
def get_goal_balances():
    return _ok(_read_goal_balances())


@bp.route("/goal-balances", methods=["PUT"])
def put_goal_balances():
    """In-app manual edit (same no-per-request-auth contract as the other
    app-facing briefing writes; the table itself is RLS-protected)."""
    rows, denied = _validate_goal_updates(
        request.get_json(silent=True) or {}, default_source="manual",
        allowed_sources=("manual",))
    if denied:
        return denied
    try:
        return _ok(_write_goal_balances(rows))
    except Exception as e:
        logger.error("[briefing] goal-balances update failed: %s", e, exc_info=True)
        return _err(f"failed to save goal balances: {e}", 500)


@muse_bp.route("/goal-balances", methods=["GET"])
def get_goal_balances_muse():
    denied = _require_muse_key()
    if denied:
        return denied
    return _ok(_read_goal_balances())


@muse_bp.route("/goal-balances", methods=["PATCH", "POST"])
def patch_goal_balances_muse():
    """Screenshot update path: Kareem sends Bandit a balance screenshot,
    Bandit writes it here with source='screenshot' (his explicit standing
    approval, Dec 23, 2026 — these balances only, no other Muse writes).
    Owner-scoped by the Muse key, same as daily publish / news ingest."""
    denied = _require_muse_key()
    if denied:
        return denied
    rows, invalid = _validate_goal_updates(
        request.get_json(silent=True) or {}, default_source="screenshot",
        allowed_sources=("screenshot", "seed"))
    if invalid:
        return invalid
    try:
        return _ok(_write_goal_balances(rows))
    except Exception as e:
        logger.error("[briefing] goal-balances screenshot update failed: %s",
                     e, exc_info=True)
        return _err(f"failed to save goal balances: {e}", 500)


# ── /muse aliases (publish/ingest only) ─────────────────────────────────────
# Bandit's credential forwards /muse/* only; these delegate to the exact
# handlers above so behavior cannot drift between the two paths.

@muse_bp.route("/daily", methods=["POST"])
def publish_daily_alias():
    return publish_daily()


@muse_bp.route("/news", methods=["POST"])
def ingest_news_alias():
    return ingest_news()
