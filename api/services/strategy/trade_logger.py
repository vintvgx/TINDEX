"""
Logs trades, sessions, and skips to Supabase.
Reads config back from strategy_config table.
"""

import os
import threading
import uuid
import asyncio
import hashlib
import json
import logging
import pytz
from datetime import datetime, date, timezone
from typing import Optional

from supabase import create_client, Client

logger = logging.getLogger(__name__)
ET_TZ = pytz.timezone("America/New_York")


def merge_rung_state(stored: Optional[dict], new: Optional[dict]) -> Optional[dict]:
    """Merge a TP-ladder state patch over the stored one without ever
    un-firing a line (PR #121 thread 1): a write built from an older
    snapshot can't overwrite a hit the tick path already persisted — a
    restart would re-arm that line and sell its contracts again."""
    if not isinstance(new, dict):
        return new
    if not isinstance(stored, dict):
        return new
    fired = {r.get("id"): r for r in (stored.get("tp_rungs") or [])
             if isinstance(r, dict) and r.get("hit")}
    if not fired:
        return new
    out = dict(new)
    rungs = []
    seen = set()
    for r in new.get("tp_rungs") or []:
        if not isinstance(r, dict):
            continue
        rid = r.get("id")
        seen.add(rid)
        if rid in fired and not r.get("hit"):
            r = {**r, **{k: fired[rid].get(k) for k in ("hit", "hit_premium", "hit_at")}}
        rungs.append(r)
    rungs.extend(r for rid, r in fired.items() if rid not in seen)
    out["tp_rungs"] = rungs
    return out


def utcnow_iso() -> str:
    """Offset-aware UTC timestamp for every new record.

    Previously this module wrote ``datetime.utcnow().isoformat()`` — a naive
    string that *happened* to be UTC. Timestamptz columns (entry_time,
    exit_time) round-tripped it back with a +00:00 offset, so the app
    converted them to ET correctly — but the same naive string stored
    inside the ``exit_stages`` JSONB blob came back verbatim, and the
    frontend parsed it as phone-local time, displaying the UTC clock
    labelled ET (exactly +5h late in Boston). Writing +00:00 explicitly
    makes the stored value self-describing; the frontend additionally
    treats any surviving naive string as UTC (see tradeLogV2.ts).
    """
    return datetime.now(timezone.utc).isoformat()


# ── Trade Logging v2 (log_v2 record) ─────────────────────────────────────────
# Pure builders: they take decision-time data and return the JSON the
# frontend's TradeLogV2 type renders. They never guess — a value the engine
# does not actually have at the call site is omitted, and the frontend
# renders the omission as MISSING. Provenance: broker/API fills and
# engine logs written at decision time are VERIFIED; system-computed
# levels/scores are ENGINE. Nothing here is ever INFERRED.

# Frontend COMPOSITE_FACTORS order (mobile/lib/tradeLogV2.ts).
COMPOSITE_FACTOR_LABELS = {
    "rsi_intraday": "Intraday RSI (5m)",
    "rsi_daily": "Daily RSI",
    "macd": "MACD (5m)",
    "trend_intraday": "Intraday trend (5m EMA)",
    "trend_daily": "Daily trend",
    "vwap": "VWAP",
    "orb": "ORB",
}


def pf(value, provenance: str, basis: Optional[str] = None) -> Optional[dict]:
    """One PField, or None (→ renders MISSING) when the value is absent."""
    if value is None:
        return None
    field = {"v": value, "p": provenance}
    if basis:
        field["basis"] = basis
    return field


def _num(value) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def composite_rows(comp: Optional[dict]) -> Optional[list]:
    """Map a compute_composite()/gate composite dict to v2 rows, or None.

    ``comp`` is the ``gate["composite"]`` dict (indicators in ORDER) or a
    compute_composite() result. Unavailable indicators keep score None so
    the frontend renders their row as '—' rather than a guessed score.
    """
    if not comp or not isinstance(comp, dict):
        return None
    indicators = comp.get("indicators") or []
    by_key = {r.get("key"): r for r in indicators if isinstance(r, dict)}
    if not by_key:
        return None
    rows = []
    for key, label in COMPOSITE_FACTOR_LABELS.items():
        r = by_key.get(key)
        if r is None:
            rows.append({"factor": label, "value": None, "score": None})
        else:
            score = r.get("score")
            rows.append({
                "factor": label,
                "value": r.get("value"),
                "score": int(score) if isinstance(score, (int, float)) and score is not None else None,
            })
    return rows


def config_hash(effective_profile: Optional[dict]) -> Optional[str]:
    """Short stable hash of the frozen profile dict — a config version id."""
    if not effective_profile:
        return None
    try:
        blob = json.dumps(effective_profile, sort_keys=True, default=str)
    except Exception:
        return None
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def build_log_v2_entry(strategy_name: Optional[str],
                        profile_key: str,
                        effective_profile: Optional[dict],
                        direction: str,
                        trigger_price: Optional[float],
                        breakout_level: Optional[float],
                        vwap: Optional[float],
                        gate: Optional[dict],
                        contract: Optional[dict],
                        buying_power: Optional[float],
                        hard_stop: Optional[float],
                        tp1: Optional[float],
                        tp2: Optional[float],
                        entry_premium: float,
                        qty: int,
                        entry_time_iso: str) -> dict:
    """Build the v2 record written (atomically, with log_entry) at entry.

    ``gate`` is the evaluate_gate() dict when the technicals gate ran, or a
    ``{"mode": "muse_internal", "summary": ...}`` dict for MUSE_REVERSAL,
    whose internal gate (scorer + VWAP hold + intraday technicals) is not
    a composite gate. When neither ran (manual / gate-disabled entries),
    gate and composite are omitted — MISSING, not guessed.
    """
    prof = effective_profile or {}
    comp = (gate or {}).get("composite") if isinstance(gate, dict) else None
    rows = composite_rows(comp)

    entry: dict = {}
    if direction and breakout_level is not None:
        level_word = "above ORH" if direction == "CALL" else "below ORL"
        entry["signal"] = pf(
            f"{direction} breakout · closed {level_word} ${float(breakout_level):.2f}",
            "ENGINE")
    if trigger_price is not None and breakout_level is not None:
        side = "above" if direction == "CALL" else "below"
        entry["trigger"] = pf(
            f"close ${float(trigger_price):.2f} {side} ${float(breakout_level):.2f}",
            "ENGINE")
    if vwap is not None and trigger_price is not None:
        pos = "above" if trigger_price > vwap else "below" if trigger_price < vwap else "at"
        entry["vwap"] = pf(f"VWAP ${float(vwap):.2f} · price {pos}", "ENGINE")
    elif vwap is not None:
        entry["vwap"] = pf(f"VWAP ${float(vwap):.2f}", "ENGINE")
    if isinstance(gate, dict) and gate.get("summary"):
        entry["gate"] = pf(str(gate["summary"]), "ENGINE",
                           basis=f"gate mode: {gate.get('mode', 'unknown')}")
    # Flow: the engine stores only a yes/no (flow_confirmed) — no print
    # details exist to write, so flow is deliberately omitted here; the
    # frontend falls back to the legacy bool, tagged UNVERIFIED.
    # Market context (SPY/QQQ direction, sector, news) is not computed at
    # entry by the engine, so market is omitted — MISSING by design.

    contract_v2: dict = {}
    if contract:
        bid, ask = _num(contract.get("bid")), _num(contract.get("ask"))
        if bid is not None or ask is not None:
            spread = contract.get("spread_pct")
            spread_txt = f" · spread {float(spread) * 100:.1f}%" if _num(spread) is not None else ""
            contract_v2["quote"] = pf(
                f"bid ${bid:.2f} · ask ${ask:.2f}{spread_txt}" if bid is not None and ask is not None
                else f"ask ${ask:.2f}" if ask is not None else f"bid ${bid:.2f}",
                "VERIFIED", basis="chain snapshot at entry")
        delta = _num(contract.get("delta"))
        if delta is not None and delta > 0:
            # contract_selector stores |delta|; IV is not on the snapshot.
            contract_v2["greeks"] = pf(f"delta {delta:.2f} (abs)", "VERIFIED",
                                       basis="chain snapshot at entry; IV not available")
        # Volume/OI: the chain snapshot carries oi=None by design (see
        # contract_selector) — omit so it renders MISSING, never 0/STALE.
        if buying_power is not None:
            contract_v2["buying_power"] = pf(f"${float(buying_power):,.0f}", "VERIFIED",
                                             basis="options buying power at entry")

    frozen: dict = {}
    if hard_stop is not None:
        frozen["hard_stop"] = pf(round(float(hard_stop), 4), "ENGINE")
    if tp1 is not None:
        frozen["tp1"] = pf(round(float(tp1), 4), "ENGINE")
    if tp2 is not None:
        frozen["tp2"] = pf(round(float(tp2), 4), "ENGINE")
    if prof.get("tp1_close_pct") is not None:
        frozen["tp1_close_pct"] = pf(f"{float(prof['tp1_close_pct']) * 100:.0f}%", "ENGINE")
    if prof.get("tp2_close_pct") is not None:
        frozen["tp2_close_pct"] = pf(f"{float(prof['tp2_close_pct']) * 100:.0f}%", "ENGINE")
    cascade_txt = None
    if prof.get("cascade_close_pct") is not None:
        cascade_txt = f"trim {float(prof['cascade_close_pct']) * 100:.0f}% of non-runner"
        if prof.get("cascade_retrace_pct") is not None:
            cascade_txt += f" · {float(prof['cascade_retrace_pct']) * 100:.0f}% retrace trigger"
    if cascade_txt:
        frozen["cascade"] = pf(cascade_txt, "ENGINE")
    if prof.get("runner_mode"):
        frozen["runner_mode"] = pf(str(prof["runner_mode"]), "ENGINE")

    v2: dict = {
        "schema": "trade-log-v2/1",
        "strategy_name": strategy_name,
        "config_hash": config_hash(prof),
        "frozen_config": frozen,
        "events": [{
            "t": entry_time_iso,
            "code": "ENTRY",
            "p": "VERIFIED",
            "qty_before": 0,
            "qty_closed": 0,
            "qty_after": qty,
            "premium": round(float(entry_premium), 4),
            "premium_source": "fill",
            "underlying": None,  # filled by the caller when known
            "leg_pnl": None,
            "cum_pnl": 0.0,
        }],
    }
    if entry:
        v2["entry"] = entry
    if comp and isinstance(comp, dict) and comp.get("total") is not None:
        v2["composite"] = {"total": int(comp["total"]), "tier": comp.get("tier"), "rows": rows}
    elif rows:
        v2["composite"] = {"total": None, "tier": None, "rows": rows}
    if contract_v2:
        v2["contract"] = contract_v2
    return v2


def build_log_v2_exit_event(code: str, qty_before: int, qty_closed: int,
                            qty_after: int, premium: Optional[float],
                            underlying: Optional[float], leg_pnl: Optional[float],
                            cum_pnl: Optional[float], armed: Optional[dict],
                            vwap_txt: Optional[str], orb_txt: Optional[str],
                            time_iso: str) -> dict:
    """One v2 exit-leg event. Technicals at exit are limited to what the
    engine holds at decision time (session VWAP + ORB position from live
    inputs); a fresh composite is NOT computed here — that would be a new
    market-data evaluation inside the exit path, not a log of the decision
    as made, so composite_total stays absent (MISSING) on exit legs.
    """
    technicals = {}
    if vwap_txt:
        technicals["vwap"] = vwap_txt
    if orb_txt:
        technicals["orb"] = orb_txt
    event: dict = {
        "t": time_iso,
        "code": code,
        "p": "VERIFIED",
        "qty_before": qty_before,
        "qty_closed": qty_closed,
        "qty_after": qty_after,
        "premium": round(float(premium), 4) if premium is not None else None,
        "premium_source": "fill/mid",
        "underlying": round(float(underlying), 2) if underlying is not None else None,
        "leg_pnl": round(float(leg_pnl), 2) if leg_pnl is not None else None,
        "cum_pnl": round(float(cum_pnl), 2) if cum_pnl is not None else None,
    }
    if armed:
        event["armed"] = {k: (round(float(v), 4) if isinstance(v, (int, float)) else v)
                          for k, v in armed.items()}
    if technicals:
        event["technicals"] = technicals
    return event


def build_log_v2_cascade_event(code: str, qty_before: int, qty_closed: int,
                               qty_after: int, price: Optional[float],
                               underlying: Optional[float], peak: Optional[float],
                               trigger: Optional[float], deadline_iso: Optional[str],
                               bars: Optional[list], blocked_reason: Optional[str],
                               time_iso: str) -> dict:
    """A cascade candidate / fire / blocked event (a non-exit decision,
    except CASCADE_FIRE, whose qty_closed is the trim the engine then sells
    via the normal exit path — the CASCADE_EXIT leg carries the fill)."""
    evidence: dict = {}
    if peak is not None:
        evidence["peak"] = round(float(peak), 4)
    if trigger is not None:
        evidence["trigger"] = round(float(trigger), 4)
    if deadline_iso:
        evidence["deadline"] = deadline_iso
    if bars:
        evidence["bars"] = bars
    event: dict = {
        "t": time_iso,
        "code": code,
        "p": "ENGINE",
        "qty_before": qty_before,
        "qty_closed": qty_closed,
        "qty_after": qty_after,
        "premium": round(float(price), 4) if price is not None else None,
        "underlying": round(float(underlying), 2) if underlying is not None else None,
    }
    if evidence:
        event["evidence"] = evidence
    if blocked_reason:
        event["blocked_reason"] = blocked_reason
    return event


def _iso_or_none(value) -> Optional[str]:
    """Datetime → offset-aware ISO string; strings pass through unchanged."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(value)


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def enrich_open_trades_with_live_pnl(trades: list) -> list:
    """
    orb_trades.pnl/pnl_pct are only ever written by TradeLogger.log_exit() —
    they stay NULL for the entire life of an open position, so a bare trade
    list showed "no P&L" at all for a still-open row, even a swing/weekly
    hold sitting open for days. Attaches a live, unrealized
    live_price/live_pnl/live_pnl_pct to each still-open row — a separate
    field from the real (realized) pnl/pnl_pct, never written to the DB, so
    a partially-closed (TP1-hit) row's real partial-realized pnl is never
    confused with this estimate.

    Shared by strategy_routes.py's /strategy/trades (Trade Log) and
    ReviewGenerator's open-positions section (Daily Review) — module-level,
    not a TradeLogger method, so ReviewGenerator (which only holds a raw
    Supabase client, not a TradeLogger instance) can import it directly
    without a circular import back through strategy_routes.py.

    Always goes straight to a REST quote (AlpacaOptionService.
    get_contract_prices_batch) rather than trying to reuse a resident
    ORBEngine's in-memory price — a multi-day swing/weekly hold has no
    guarantee its option-stream subscription is still alive or its cached
    price is fresh, whereas a REST snapshot is correct regardless of how
    long the position has been open or whether the process restarted since.
    """
    open_rows = [t for t in trades if t.get("exit_time") is None and t.get("contract_symbol")]
    if not open_rows:
        return trades

    from services.alpaca.alpaca_option_service import get_alpaca_option_service

    symbols = list({t["contract_symbol"] for t in open_rows})
    try:
        prices = _run_async(get_alpaca_option_service().get_contract_prices_batch(symbols))
    except Exception as e:
        logger.warning("[trades] live price fetch failed for %d open row(s): %s", len(open_rows), e)
        return trades

    for row in open_rows:
        price = prices.get(row["contract_symbol"])
        entry = row.get("entry_premium")
        qty   = (row.get("qty_entered") or 0) - (row.get("qty_exited") or 0)
        if price is None or not entry or qty <= 0:
            continue
        row["live_price"]   = round(price, 4)
        row["live_pnl"]     = round((price - entry) * qty * 100, 2)
        row["live_pnl_pct"] = round((price - entry) / entry * 100, 2)

    return trades


def _notify_pending() -> None:
    """Tell connected phones the pending-confirmation list changed (/ws/app,
    polling audit C2) — they refetch instead of polling every 5s."""
    try:
        from services.websocket.app_events import notify_app
        notify_app("pending")
    except Exception:
        pass


_LOG_V2_LOCK = threading.RLock()


class TradeLogger:
    def __init__(self):
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not url or not key:
            raise ValueError("Supabase credentials not set")
        self.client: Client = create_client(url, key)

    # ── Multi-strategy config (strategy_configs table) ──────────────────────────

    def load_configs(self) -> list[dict]:
        """Return all rows from strategy_configs, ordered by created_at."""
        try:
            res = self.client.table("strategy_configs").select("*").order("created_at").execute()
            return res.data or []
        except Exception as e:
            logger.error("[TradeLogger] load_configs failed: %s", e)
            return []

    def save_strategy_config(self, config: dict) -> dict | None:
        """
        Upsert a row in strategy_configs.  If config has an 'id' key the row is
        updated; otherwise a new row is inserted and the returned dict includes
        the generated UUID.
        """
        try:
            row = {
                "ticker":                 config.get("ticker", "IWM"),
                "paper_mode":             config.get("paper_mode", True),
                "active":                 config.get("active", True),
                "profile":                config.get("profile", "THUNDER_CAT"),
                "trade_days":             config.get("trade_days", [0, 2, 4]),
                "strategy_name":          config.get("strategy_name", ""),
                "capital_limit":          config.get("capital_limit"),
                "bypass_breakout_window": config.get("bypass_breakout_window", False),
                "custom_thresholds":      config.get("custom_thresholds"),
                "exit_overrides":         config.get("exit_overrides"),
                "budget_otm_mode":        config.get("budget_otm_mode", False),
                "otm_fib_level":          config.get("otm_fib_level", "1.0"),
                "debug_mode":             config.get("debug_mode", False),
                "smart_contracts":        config.get("smart_contracts", False),
                "confirm_entry":          config.get("confirm_entry", False),
                "paired_strategy_id":     config.get("paired_strategy_id"),
                "paused_by_kill_switch":  config.get("paused_by_kill_switch", False),
                "technicals_gate":        config.get("technicals_gate"),
                "updated_at":             utcnow_iso(),
            }
            if "id" in config and config["id"]:
                row["id"] = config["id"]
            else:
                row["id"] = str(uuid.uuid4())
            try:
                res = self.client.table("strategy_configs").upsert(row, on_conflict="id").execute()
            except Exception as e:
                # technicals_gate column not migrated yet — save everything
                # else rather than failing every strategy save. Run
                # 20260927_strategy_configs_technicals_gate.sql to persist it.
                if "technicals_gate" not in str(e):
                    raise
                logger.error("[TradeLogger] strategy_configs.technicals_gate column missing — "
                             "saved without it (run the migration)")
                row.pop("technicals_gate", None)
                res = self.client.table("strategy_configs").upsert(row, on_conflict="id").execute()
            return res.data[0] if res.data else row
        except Exception as e:
            logger.error("[TradeLogger] save_strategy_config failed: %s", e)
            return None

    def delete_strategy_config(self, strategy_id: str):
        try:
            # Nullify strategy_id in dependent tables first so any FK constraint
            # (added via the Supabase dashboard) doesn't block the delete.
            for table in ("orb_trades", "orb_session", "orb_debug_logs"):
                try:
                    self.client.table(table).update({"strategy_id": None}).eq("strategy_id", strategy_id).execute()
                except Exception:
                    pass  # table may not have strategy_id column — safe to ignore
            # Belt-and-suspenders: unlink any config still pointing at this one as
            # its paired sibling. The route layer (_sync_paired_strategy) already
            # does this for normal delete requests, but this covers any other
            # caller of delete_strategy_config directly.
            try:
                self.client.table("strategy_configs").update(
                    {"paired_strategy_id": None}
                ).eq("paired_strategy_id", strategy_id).execute()
            except Exception:
                pass
            self.client.table("strategy_configs").delete().eq("id", strategy_id).execute()
        except Exception as e:
            logger.error("[TradeLogger] delete_strategy_config failed: %s", e)

    # ── Pending trade confirmations (confirm_entry gate) ────────────────────────

    def create_pending_confirmation(self, row: dict) -> dict | None:
        """Insert a new orb_pending_confirmations row. Returns the saved row (with id)."""
        try:
            row = {**row, "id": row.get("id") or str(uuid.uuid4())}
            res = self.client.table("orb_pending_confirmations").insert(row).execute()
            _notify_pending()
            return res.data[0] if res.data else None
        except Exception as e:
            logger.error("[TradeLogger] create_pending_confirmation failed: %s", e)
            return None

    def get_pending_confirmation(self, pending_id: str) -> dict | None:
        try:
            res = (
                self.client.table("orb_pending_confirmations")
                .select("*").eq("id", pending_id).limit(1).execute()
            )
            return res.data[0] if res.data else None
        except Exception as e:
            logger.error("[TradeLogger] get_pending_confirmation failed: %s", e)
            return None

    def list_open_pending_confirmations(self) -> list[dict]:
        """All confirmations still awaiting a user response, oldest first."""
        try:
            res = (
                self.client.table("orb_pending_confirmations")
                .select("*").eq("status", "PENDING").order("created_at").execute()
            )
            return res.data or []
        except Exception as e:
            logger.error("[TradeLogger] list_open_pending_confirmations failed: %s", e)
            return []

    def update_pending_confirmation(self, pending_id: str, patch: dict) -> dict | None:
        try:
            res = (
                self.client.table("orb_pending_confirmations")
                .update(patch).eq("id", pending_id).execute()
            )
            _notify_pending()
            return res.data[0] if res.data else None
        except Exception as e:
            logger.error("[TradeLogger] update_pending_confirmation failed: %s", e)
            return None

    def expire_stale_pending_confirmations(self, now=None) -> int:
        """
        Bulk-expire stale PENDING rows, regardless of whether a live
        in-memory ORBEngine still references them. Safety net for a backend
        restart while a confirmation was open — ORBEngine.expire_pending_if_stale()
        only catches that case if the same engine instance survives to check its
        own state; a fresh engine after a redeploy has no memory of it at all.

        Two passes (CodeRabbit PR #129 T3):
        1. Legacy timer rows: expires_at in the past (pre-0.8.08 rows, which
           carried a real 5-minute expiry).
        2. Session-passed rows: created before the session-end cutoff. Since
           0.8.08 every new row carries the far-future 2999 sentinel as
           expires_at, so pass 1 never matches them — without this pass a
           confirmation still open at the close would stay PENDING overnight
           with no live engine to expire it. The cutoff is today's 16:00 ET
           once the close has passed (so today's rows expire too), else
           today's 00:00 ET (prior-day rows only — a same-day row is never
           touched during market hours). `now` is a clock-injection seam
           for tests; callers pass nothing and the wall clock is used.
        """
        try:
            now_iso = utcnow_iso()
            now_et = now or datetime.now(ET_TZ)
            if now_et.hour >= 16:
                cutoff_et = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
            else:
                cutoff_et = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
            cutoff_iso = cutoff_et.astimezone(timezone.utc).isoformat()
            expired = 0
            res = (
                self.client.table("orb_pending_confirmations")
                .update({"status": "EXPIRED", "resolved_at": now_iso})
                .eq("status", "PENDING")
                .lt("expires_at", now_iso)
                .execute()
            )
            if res.data:
                expired += len(res.data)
            res = (
                self.client.table("orb_pending_confirmations")
                .update({"status": "EXPIRED", "resolved_at": now_iso})
                .eq("status", "PENDING")
                .lt("created_at", cutoff_iso)
                .execute()
            )
            if res.data:
                expired += len(res.data)
            if expired:
                _notify_pending()
            return expired
        except Exception as e:
            logger.error("[TradeLogger] expire_stale_pending_confirmations failed: %s", e)
            return 0

    # ── Gate watches (blocked breakout → wait-and-monitor, gate_watch.py) ─────

    def create_gate_watch(self, row: dict) -> dict | None:
        try:
            res = self.client.table("orb_gate_watches").insert(row).execute()
            _notify_pending()
            return res.data[0] if res.data else None
        except Exception as e:
            logger.error("[TradeLogger] create_gate_watch failed: %s", e)
            return None

    def update_gate_watch(self, watch_id: str, patch: dict) -> None:
        try:
            self.client.table("orb_gate_watches").update(patch).eq("id", watch_id).execute()
            _notify_pending()
        except Exception as e:
            logger.error("[TradeLogger] update_gate_watch failed: %s", e)

    def list_gate_watches(self, strategy_id: str | None = None, status: str = "watching") -> list[dict]:
        try:
            q = self.client.table("orb_gate_watches").select("*").eq("status", status)
            if strategy_id:
                q = q.eq("strategy_id", strategy_id)
            return q.order("created_at").execute().data or []
        except Exception as e:
            logger.error("[TradeLogger] list_gate_watches failed: %s", e)
            return []

    def expire_stale_gate_watches(self) -> int:
        """Safety net for watches left behind by an engine that no longer
        exists (redeploy, deleted strategy) — same role as
        expire_stale_pending_confirmations."""
        try:
            now_iso = utcnow_iso()
            res = (
                self.client.table("orb_gate_watches")
                .update({"status": "expired", "reason": "deadline passed (engine not running)",
                         "resolved_at": now_iso})
                .eq("status", "watching")
                .lt("expires_at", now_iso)
                .execute()
            )
            if res.data:
                _notify_pending()
            return len(res.data or [])
        except Exception as e:
            logger.error("[TradeLogger] expire_stale_gate_watches failed: %s", e)
            return 0

    # ── Limit sell ladder (working_limit_orders) ────────────────────────────────

    def insert_limit_order(self, row: dict) -> bool:
        try:
            self.client.table("working_limit_orders").insert(row).execute()
            return True
        except Exception as e:
            logger.error("[TradeLogger] insert_limit_order failed: %s", e)
            return False

    def update_limit_order(self, order_id: str, patch: dict) -> bool:
        try:
            patch = {**patch, "updated_at": utcnow_iso()}
            self.client.table("working_limit_orders").update(patch).eq("order_id", order_id).execute()
            return True
        except Exception as e:
            logger.error("[TradeLogger] update_limit_order failed: %s", e)
            return False

    def list_open_limit_orders(self, trade_id: str) -> list[dict]:
        """Rows still working (or partially filled) for one position."""
        try:
            res = (
                self.client.table("working_limit_orders").select("*")
                .eq("trade_id", trade_id)
                .in_("status", ["working", "partially_filled"])
                .order("placed_at").execute()
            )
            return res.data or []
        except Exception as e:
            logger.error("[TradeLogger] list_open_limit_orders failed: %s", e)
            return []

    # ── Session logging ─────────────────────────────────────────────────────────

    def log_session(self, ticker: str, session_date, orh: float, orl: float,
                    orb_range: float, vix: float, sentiment: str, profile: str,
                    strategy_id: str = None):
        try:
            self.client.table("orb_session").upsert({
                "session_date": str(session_date),
                "strategy_id": strategy_id,
                "ticker":      ticker,
                "profile":     profile,
                "orh":         orh,
                "orl":         orl,
                "orb_range":   orb_range,
                "vix":         vix,
                "sentiment":   sentiment,
                "trade_taken": False,
            }, on_conflict="session_date,strategy_id").execute()
        except Exception as e:
            logger.error("[TradeLogger] log_session failed: %s", e)

    def log_skip(self, ticker: str, reason: str, session_date, profile: str,
                 strategy_id: str = None):
        try:
            self.client.table("orb_session").upsert({
                "session_date": str(session_date),
                "strategy_id": strategy_id,
                "ticker":      ticker,
                "profile":     profile,
                "trade_taken": False,
                "skip_reason": reason,
            }, on_conflict="session_date,strategy_id").execute()
        except Exception as e:
            logger.error("[TradeLogger] log_skip failed: %s", e)

    # ── Trade logging ───────────────────────────────────────────────────────────

    @staticmethod
    def _fetch_equity(trading_client) -> Optional[float]:
        """Best-effort current account equity for the account behind `trading_client`.
        Never raises — a snapshot failure shouldn't block trade logging."""
        if trading_client is None:
            return None
        try:
            return float(trading_client.get_account().equity)
        except Exception as e:
            logger.warning("[TradeLogger] equity snapshot failed: %s", e)
            return None

    def log_entry(self, ticker: str, direction: str, contract: dict,
                  entry_premium: float, orh: float, orl: float,
                  fib_levels: dict, session_date, profile: str, qty: int,
                  underlying_price_entry: Optional[float] = None,
                  vix_at_entry: Optional[float] = None,
                  strategy_id: Optional[str] = None,
                  paper_mode: bool = True,
                  trade_type: str = "STRATEGY",
                  trading_client=None,
                  exit_overrides: Optional[dict] = None,
                  hard_stop_price: Optional[float] = None,
                  tp1_price: Optional[float] = None,
                  tp2_price: Optional[float] = None,
                  log_v2: Optional[dict] = None) -> Optional[str]:
        # Snapshot account equity right as the position opens — the baseline
        # `log_exit` compares against when the trade fully closes, so the
        # Trade Log can show this trade's real account-level impact rather
        # than just its own entry/exit premium math.
        account_balance_before = self._fetch_equity(trading_client)

        row = {
            "trade_date":             str(session_date),
            "ticker":                 ticker,
            "profile":                profile,
            "direction":              direction,
            "contract_symbol":        contract["symbol"],
            "strike":                 contract["strike"],
            "expiry":                 str(contract["expiry"]),
            "entry_premium":          entry_premium,
            "qty_entered":            qty,
            "qty_exited":             0,
            "entry_time":             utcnow_iso(),
            "orh":                    orh,
            "orl":                    orl,
            "fib_targets":            fib_levels,
            "flow_confirmed":         True,
            "underlying_price_entry": underlying_price_entry,
            "vix_at_entry":           vix_at_entry,
            "strategy_id":            strategy_id,
            "paper_mode":             paper_mode,
            "trade_type":             trade_type,
            # Exact levels/overrides at entry — lets a restart reconstruct this
            # position's exit management precisely instead of just re-deriving
            # a named profile's *default* thresholds (which would silently
            # widen/change the stop for a manually-overridden trade). See
            # docs/incidents/2026-07-14-position-lost-on-restart.md.
            "exit_overrides":         exit_overrides,
            "hard_stop_price":        hard_stop_price,
            "tp1_price":              tp1_price,
            "tp2_price":              tp2_price,
        }
        if account_balance_before is not None:
            row["account_balance_before"] = account_balance_before

        # Several columns here require DB migrations that may not have run yet
        # (exit_stages, account_balance_before, and the recovery fields above)
        # — progressively drop whichever named group of columns triggers a
        # "column not found" style error, rather than failing the whole insert
        # (and losing the trade record) over a migration that hasn't landed.
        optional_groups = [
            ("log_v2",),
            ("exit_stages",),
            ("account_balance_before",),
            ("exit_overrides", "hard_stop_price", "tp1_price", "tp2_price"),
        ]
        attempt_row = dict(row, exit_stages=[])
        if log_v2 is not None:
            attempt_row["log_v2"] = log_v2
        remaining_groups = list(optional_groups)

        while True:
            try:
                res = self.client.table("orb_trades").insert(attempt_row).execute()
                return res.data[0]["id"] if res.data else None
            except Exception as e:
                err_str = str(e)
                dropped = False
                for group in list(remaining_groups):
                    if any(col in err_str for col in group):
                        for col in group:
                            attempt_row.pop(col, None)
                        remaining_groups.remove(group)
                        dropped = True
                        logger.warning(
                            "[TradeLogger] log_entry: column(s) %s missing — "
                            "retrying without them (run Supabase migration to fix)", group,
                        )
                        break
                if not dropped:
                    logger.error("[TradeLogger] log_entry failed: %s", e)
                    return None

    def log_add_to_position(self, trade_id: str, entry_premium: float, qty_entered: int,
                            hard_stop_price: Optional[float] = None,
                            tp1_price: Optional[float] = None,
                            tp2_price: Optional[float] = None) -> bool:
        """
        Re-anchor an already-open orb_trades row after add_to_position() blends
        the entry premium/qty in the live ExitManager, so the persisted row never
        diverges from the engine's in-memory state. Without this, log_exit()
        later recomputes realized P&L from the row's original (pre-add)
        entry_premium/qty_entered, silently corrupting the Trade Log for any
        position that had contracts added to it. See docs/incidents/
        2026-07-14-position-lost-on-restart.md for why exit_overrides / the
        hard_stop / tp1 / tp2 columns exist alongside entry_premium here.

        Returns True only if the row was actually updated. The caller (engine
        add_to_position()) surfaces a False return as a loud debug-tab error —
        previously a failed write here was only ever a server-log line, so the
        DB row could silently drift from Alpaca's real position and nothing
        would catch it until the next restart re-applied the stale qty. See
        the 2026-07-17 "8 contracts added, showed 2 after restart" incident.
        """
        update = {
            "entry_premium": entry_premium,
            "qty_entered":   qty_entered,
        }
        if hard_stop_price is not None:
            update["hard_stop_price"] = hard_stop_price
        if tp1_price is not None:
            update["tp1_price"] = tp1_price
        if tp2_price is not None:
            update["tp2_price"] = tp2_price

        try:
            res = self.client.table("orb_trades").update(update).eq("id", trade_id).execute()
            # A zero-row match (e.g. a stale/wrong trade_id) doesn't raise —
            # treat it as a failure too, since it means nothing was persisted.
            return bool(res.data)
        except Exception as e:
            err_str = str(e)
            # hard_stop_price/tp1_price/tp2_price require a DB migration that may
            # not have run yet — fall back to just entry_premium/qty_entered so
            # the P&L-critical fields still persist even if the recovery-level
            # columns aren't available.
            if any(col in err_str for col in ("hard_stop_price", "tp1_price", "tp2_price")):
                logger.warning(
                    "[TradeLogger] log_add_to_position: recovery column(s) missing — "
                    "retrying with entry_premium/qty_entered only (run Supabase migration to fix)"
                )
                try:
                    res2 = self.client.table("orb_trades").update({
                        "entry_premium": entry_premium,
                        "qty_entered":   qty_entered,
                    }).eq("id", trade_id).execute()
                    return bool(res2.data)
                except Exception as e2:
                    logger.error("[TradeLogger] log_add_to_position failed: %s", e2)
                    return False
            else:
                logger.error("[TradeLogger] log_add_to_position failed: %s", e)
                return False

    def update_exit_levels(self, trade_id: str,
                            hard_stop_price: Optional[float] = None,
                            tp1_price: Optional[float] = None,
                            tp2_price: Optional[float] = None,
                            runner_mode: Optional[str] = None,
                            cascade_enabled: Optional[bool] = None,
                            exit_overrides_patch: Optional[dict] = None) -> bool:
        """
        Persist a mid-trade exit-level edit (PATCH /configs/<id>/exits →
        ExitManager.apply_overrides()) to the open orb_trades row, so
        recover_position() can restore the EDITED level after a restart
        instead of silently reverting to whatever was set at entry.

        Root cause this closes (2026-08-04): apply_overrides() only ever
        mutated the in-memory ExitManager — a user raising TP1 from 1.21 to
        5, or switching runner_mode to "none", had that change vanish on the
        next Railway redeploy because recover_position() rebuilds hard_stop/
        tp1/tp2/runner_mode from this row, which was last written at entry
        and never touched again. See docs/incidents/
        2026-07-14-position-lost-on-restart.md for the original version of
        this same class of bug (that one was about state disappearing
        entirely; this is state silently reverting to a stale value).

        exit_overrides_patch (2026-09-15) closes the SAME gap for
        sl_grace_minutes/tp_enabled/sl_floor_enabled edits, which have no
        dedicated column — recover_position() rebuilds this trade's
        ExitManager from `exit_overrides` (a JSON snapshot of the profile
        used at entry, read straight back as ExitManager's __init__ profile
        dict), so those three fields only survive a restart if the CURRENT
        value gets merged into that same JSON, not just held in-memory. A
        plain column `.update()` would REPLACE the whole JSON value, wiping
        out the sizing fields entry stored there — so this reads the
        existing exit_overrides first and merges the patch into it.

        Sparse by design — only the fields actually passed get written, same
        convention as apply_overrides()'s own kwargs. Best-effort: a failed
        write here does not undo the in-memory edit, which stays in effect
        for the rest of this process's life either way; only a subsequent
        restart would be affected, so this logs rather than raises.
        """
        update: dict = {}
        if hard_stop_price is not None:
            update["hard_stop_price"] = hard_stop_price
        if tp1_price is not None:
            update["tp1_price"] = tp1_price
        if tp2_price is not None:
            update["tp2_price"] = tp2_price
        if runner_mode is not None:
            update["runner_mode"] = runner_mode
        if cascade_enabled is not None:
            update["cascade_enabled"] = cascade_enabled
        if exit_overrides_patch:
            try:
                row = (
                    self.client.table("orb_trades").select("exit_overrides")
                    .eq("id", trade_id).limit(1).execute()
                )
                current = (row.data[0].get("exit_overrides") or {}) if row.data else {}
                patch = dict(exit_overrides_patch)
                if "rung_state" in patch:
                    patch["rung_state"] = merge_rung_state(current.get("rung_state"), patch["rung_state"])
                update["exit_overrides"] = {**current, **patch}
            except Exception as e:
                logger.error(
                    "[TradeLogger] update_exit_levels: failed to read exit_overrides "
                    "for merge (trade_id=%s): %s — skipping that part of the persist",
                    trade_id, e,
                )
        if not update:
            return True  # nothing to persist — not an error

        try:
            res = self.client.table("orb_trades").update(update).eq("id", trade_id).execute()
            return bool(res.data)
        except Exception as e:
            err_str = str(e)
            # runner_mode/cascade_enabled require the 2026-08-04 migration,
            # which may not have run yet — retry with just the older,
            # already-existing hard_stop/tp1/tp2 columns so at least those
            # keep persisting instead of the whole update failing outright.
            if "runner_mode" in err_str or "cascade_enabled" in err_str:
                fallback = {k: v for k, v in update.items() if k in ("hard_stop_price", "tp1_price", "tp2_price")}
                if not fallback:
                    logger.warning(
                        "[TradeLogger] update_exit_levels: runner_mode/cascade_enabled "
                        "column(s) missing and nothing else to persist — run the Supabase "
                        "migration (skipping, in-memory edit still in effect this session)"
                    )
                    return False
                logger.warning(
                    "[TradeLogger] update_exit_levels: runner_mode/cascade_enabled column(s) "
                    "missing — retrying with hard_stop/tp1/tp2 only (run Supabase migration to fix)"
                )
                try:
                    res2 = self.client.table("orb_trades").update(fallback).eq("id", trade_id).execute()
                    return bool(res2.data)
                except Exception as e2:
                    logger.error("[TradeLogger] update_exit_levels fallback failed: %s", e2)
                    return False
            logger.error("[TradeLogger] update_exit_levels failed: %s", e)
            return False

    def log_exit(self, contract_symbol: str, exit_reason: str,
                 exit_premium: Optional[float], qty_closed: int, profile: str,
                 strategy_id: str = None,
                 underlying_price_exit: Optional[float] = None,
                 trading_client=None,
                 trade_id: Optional[str] = None,
                 armed_levels: Optional[dict] = None) -> bool:
        """
        Returns True only if a row was actually found and updated.

        armed_levels: snapshot of the SL/TP levels as armed at exit time
        (see ORBEngine._armed_levels_snapshot) — stored on the stage record
        so future "what was the stop when it sold" debugging doesn't have to
        guess from the entry-time levels. No migration needed: it lives in
        the exit_stages JSON.

        trade_id: the exact orb_trades row to close out. Always pass this when
        the caller already knows it (self.active_trade_id / row["id"] — every
        call site does). Without it, this used to fall back to "whichever row
        for this contract_symbol has the most recent entry_time" — harmless
        when a symbol trades once a day, but silently wrong the moment two
        rows ever share a symbol (e.g. a stuck/duplicate "still open" row that
        keeps getting reconciled): the exit would land on some OTHER row
        instead of the one that actually triggered it, corrupting that
        unrelated trade's pnl/qty_exited/account_balance_after while the real
        stale row never gets its exit_time set — so it re-triggers the exact
        same bogus "reconcile" on every future restart. See the 2026-07-17
        IWM $296C incident (duplicate "Reconciled from Alpaca" stages and a
        nonsense account-balance swing from a mismatched trading_client).
        """
        try:
            # Fetch the open trade — do NOT filter by exit_time so that partial
            # exits after TP1 (which already set exit_time) are still found.
            # `account_balance_before` may not exist yet pre-migration — fall
            # back to the column set that's guaranteed to be there.
            cols = "id, entry_premium, qty_entered, qty_exited, pnl, exit_stages, account_balance_before"
            cols_fallback = "id, entry_premium, qty_entered, qty_exited, pnl, exit_stages"
            try:
                q = self.client.table("orb_trades").select(cols)
                q = q.eq("id", trade_id) if trade_id else q.eq("contract_symbol", contract_symbol)
                res = q.order("entry_time", desc=True).limit(1).execute()
            except Exception:
                q = self.client.table("orb_trades").select(cols_fallback)
                q = q.eq("id", trade_id) if trade_id else q.eq("contract_symbol", contract_symbol)
                res = q.order("entry_time", desc=True).limit(1).execute()
            if not res.data:
                return False

            row = res.data[0]
            entry_p      = row["entry_premium"] or 0
            exit_p       = exit_premium or 0
            stage_pnl    = (exit_p - entry_p) * qty_closed * 100
            total_pnl    = (row.get("pnl") or 0) + stage_pnl
            qty_after    = min(row["qty_exited"] + qty_closed, row["qty_entered"])
            is_fully_closed = qty_after >= row["qty_entered"]
            # pnl_pct is relative to total entry cost so it stays meaningful
            total_cost = entry_p * row["qty_entered"] * 100
            total_pnl_pct = (total_pnl / total_cost * 100) if total_cost else 0

            # Build the stage record for this exit event
            stage = {
                "reason":  exit_reason,
                "qty":     qty_closed,
                "premium": round(exit_p, 4),
                "pnl":     round(stage_pnl, 2),
                "time":    utcnow_iso(),
            }
            if armed_levels:
                stage["armed_levels"] = armed_levels
            current_stages = row.get("exit_stages") or []
            new_stages = list(current_stages) + [stage]

            update: dict = {
                "exit_premium":          exit_p if exit_premium is not None else None,
                "qty_exited":            qty_after,
                "pnl":                   round(total_pnl, 2),
                "pnl_pct":               round(total_pnl_pct, 2),
                "exit_reason":           exit_reason,
                "underlying_price_exit": underlying_price_exit,
                "exit_stages":           new_stages,
            }

            # Populate dedicated TP1 / TP2 columns for easy querying and display
            if exit_reason == "TP1":
                update["tp1_premium"] = round(exit_p, 4)
                update["tp1_qty"]     = qty_closed
                update["tp1_pnl"]     = round(stage_pnl, 2)
            elif exit_reason in ("TP2", "TP2_FULL_CLOSE"):
                update["tp2_premium"] = round(exit_p, 4)
                update["tp2_qty"]     = qty_closed
                update["tp2_pnl"]     = round(stage_pnl, 2)

            # Only stamp exit_time when the position is fully closed so that
            # subsequent partial exit calls can still find the row.
            if is_fully_closed:
                update["exit_time"] = utcnow_iso()

                # Real account-level impact of this trade's full life, not just
                # its own premium math — only possible for trades that captured
                # a `account_balance_before` snapshot at entry (i.e. going forward).
                account_balance_before = row.get("account_balance_before")
                if account_balance_before is not None:
                    account_balance_after = self._fetch_equity(trading_client)
                    if account_balance_after is not None:
                        update["account_balance_after"]  = round(account_balance_after, 2)
                        update["account_balance_change"] = round(account_balance_after - account_balance_before, 2)

            # account_balance_after/change require a DB migration — try with them
            # first, fall back to the base update if the columns don't exist yet.
            try:
                self.client.table("orb_trades").update(update).eq("id", row["id"]).execute()
            except Exception as e:
                if "account_balance_after" not in str(e) and "account_balance_change" not in str(e):
                    raise
                stripped = {k: v for k, v in update.items()
                            if k not in ("account_balance_after", "account_balance_change")}
                logger.warning("[TradeLogger] log_exit: account_balance columns missing — "
                               "retrying without them (run Supabase migration to fix)")
                self.client.table("orb_trades").update(stripped).eq("id", row["id"]).execute()

            # Unified P&L cache: any exit (partial or full) changes realized P&L.
            self._invalidate_pnl_summary()

            q = self.client.table("orb_session").update({"trade_taken": True}).eq(
                "session_date", str(date.today())
            )
            if strategy_id:
                q = q.eq("strategy_id", strategy_id)
            q.execute()
            return True
        except Exception as e:
            logger.error("[TradeLogger] log_exit failed: %s", e)
            return False

    # ── Trade Logging v2 (log_v2 JSONB) ─────────────────────────────────────
    # Best-effort, never fatal: a failed v2 write logs a warning and returns
    # False — the trade itself is already recorded by log_entry/log_exit, and
    # a missing log_v2 column (migration not run) must never lose a fill.
    # Read-modify-write is serialized per process by _LOG_V2_LOCK: v2 writers
    # do NOT all run under the engine tick lock (_finalize_exit runs on a
    # priced-exit thread, overrides arrive from the persist pool, only the
    # cascade sink runs under the tick lock), so without this lock two
    # writers could read the same blob and the second would silently drop
    # the first writer's event. Module-level (not instance) because tests
    # build TradeLogger via __new__ without __init__.

    def _append_log_v2(self, trade_id: str, mutate) -> bool:
        if not trade_id:
            return False
        with _LOG_V2_LOCK:
            try:
                row = (
                    self.client.table("orb_trades").select("log_v2")
                    .eq("id", trade_id).limit(1).execute()
                )
            except Exception as e:
                logger.warning("[TradeLogger] log_v2 read failed (trade_id=%s): %s", trade_id, e)
                return False
            if not row.data:
                return False
            current = (row.data[0] or {}).get("log_v2") or {}
            if not isinstance(current, dict):
                current = {}
            try:
                updated = mutate(dict(current))
            except Exception as e:
                logger.warning("[TradeLogger] log_v2 build failed (trade_id=%s): %s", trade_id, e)
                return False
            try:
                self.client.table("orb_trades").update({"log_v2": updated}).eq("id", trade_id).execute()
                return True
            except Exception as e:
                if "log_v2" in str(e):
                    logger.warning(
                        "[TradeLogger] log_v2 column missing — v2 events not persisted "
                        "(run the log_v2 migration); trade logging itself is unaffected")
                    return False
                logger.warning("[TradeLogger] log_v2 update failed (trade_id=%s): %s", trade_id, e)
                return False

    def log_v2_entry(self, trade_id: str, v2: dict) -> bool:
        """Replace (or set) the whole v2 record — used only when log_entry
        itself could not carry it (e.g. a recovered trade re-anchoring)."""
        if not v2:
            return False
        return self._append_log_v2(trade_id, lambda _cur: dict(v2))

    def log_v2_event(self, trade_id: str, event: dict) -> bool:
        """Append one V2Event (exit leg, cascade candidate/fire/blocked)."""
        if not event:
            return False
        def _add(cur: dict) -> dict:
            events = list(cur.get("events") or [])
            events.append(event)
            cur["events"] = events
            return cur
        return self._append_log_v2(trade_id, _add)

    def log_v2_override(self, trade_id: str, override: dict) -> bool:
        """Append one mid-trade override {field, old, new, who, when, via}."""
        if not override:
            return False
        def _add(cur: dict) -> dict:
            overrides = list(cur.get("overrides") or [])
            overrides.append(override)
            cur["overrides"] = overrides
            return cur
        return self._append_log_v2(trade_id, _add)

    def _invalidate_pnl_summary(self):
        """Clear the account_pnl_summary cache (both modes — the exit row's
        mode isn't on hand here, and the next read recomputes cheaply)."""
        try:
            from services.strategy.pnl_summary import invalidate
            invalidate(self.client)
        except Exception as e:
            logger.warning("[TradeLogger] pnl summary invalidate failed: %s", e)

    # ── Reads ───────────────────────────────────────────────────────────────────

    def get_trades(self, limit: int = 20, ticker: str = None, profile: str = None,
                   trade_date: str = None) -> list:
        try:
            q = self.client.table("orb_trades").select("*").order("entry_time", desc=True).limit(limit)
            if ticker:
                q = q.eq("ticker", ticker)
            if profile:
                q = q.eq("profile", profile)
            if trade_date:
                q = q.eq("trade_date", trade_date)
            return q.execute().data or []
        except Exception as e:
            logger.error("[TradeLogger] get_trades failed: %s", e)
            return []

    def get_trades_closed_between(self, start_iso: str, end_iso: str,
                                  limit: int = 1000) -> list:
        """Rows fully closed in [start_iso, end_iso) by exit_time, whatever
        their entry date. `trade_date` is the ENTRY session, so a trade
        entered on an earlier session and closed today (a manual trade held
        overnight) is missing from a trade_date query — the boot seed for
        the account loss caps / after-loss latch (0.8.18) needs by close
        date. Bounds are timestamptz ISO strings (exit_time is UTC)."""
        try:
            return (
                self.client.table("orb_trades").select("*")
                .gte("exit_time", start_iso).lt("exit_time", end_iso)
                .order("exit_time").limit(limit).execute().data or []
            )
        except Exception as e:
            logger.error("[TradeLogger] get_trades_closed_between failed: %s", e)
            return []

    def get_open_trades(self) -> list[dict]:
        """
        Every orb_trades row with no exit_time yet — i.e. still open at the
        broker. Scanned once at boot to reattach exit-management state to
        whatever's actually still open, so a restart can never again leave a
        real position invisible and unmonitored in this app while it's still
        live at Alpaca. See docs/incidents/2026-07-14-position-lost-on-restart.md.
        """
        try:
            res = (
                self.client.table("orb_trades")
                .select("*")
                .is_("exit_time", "null")
                .order("entry_time")
                .execute()
            )
            return res.data or []
        except Exception as e:
            logger.error("[TradeLogger] get_open_trades failed: %s", e)
            return []

    def mark_expiry_reminder_sent(self, trade_id: str, milestone: str,
                                   already_sent: list[str]) -> bool:
        """
        Append `milestone` to an open trade's expiry_reminders_sent list so
        scheduler.check_expiry_reminders() never re-sends the same reminder on
        a later daily run. `already_sent` is whatever the caller already read
        for this row — passed in rather than re-fetched so this stays a single
        write, not a read-modify-write race against itself.
        """
        try:
            updated = list(already_sent) + [milestone]
            res = (
                self.client.table("orb_trades")
                .update({"expiry_reminders_sent": updated})
                .eq("id", trade_id)
                .execute()
            )
            return bool(res.data)
        except Exception as e:
            logger.error("[TradeLogger] mark_expiry_reminder_sent failed for %s/%s: %s",
                         trade_id, milestone, e)
            return False

    def reconcile_orphaned_trades(self):
        """
        Close any orb_trades rows that are still open (exit_time IS NULL) but
        whose expiry date is strictly before today. This catches trades that were
        never properly closed due to a crash/redeploy, or an option that just
        ran out the clock (no tick-driven exit ever fires for an untraded
        0DTE contract — expiration isn't a fill event, so nothing else in the
        app notices).

        Uses .lt (not .lte) so a contract expiring TODAY is never blind-closed
        here — it's still live and tradeable all day today, with no broker
        check in this function at all. 2026-07-31: .lte was closing today-
        expiring 0DTE contracts as EXPIRED_WORTHLESS mid-session on every
        boot/restart and every 09:35 ET calculate_orb() run, even though they
        were still genuinely open at the broker (this fires purely off
        expiry <= today, with no position lookup). Same-day rows now fall
        through to get_open_trades() -> _reconcile_trade_with_broker() in
        recover_open_positions(), which actually checks Alpaca before ever
        closing anything.

        Recorded as a full loss of the premium paid (exit_premium=0,
        qty_exited=full remaining qty), since an expired contract with no
        broker record of a sell fill overwhelmingly means it expired
        worthless — the same convention _reconcile_trade_with_broker uses.
        Previously this recorded a fictitious $0 P&L "close" with
        qty_exited=0, which not only misreported the loss but also excluded
        the trade from win/loss stats entirely (pnl=0 counts as neither).
        NOTE: doesn't cover the rarer case of an ITM auto-exercise (Alpaca
        assigns/converts to a stock position instead of the contract just
        vanishing) — that shows up as a broker mismatch elsewhere, not here.
        """
        try:
            today = date.today().isoformat()
            res = (
                self.client.table("orb_trades")
                .select("id, contract_symbol, entry_premium, qty_entered, qty_exited, expiry")
                .is_("exit_time", "null")
                .lt("expiry", today)
                .execute()
            )
            rows = res.data or []
            if not rows:
                return
            now = utcnow_iso()
            for row in rows:
                entry_premium = row.get("entry_premium") or 0
                qty_remaining = max(int(row["qty_entered"]) - int(row.get("qty_exited") or 0), 0)
                loss = round(entry_premium * qty_remaining * 100, 2)
                self.client.table("orb_trades").update({
                    "exit_time":    now,
                    "exit_premium": 0.0,
                    "exit_reason":  "EXPIRED_WORTHLESS",
                    "pnl":          -loss,
                    "pnl_pct":      -100.0 if entry_premium else 0.0,
                    "qty_exited":   row["qty_entered"],
                }).eq("id", row["id"]).execute()
                logger.warning(
                    "[TradeLogger] Orphaned trade reconciled as expired worthless: %s "
                    "(id=%s, loss=$%.2f)",
                    row.get("contract_symbol"), row["id"], loss,
                )
            logger.info("[TradeLogger] Reconciled %d orphaned trade(s)", len(rows))
            self._invalidate_pnl_summary()
        except Exception as e:
            logger.error("[TradeLogger] reconcile_orphaned_trades failed: %s", e)

    def get_stats(self, profile: str = None, paper_mode: bool = None) -> dict:
        try:
            q = self.client.table("orb_trades").select("pnl, pnl_pct, exit_reason")
            if profile:
                q = q.eq("profile", profile)
            # paper_mode filter keeps the home account card's PERFORMANCE
            # section mode-pure (live vs paper) instead of blending both.
            if paper_mode is not None:
                q = q.eq("paper_mode", paper_mode)
            rows = q.execute().data or []
            if not rows:
                return self._empty_stats()
            wins      = [r for r in rows if (r.get("pnl") or 0) > 0]
            losses    = [r for r in rows if (r.get("pnl") or 0) < 0]
            total_pnl = sum(r.get("pnl") or 0 for r in rows)
            win_rate  = len(wins) / len(rows) * 100 if rows else 0
            avg_win   = sum(r.get("pnl") or 0 for r in wins) / len(wins) if wins else 0
            avg_loss  = sum(r.get("pnl") or 0 for r in losses) / len(losses) if losses else 0
            return {
                "total_trades": len(rows),
                "wins":         len(wins),
                "losses":       len(losses),
                "win_rate_pct": round(win_rate, 1),
                "total_pnl":    round(total_pnl, 2),
                "avg_winner":   round(avg_win, 2),
                "avg_loser":    round(avg_loss, 2),
            }
        except Exception as e:
            logger.error("[TradeLogger] get_stats failed: %s", e)
            return self._empty_stats()

    def get_stats_by_profile(self) -> list:
        from services.strategy.profiles import PROFILES
        return [self.get_stats(profile=k) | {"profile": k} for k in PROFILES]

    def get_stats_by_hour(self, profile: str = None) -> list:
        """
        Win-rate/avg-P&L broken down by ENTRY hour (ET, market time — not the
        UTC storage timezone) — a manual analytics view for spotting whether
        a profile's setups actually perform worse later in the session, e.g.
        REVERSAL entries taken well after the opening range vs. right after
        it. Deliberately NOT wired into any live entry/selection decision —
        there isn't enough trade history yet to do that safely; this is for
        you to look at and hand-tune profile parameters (breakout_time_limit_min,
        strike_offset/target_delta, etc.) if a pattern is obvious.

        Only returns hours that actually have ≥1 trade — a full 9-16 fixed
        range would mostly be empty rows for a low-volume profile.
        """
        try:
            q = self.client.table("orb_trades").select("pnl, pnl_pct, exit_reason, entry_time")
            if profile:
                q = q.eq("profile", profile)
            rows = q.execute().data or []
            if not rows:
                return []

            from collections import defaultdict
            buckets: dict = defaultdict(list)
            for r in rows:
                raw = r.get("entry_time")
                if not raw:
                    continue
                try:
                    # Stored as UTC isoformat (see log_entry) — convert to ET
                    # so the hour bucket matches market clock time, not UTC.
                    dt_utc = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if dt_utc.tzinfo is None:
                        dt_utc = pytz.utc.localize(dt_utc)
                    hour = dt_utc.astimezone(ET_TZ).hour
                except (ValueError, TypeError):
                    continue
                buckets[hour].append(r)

            out = []
            for hour in sorted(buckets.keys()):
                stats = self._compute_stats_from_rows(buckets[hour])
                period_end = (hour + 1) % 24
                out.append({
                    **stats,
                    "hour": hour,
                    "hour_label": f"{hour % 12 or 12}{'am' if hour < 12 else 'pm'}"
                                  f"–{period_end % 12 or 12}{'am' if period_end < 12 else 'pm'}",
                })
            return out
        except Exception as e:
            logger.error("[TradeLogger] get_stats_by_hour failed: %s", e)
            return []

    def get_performance(self, paper_mode: bool = None) -> dict:
        """
        Returns overall + per-strategy + per-profile performance ratings (0–100).
        Queries orb_trades joined with strategy_configs for per-strategy breakdowns.
        paper_mode=True/False restricts every section to paper/live trades;
        None keeps the legacy blended behavior.
        """
        try:
            # Overall
            all_stats = self.get_stats(paper_mode=paper_mode)
            overall = {**all_stats, **self.compute_rating(all_stats)}

            # Per-strategy: group by strategy_id
            q = (
                self.client.table("orb_trades")
                .select("strategy_id, pnl, pnl_pct, exit_reason")
            )
            if paper_mode is not None:
                q = q.eq("paper_mode", paper_mode)
            res = q.execute()
            rows = res.data or []

            # Load config names
            configs = {c["id"]: c for c in (self.load_configs() or [])}

            from collections import defaultdict
            buckets: dict = defaultdict(list)
            for r in rows:
                key = r.get("strategy_id") or "__unknown__"
                buckets[key].append(r)

            by_strategy = []
            for sid, trades in buckets.items():
                s = self._compute_stats_from_rows(trades)
                cfg = configs.get(sid, {})
                by_strategy.append({
                    **s,
                    **self.compute_rating(s),
                    "strategy_id":   sid,
                    "strategy_name": cfg.get("strategy_name", "Unknown"),
                    "ticker":        cfg.get("ticker", ""),
                    "profile":       cfg.get("profile", ""),
                })
            by_strategy.sort(key=lambda x: x["score"], reverse=True)

            # Per-profile
            from services.strategy.profiles import PROFILES
            by_profile = []
            for pk in PROFILES:
                s = self.get_stats(profile=pk, paper_mode=paper_mode)
                by_profile.append({**s, **self.compute_rating(s), "profile": pk})

            return {
                "overall":     overall,
                "by_strategy": by_strategy,
                "by_profile":  by_profile,
            }
        except Exception as e:
            logger.error("[TradeLogger] get_performance failed: %s", e)
            empty = {**self._empty_stats(), **self.compute_rating(self._empty_stats())}
            return {"overall": empty, "by_strategy": [], "by_profile": []}

    # ── Rating ───────────────────────────────────────────────────────────────────

    @staticmethod
    def compute_rating(stats: dict) -> dict:
        """
        Score a strategy's performance 0–100 across four components:
          Win Rate (25 pts) · Profit Factor (35 pts) · Reward:Risk (25 pts) · Sample size (15 pts)
        """
        n = stats.get("total_trades", 0)
        if n == 0:
            return {
                "score": 0, "grade": "N/A", "label": "No Trades",
                "profit_factor": 0,
                "breakdown": {
                    "win_rate":      {"score": 0, "max": 25, "value": 0,   "label": "Win Rate"},
                    "profit_factor": {"score": 0, "max": 35, "value": 0,   "label": "Profit Factor"},
                    "reward_risk":   {"score": 0, "max": 25, "value": 0,   "label": "Avg Win / Avg Loss"},
                    "sample_size":   {"score": 0, "max": 15, "value": 0,   "label": "Trade Count"},
                },
            }

        wins     = stats.get("wins", 0)
        losses   = stats.get("losses", 0)
        win_rate = stats.get("win_rate_pct", 0)
        avg_win  = stats.get("avg_winner", 0)
        avg_loss = stats.get("avg_loser", 0)   # negative number

        # Component 1 — Win Rate (0–25)
        wr_score = win_rate / 100 * 25

        # Component 2 — Profit Factor (0–35): total_gains / total_losses
        total_gains  = avg_win  * wins  if wins   > 0 else 0
        total_losses = abs(avg_loss) * losses if losses > 0 else 0
        if total_losses == 0:
            pf = 10.0 if total_gains > 0 else 1.0
        else:
            pf = total_gains / total_losses
        pf_score = min(35.0, (min(pf, 3.0) / 3.0) * 35)

        # Component 3 — Reward:Risk (0–25): avg_winner / |avg_loser|
        if avg_loss != 0:
            rr = avg_win / abs(avg_loss)
        else:
            rr = avg_win if avg_win > 0 else 1.0
        rr_score = min(25.0, (min(rr, 3.0) / 3.0) * 25)

        # Component 4 — Sample size (0–15)
        if   n >= 30: ss_score = 15
        elif n >= 20: ss_score = 12
        elif n >= 10: ss_score = 8
        elif n >= 5:  ss_score = 5
        else:         ss_score = 2

        total = round(wr_score + pf_score + rr_score + ss_score)
        total = max(0, min(100, total))

        if   total >= 85: grade, label = "A", "Excellent"
        elif total >= 70: grade, label = "B", "Good"
        elif total >= 55: grade, label = "C", "Average"
        elif total >= 40: grade, label = "D", "Below Average"
        else:             grade, label = "F", "Poor"

        return {
            "score":          total,
            "grade":          grade,
            "label":          label,
            "profit_factor":  round(pf, 2),
            "breakdown": {
                "win_rate":      {"score": round(wr_score), "max": 25, "value": round(win_rate, 1), "label": "Win Rate"},
                "profit_factor": {"score": round(pf_score), "max": 35, "value": round(pf, 2),       "label": "Profit Factor"},
                "reward_risk":   {"score": round(rr_score), "max": 25, "value": round(rr, 2),        "label": "Avg Win / Avg Loss"},
                "sample_size":   {"score": ss_score,        "max": 15, "value": n,                  "label": "Trade Count"},
            },
        }

    def _compute_stats_from_rows(self, rows: list) -> dict:
        if not rows:
            return self._empty_stats()
        wins      = [r for r in rows if (r.get("pnl") or 0) > 0]
        losses    = [r for r in rows if (r.get("pnl") or 0) < 0]
        total_pnl = sum(r.get("pnl") or 0 for r in rows)
        win_rate  = len(wins) / len(rows) * 100 if rows else 0
        avg_win   = sum(r.get("pnl") or 0 for r in wins) / len(wins) if wins else 0
        avg_loss  = sum(r.get("pnl") or 0 for r in losses) / len(losses) if losses else 0
        return {
            "total_trades": len(rows),
            "wins":         len(wins),
            "losses":       len(losses),
            "win_rate_pct": round(win_rate, 1),
            "total_pnl":    round(total_pnl, 2),
            "avg_winner":   round(avg_win, 2),
            "avg_loser":    round(avg_loss, 2),
        }

    @staticmethod
    def _empty_stats() -> dict:
        return {
            "total_trades": 0, "wins": 0, "losses": 0,
            "win_rate_pct": 0, "total_pnl": 0,
            "avg_winner": 0, "avg_loser": 0,
        }
