"""
Priority-queued push-notification layer for the ORB strategy engine.

Sends Expo push notifications for all significant trading events:
skip, entry, exit (stop/TP1/TP2/EOD), 30-minute trade update,
capital-insufficient skip, and no-contract-found skip.

Notifications are dispatched through a single-worker priority queue so
they always arrive on-device in importance order regardless of which
engine events fire simultaneously. Priority tiers:

  0 — TRADE_EXIT   (HARD_STOP / TP1 / TP2 / EOD close — money moved)
  1 — TRADE_ENTRY  (order placed — position open)
  2 — OPERATIONAL  (stream failure / no contract / capital warning)
  3 — MARKET       (retest armed / 30-min timer update)
  4 — INFO         (session armed / skip / no trade / service start)

Within the same tier, notifications are delivered in chronological order
(FIFO). The worker thread is a daemon so it stops cleanly on shutdown.

Delivery tiers (0.8.09) — Kareem's hierarchy. The priority above only
orders on-device delivery; the tier drives retry and delivery-logging
policy, because some alerts must always land and others are just
informational:

  CRITICAL — buys, sells, losses, profit, confirmation prompts
             (trade entry, any trade-exit leg, confirm-entry prompt,
             trade-closed summary). Retried until delivered; every
             attempt is logged to notification_deliveries.
  GENERAL  — operational but not money-moving (session armed, gate
             watches, retest, no contract, blocked entries, stream
             failure, level/price alerts, capital, SL grace, timer,
             expiry, re-entry, position recovered). One retry.
  INFO     — best-effort (reviews, digests, theses, Muse changes,
             zone alerts, brief events, test pushes). Single attempt.
"""

import re
import time
import queue
import logging
import threading
import requests
from datetime import date as _date

logger = logging.getLogger(__name__)

# Priority tier constants — lower = delivered first
P_TRADE_EXIT   = 0
P_TRADE_ENTRY  = 1
P_OPERATIONAL  = 2
P_MARKET       = 3
P_INFO         = 4

# Delivery tiers (0.8.09) — see module docstring. Tier drives retry and
# delivery-logging policy; the P_* constants above drive on-device order.
TIER_CRITICAL = "critical"
TIER_GENERAL  = "general"
TIER_INFO     = "info"

# Max send attempts per tier (1 = single attempt, no retry).
TIER_MAX_ATTEMPTS = {TIER_CRITICAL: 3, TIER_GENERAL: 2, TIER_INFO: 1}
# Backoff (seconds) between attempts: attempt 1→2, then 2→3.
TIER_RETRY_BACKOFF_S = (2.0, 10.0)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

_MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]

def _fmt_volume(v: int) -> str:
    """1240000 → 1.24M, 52300 → 52.3K, 812 → 812."""
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(v)


def _fmt_contract(symbol: str) -> str:
    """
    Converts OCC symbol to human-readable label.
    "QQQ260611C00699000" → "QQQ $699C 0DTE"  (or "QQQ $699C Jun 11")
    """
    m = re.match(r'^([A-Z]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$', symbol)
    if not m:
        return symbol
    ticker, yy, mm, dd, opt, strike_raw = m.groups()
    year   = 2000 + int(yy)
    month  = int(mm)
    day    = int(dd)
    strike = int(strike_raw) / 1000
    strike_str = f"${strike:.0f}" if strike == int(strike) else f"${strike:.2f}".rstrip('0')

    today = _date.today()
    is_0dte = (year == today.year and month == today.month and day == today.day)
    if is_0dte:
        date_str = "0DTE"
    elif year != today.year:
        date_str = f"{_MONTHS[month-1]} {day}, {year}"
    else:
        date_str = f"{_MONTHS[month-1]} {day}"

    return f"{ticker} {strike_str}{opt} {date_str}"


def _account_tag(paper_mode: bool) -> str:
    return "PAPER" if paper_mode else "LIVE"


class StrategyNotifier:
    """
    Wraps Expo push delivery for ORB strategy events.
    Constructed with a live Supabase client so it shares the connection
    already held by TradeLogger.

    NOTE: All public methods are called synchronously from ORBEngine but
    dispatch HTTP requests on a daemon thread to avoid blocking.
    """

    def __init__(self, supabase_client):
        self._sb  = supabase_client

        # Priority queue: items are (priority, seq, (title, body, data)).
        # seq is a monotonically increasing counter that keeps same-priority
        # items in arrival order (PriorityQueue needs a fully orderable tuple).
        self._queue    = queue.PriorityQueue()
        self._seq      = 0
        self._seq_lock = threading.Lock()

        # Single daemon thread drains the queue so notifications are serialized
        # and arrive on-device in priority order.
        self._worker = threading.Thread(target=self._drain, daemon=True, name="notifier-drain")
        self._worker.start()

    # ── Public event methods ────────────────────────────────────────────────────
    def notify_position_recovered(self, ticker: str, contract_symbol: str, direction: str,
                                   qty: int, entry_premium: float, paper_mode: bool = True):
        """
        A restart happened while this position was open, and its exit
        management (stop-loss/TP monitoring) has just been reattached —
        added after a restart on 2026-07-13 silently dropped an open IWM put
        with no notification at all, leaving it unmonitored until the user
        noticed and closed it manually through Alpaca directly. This fires
        at P_TRADE_ENTRY priority specifically so it's impossible to miss —
        confirms the position is visible and protected again, not just that
        something recovered somewhere.
        """
        tag = _account_tag(paper_mode)
        readable = _fmt_contract(contract_symbol)
        self._dispatch(
            title=f"🔄 [{tag}] {readable} — position recovered",
            body=f"{direction} qty={qty} @ ${entry_premium:.2f} — stop-loss monitoring resumed after restart.",
            data={"screen": "position", "symbol": contract_symbol, "paper_mode": paper_mode},
            priority=P_TRADE_ENTRY,
            tier=TIER_GENERAL, event_type="position_recovered",
        )

    def notify_start(self, provider: str):
        """ORB service and strategy engine confirmed running."""
        self._dispatch(
            title="ORB Service + Engine started",
            body=f"Monitoring active via {provider.upper()} streaming.",
            data={"screen": "tradelog"},
            priority=P_INFO,
            tier=TIER_INFO, event_type="service_start",
        )

    def notify_session_armed(self, ticker: str, orh: float, orl: float, profile_key: str):
        """ORB calculated — engine is now watching for a breakout."""
        orb_range = round(orh - orl, 2)
        self._dispatch(
            title=f"{ticker} — Watching for breakout  [{profile_key}]",
            body=f"ORH ${orh:.2f}  ORL ${orl:.2f}  Range ${orb_range:.2f}",
            data={"screen": "strategy"},
            priority=P_INFO,
            tier=TIER_GENERAL, event_type="session_armed",
        )

    def notify_retest_watching(self, ticker: str, direction: str, level: float,
                                breakout_price: float, profile_key: str):
        """Fired when the Retester profile detects a breakout and arms the retest watch."""
        dir_emoji = "📈" if direction == "CALL" else "📉"
        level_label = "ORH" if direction == "CALL" else "ORL"
        self._dispatch(
            title=f"{dir_emoji} {ticker} Retest Watch Armed",
            body=(f"Breakout @ ${breakout_price:.2f} — waiting for {level_label} "
                  f"retest at ${level:.2f}"),
            data={"screen": "strategy", "type": "retest_watching", "ticker": ticker,
                  "profile": profile_key, "level": level},
            priority=P_MARKET,
            tier=TIER_GENERAL, event_type="retest_watching",
        )

    def notify_no_contract(self, ticker: str):
        """No suitable options contract was found for the breakout."""
        self._dispatch(
            title=f"{ticker} — No contract",
            body="No suitable contract found for this breakout. Skipping entry.",
            data={"screen": "tradelog"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="no_contract",
        )

    def notify_entry_blocked_technicals(self, ticker: str, strategy_label: str,
                                        direction: str, summary: str):
        """A strategy signal fired but its technicals gate didn't match (see
        ORBEngine._check_technicals_gate). The session stays armed."""
        self._dispatch(
            title=f"{ticker} {direction} blocked — technicals",
            body=f"{strategy_label}: {summary}",
            data={"screen": "strategy"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="entry_blocked_technicals",
        )

    def notify_after_loss_done(self, ticker: str, strategy_label: str,
                               net_pnl: float, paper_mode: bool):
        """After-loss done-for-day latch set (0.8.18): a trade fully
        closed net-negative, so no strategy in this book enters again
        today. GENERAL tier — it fires once per book per day, and the
        trade-closed push already carried the loss itself."""
        self._dispatch(
            title=f"{'Paper' if paper_mode else 'Live'} done for today — after-loss rule",
            body=(f"{strategy_label} {ticker} closed net ${net_pnl:,.0f}. "
                  "No new entries in this account for the rest of the session; "
                  "open positions keep their exits."),
            data={"screen": "strategy"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="after_loss_done",
        )

    def notify_gate_watch_started(self, ticker: str, strategy_label: str, direction: str,
                                  summary: str, expires_at, kind: str = "breakout"):
        """The technicals gate blocked a breakout/reversal and the strategy is
        now watching it (gate_watch.py) instead of dropping it."""
        if kind == "reversal":
            title = f"{ticker} {direction} reversal blocked — watching"
            body = (f"{strategy_label}: {summary}. Re-checking each minute until {expires_at:%-I:%M} ET "
                    f"(up to 30 min); enters if VWAP aligns while the reversal signal holds.")
        else:
            title = f"{ticker} {direction} blocked — watching"
            body = (f"{strategy_label}: {summary}. Re-checking each minute until "
                    f"{expires_at:%-I:%M} ET; enters if the gate passes.")
        self._dispatch(title=title, body=body, data={"screen": "strategy"}, priority=P_OPERATIONAL,
                       tier=TIER_GENERAL, event_type="gate_watch_started")

    def notify_gate_watch_confirmed(self, ticker: str, strategy_label: str, direction: str,
                                    score: str, confirm_first: bool, kind: str = "breakout"):
        title = (f"Watch confirmed — {ticker} {direction} reversal, VWAP aligned" if kind == "reversal"
                 else f"Watch confirmed — {ticker} {direction} gate now {score}")
        self._dispatch(
            title=title,
            body=(f"{strategy_label}: running the entry"
                  + (" — confirm-first, you'll be asked to approve." if confirm_first else ".")),
            data={"screen": "strategy"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="gate_watch_confirmed",
        )

    def notify_gate_watch_ended(self, ticker: str, strategy_label: str, direction: str, reason: str,
                                kind: str = "breakout"):
        self._dispatch(
            title=f"Watch expired — {ticker} {direction}{' reversal' if kind == 'reversal' else ''}",
            body=f"{strategy_label}: {reason}. No longer tracking this signal.",
            data={"screen": "strategy"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="gate_watch_ended",
        )

    def notify_insufficient_capital(self, ticker: str, required: float, available: float):
        """Buying power too low to enter even one contract."""
        self._dispatch(
            title=f"{ticker} — Insufficient capital",
            body=(
                f"Need ${required:,.0f} but only ${available:,.0f} available. "
                "No contracts entered."
            ),
            data={"screen": "tradelog"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="insufficient_capital",
        )

    def notify_entry(
        self,
        ticker: str,
        direction: str,
        contract: dict,
        qty: int,
        entry_premium: float,
        trade_id: str | None,
        profile_key: str,
        macro_event: bool = False,
        paper_mode: bool = True,
    ):
        """A market order was successfully submitted."""
        tag        = _account_tag(paper_mode)
        symbol     = contract.get("symbol", "")
        label      = _fmt_contract(symbol) if symbol else f"{ticker} option"
        cost       = entry_premium * qty * 100
        macro_warn = "  ⚠ Macro event today" if macro_event else ""

        self._dispatch(
            title=f"[{tag}] {label} entered  [{profile_key}]",
            body=f"@ ${entry_premium:.2f} × {qty} contracts  (${cost:,.0f} total){macro_warn}",
            data={
                "screen":      "position",
                "trade_id":    trade_id,
                "symbol":      symbol,
                "macro_event": macro_event,
                "paper_mode":  paper_mode,
            },
            priority=P_TRADE_ENTRY,
            tier=TIER_CRITICAL, event_type="trade_entry",
        )

    def notify_exit(
        self,
        ticker: str,
        contract_symbol: str,
        exit_reason: str,
        pnl: float,
        qty: int,
        profile_key: str,
        exit_premium: float | None = None,
        paper_mode: bool = True,
        strategy_id: str | None = None,
    ):
        """One or more contracts were closed (stop, TP1, TP2, EOD, etc.).

        exit_premium — the actual fill price. Added so a priced exit (TP1/TP2/
        manual sell now sample the bid and/or use a limit order rather than
        firing an instant market order — see ORBEngine._execute_priced_exit)
        can show the user what price it actually sold at, not just the P&L.

        strategy_id/qty/exit_premium/pnl in `data` (2026-08-11): this push is
        dispatched from a background queue independent of the HTTP response
        for whatever request triggered the exit (see _dispatch — a plain
        queue.put(), already enqueued before the route even builds its JSON
        response). A manual sell's REST response can be lost — dropped
        connection, app backgrounded mid-request — while this notification
        still lands, since it never depended on that response arriving.
        Structured `data` lets the client's notification-received listener
        resolve the mobile ticker tape's "Selling…" status to "Sold…" off
        THIS delivery instead of the fragile HTTP round-trip — see
        useNotifications.ts's foreground listener and useSellStatus's
        markSoldByStrategyId. strategy_id is the correlation key; the
        client's own SellStatus.id is generated locally and unknown here.
        """
        tag   = _account_tag(paper_mode)
        sign  = "+" if pnl >= 0 else ""
        emoji = "✅" if pnl >= 0 else "🛑"

        labels = {
            "HARD_STOP":          "Stopped out",
            "HARD_STOP_STOCK":    "Stopped out — stock hit your stop line",
            "TP1":                "TP1 hit — partial close",
            "TP_RUNG":            "TP line hit — partial close",
            "TP2":                "TP2 hit — partial close",
            "TP2_FULL_CLOSE":     "TP2 hit — full close",
            "RUNNER_TRAIL_STOP":  "Runner trailing stop",
            "EOD_CLOSE":          "EOD close",
            "EOD_HARD_CLOSE":     "EOD hard close",
            "BREAKEVEN_STOP":     "Breakeven stop hit",
            "LOW_VOLUME_EXIT":    "Low-volume exit",
            "TIME_STOP":          "Time stop — no progress to TP1",
            "RUNNER_INVALIDATION": "Runner exit — trend invalidated",
            "RUNNER_TP1_CLOCK":   "Runner exit — back at TP1 and trend lost VWAP",
            "RUNNER_ORIGINAL_STOP": "Runner stop — original stop held through its grace window",
            "RUNNER_FLOOR_STOP":  "Runner profit floor",
            "MANUAL_CLOSE":       "Manually closed",
            "MANUAL_EXIT":        "Manually sold",
            "FORCE_CLOSE":        "Force-closed",
        }
        label = labels.get(exit_reason, exit_reason)
        price_str = f" @ ${exit_premium:.2f}" if exit_premium is not None else ""

        readable = _fmt_contract(contract_symbol)
        self._dispatch(
            title=f"{emoji} [{tag}] {readable} — {label}  [{profile_key}]",
            body=f"{qty} contracts{price_str}  P&L: {sign}${pnl:,.2f}",
            data={
                "screen":       "tradelog",
                "symbol":       contract_symbol,
                "exit_reason":  exit_reason,
                "paper_mode":   paper_mode,
                "strategy_id":  strategy_id,
                "qty":          qty,
                "exit_premium": exit_premium,
                "pnl":          round(pnl, 2),
            },
            priority=P_TRADE_EXIT,
            tier=TIER_CRITICAL, event_type="trade_exit",
        )

    def notify_trade_closed(
        self,
        ticker: str,
        contract_symbol: str,
        total_pnl: float,
        leg_count: int,
        profile_key: str,
        paper_mode: bool = True,
        strategy_id: str | None = None,
        trade_id: str | None = None,
    ):
        """The final leg closed the trade — one CRITICAL summary with the
        trade total, in addition to that leg's own notify_exit. Added
        0.8.09 after the Dec 7 SPY 720P trade: the entry, TP1, CASCADE and
        first trail notifications were all dropped, so the only push Kareem
        saw was the final leg (+$10) while the trade had actually made
        +$116. A close summary means a single missed leg can never hide
        the trade total again."""
        tag   = _account_tag(paper_mode)
        sign  = "+" if total_pnl >= 0 else ""
        emoji = "✅" if total_pnl >= 0 else "🛑"
        leg_word = "leg" if leg_count == 1 else "legs"
        readable = _fmt_contract(contract_symbol)
        self._dispatch(
            title=f"{emoji} [{tag}] {readable} closed — total {sign}${total_pnl:,.2f} ({leg_count} {leg_word})  [{profile_key}]",
            body=f"Trade closed. Total P&L {sign}${total_pnl:,.2f} across {leg_count} exit {leg_word}.",
            data={
                "screen":      "tradelog",
                "symbol":      contract_symbol,
                "type":        "trade_closed",
                "paper_mode":  paper_mode,
                "strategy_id": strategy_id,
                "trade_id":    trade_id,
                "total_pnl":   round(total_pnl, 2),
                "leg_count":   leg_count,
            },
            priority=P_TRADE_EXIT,
            tier=TIER_CRITICAL, event_type="trade_closed",
        )

    def notify_sl_grace_started(
        self,
        ticker: str,
        contract_symbol: str,
        current_premium: float,
        hard_stop: float,
        grace_seconds: int,
        paper_mode: bool = True,
    ):
        """
        The premium just confirmed at/below the hard stop, but this profile
        (SL_5/SL_10 — or REVERSAL's bars-based grace) doesn't exit instantly:
        it's now waiting out a grace window before force-closing. This is the
        user's window to intervene manually (close it themselves, or just
        let it ride) if they disagree with the pending auto-exit — fires
        once per breach, not on every tick. See ORBEngine._process_tick.
        """
        tag = _account_tag(paper_mode)
        readable = _fmt_contract(contract_symbol)
        mins = grace_seconds // 60
        self._dispatch(
            title=f"⏱️ [{tag}] {readable} — SL breach, {mins}-min grace started",
            body=f"@ ${current_premium:.2f} (stop ${hard_stop:.2f}) — will sell at best price if still below in {mins} min.",
            data={
                "screen":      "position",
                "symbol":      contract_symbol,
                "type":        "sl_grace_started",
                "paper_mode":  paper_mode,
            },
            priority=P_TRADE_EXIT,
            tier=TIER_GENERAL, event_type="sl_grace_started",
        )

    def notify_timer_update(
        self,
        ticker: str,
        contract_symbol: str,
        current_pnl: float,
        entry_premium: float,
        current_premium: float,
        paper_mode: bool = True,
    ):
        """30-minute mark: P&L update while trade is live."""
        tag   = _account_tag(paper_mode)
        sign  = "+" if current_pnl >= 0 else ""
        arrow = "↑" if current_pnl >= 0 else "↓"
        chg   = current_premium - entry_premium

        readable = _fmt_contract(contract_symbol)
        self._dispatch(
            title=f"[{tag}] {readable} update (30 min)",
            body=(
                f"{arrow} ${current_premium:.2f}  "
                f"({sign}${chg:.2f}/contract)  "
                f"Total: {sign}${current_pnl:,.2f}"
            ),
            data={
                "screen": "position",
                "symbol": contract_symbol,
                "paper_mode": paper_mode,
            },
            priority=P_MARKET,
            tier=TIER_GENERAL, event_type="timer_update",
        )

    def notify_expiry_reminder(self, contract_symbol: str, days_to_expiry: int,
                                milestone: str, qty: int, direction: str,
                                paper_mode: bool = True):
        """
        Heads-up that an open (typically swing/LEAPS) position is approaching
        its own expiration — purely informational, no automatic action taken.
        Added after EOD auto-close was scoped to 0DTE-only (2026-07-17): the
        app no longer force-closes a multi-day hold, so this is the
        replacement safety net — a reminder, not a forced exit.
        """
        tag = _account_tag(paper_mode)
        milestone_label = {
            "week":     "expires this week",
            "two_day":  "expires in 2 days",
            "one_day":  "expires tomorrow",
        }.get(milestone, f"expires in {days_to_expiry}d")
        readable = _fmt_contract(contract_symbol)
        self._dispatch(
            title=f"⏳ [{tag}] {readable} — {milestone_label}",
            body=f"{direction} · {qty} contract(s) · {days_to_expiry} day(s) to expiration.",
            data={"screen": "position", "symbol": contract_symbol, "type": "expiry_reminder",
                  "paper_mode": paper_mode},
            priority=P_MARKET,
            tier=TIER_GENERAL, event_type="expiry_reminder",
        )

    def notify_stream_failed(self, ticker: str, contract_symbol: str):
        """Option stream could not be verified — trade skipped."""
        self._dispatch(
            title=f"{_fmt_contract(contract_symbol)} — Stream unavailable",
            body="Could not stream real-time quotes. Trade skipped to avoid blind entry.",
            data={"screen": "tradelog", "symbol": contract_symbol},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="stream_failed",
        )

    def notify_re_entry(
        self,
        ticker: str,
        direction: str,
        contract: dict,
        qty: int,
        entry_premium: float,
        profile_key: str,
        paper_mode: bool = True,
    ):
        """A second entry was taken after a partial exit (runner re-entered)."""
        tag     = _account_tag(paper_mode)
        symbol  = contract.get("symbol", "")
        label   = _fmt_contract(symbol) if symbol else f"{ticker} option"

        self._dispatch(
            title=f"[{tag}] {label} re-entered  [{profile_key}]",
            body=f"@ ${entry_premium:.2f} × {qty} contracts",
            data={
                "screen": "position",
                "symbol": contract.get("symbol"),
                "re_entry": True,
                "paper_mode": paper_mode,
            },
            priority=P_TRADE_ENTRY,
            tier=TIER_GENERAL, event_type="re_entry",
        )

    def notify_confirm_entry(
        self,
        ticker: str,
        direction: str,
        profile_key: str,
        confidence: float,
        contract: dict,
        pending_id: str,
        expires_in_min: int | None = None,
        paper_mode: bool = True,
        conflict_context: dict | None = None,
    ):
        """
        A breakout/reversal was confirmed and a contract was selected, but
        entry is paused for user approval instead of being submitted —
        either because the strategy has confirm_entry enabled, or because
        conflict_context is set (another engine already holds this same
        ticker+direction open — see ORBEngine._find_ticker_conflict).
        Tapping this opens the Dashboard, where every pending confirmation
        shows as its own card (Edit/Skip/Enter) — see dashboard.tsx and
        TickerTape's "Awaiting Trade Confirmation" banner, both of which
        already surface this independent of the tap (2026-07-29 redesign:
        this used to be a blocking full-screen modal that could stack two
        deep and lock up the UI).

        0.8.08: confirmations no longer expire on a timer, so
        expires_in_min is None and the push carries no expiry countdown.
        """
        tag    = _account_tag(paper_mode)
        symbol = contract.get("symbol", "")
        label  = _fmt_contract(symbol) if symbol else f"{ticker} option"
        expiry = f"  ·  expires in {expires_in_min} min" if expires_in_min is not None else ""
        if conflict_context:
            conflict_tag = _account_tag(conflict_context.get("paper_mode", True))
            title = f"[{tag}] {ticker} Already Open — Confirm?"
            body = (
                f"{label}  [{profile_key}]  ·  You already have an open "
                f"{conflict_context.get('profile', 'position')} {direction} on "
                f"{ticker} ({conflict_tag}){expiry}"
            )
        else:
            title = f"[{tag}] Confirm {ticker} Trade"
            body = (
                f"{label}  [{profile_key}]  ·  Confidence {confidence:.0f}/100{expiry}"
            )
        self._dispatch(
            title=title,
            body=body,
            data={
                "screen":     "dashboard",
                "type":       "confirm_entry",
                "pending_id": pending_id,
                "symbol":     symbol,
                "paper_mode": paper_mode,
            },
            priority=P_TRADE_ENTRY,
            tier=TIER_CRITICAL, event_type="confirm_entry",
        )

    def notify_level_confirmed(self, ticker: str, direction: str, level_low: float,
                                level_high: float, price: float, level_id: str,
                                zone_type: str = "trade", volume: int | None = None,
                                avg_volume: float | None = None, brief_trigger: bool = False):
        """
        A user-watched key level (self-identified or from a Discord flow
        call — see watched_price_levels / KeyLevelWatcher) just had a
        1-minute bar close through it. The push is the cross only — no
        contract suggestions (Kareem's call 2026-10-06); suggestions are
        still scored and stored on the row for the app's level UI.
        An investment zone reads as a long-term buy zone, not a trade setup.
        The body carries the close bar's volume (and × its recent average)
        whatever it was — there's no volume gate on a level cross.
        """
        side = "above" if direction == "bullish" else "below"
        level_label = (
            f"${level_low:.2f}" if level_low == level_high
            else f"${level_low:.2f}-${level_high:.2f}"
        )
        emoji = "📈" if direction == "bullish" else "📉"
        if zone_type == "investment":
            emoji, title = "💼", f"{ticker} in Investment Buy Zone"
        elif brief_trigger:
            title = f"{ticker} Brief Trigger Crossed"
        else:
            title = f"{ticker} Key Level Confirmed"
        body = f"Closed {side} {level_label} @ ${price:.2f}"
        if volume is not None:
            body += f" · 1m vol {_fmt_volume(volume)}"
            if avg_volume:
                body += f" ({volume / avg_volume:.1f}× avg)"
        self._dispatch(
            title=f"{emoji} {title}",
            body=body,
            data={
                "screen": "options",
                "type": "level_confirmed",
                "ticker": ticker,
                "level_id": level_id,
                "zone_type": zone_type,
            },
            priority=P_MARKET,
            tier=TIER_GENERAL, event_type="level_confirmed",
            pref_key="flow_signals",
        )

    def notify_contract_price_alert(self, ticker: str, contract_symbol: str,
                                     target_price: float, current_price: float,
                                     direction: str):
        """
        A user-set "notify me when THIS CONTRACT hits $X" alert (see
        PositionInfoModal's PRICE ALERT section / contract_alert_routes.py)
        just crossed its target — checked against the option's own live
        price, not the underlying ticker (that's watched_price_levels /
        KeyLevelWatcher's job instead).
        """
        emoji = "📈" if direction == "above" else "📉"
        label = _fmt_contract(contract_symbol)
        side = "above" if direction == "above" else "below"
        self._dispatch(
            title=f"{emoji} {label} — Price Alert",
            body=f"{ticker} contract now ${current_price:.2f}, {side} your ${target_price:.2f} alert.",
            data={
                "screen": "position",
                "type": "contract_price_alert",
                "symbol": contract_symbol,
                "ticker": ticker,
            },
            priority=P_MARKET,
            tier=TIER_GENERAL, event_type="contract_price_alert",
        )

    def notify_muse_change(self, title: str, body: str, user_id: str, data: dict | None = None):
        """
        Muse (the user's external AI assistant — see routes/muse.py) just
        created or removed something in the app: a level, a watchlist
        contract, a contract alert, or a note. Every Muse write sends one of
        these so nothing it does happens silently. Sent ONLY to `user_id`
        (MUSE_USER_ID — the owner of what Muse changed), never broadcast.
        Gated on the `muse_activity` preference (Notifications screen toggle).
        """
        self._dispatch(
            title=f"✨ Muse · {title}",
            body=body,
            data={"type": "muse_change", **(data or {})},
            priority=P_INFO,
            tier=TIER_INFO, event_type="muse_change",
            pref_key="muse_activity",
            user_ids=[user_id],
        )

    def notify_zone_alert(self, title: str, body: str, user_ids: list[str], data: dict | None = None,
                          interruption_level: str = "active"):
        """
        StructureTracker zone alert, already routed by AlertRouter (channel,
        throttle, digest — see services/notifications/alert_router.py). Sent
        only to `user_ids`, never broadcast. Gated on the `zone_alerts`
        preference. `interruption_level` "passive" = quiet: Notification
        Center + badge, no sound or vibration (iOS).
        """
        self._dispatch(
            title=title,
            body=body,
            data={"screen": "charts", **(data or {})},
            priority=P_MARKET,
            tier=TIER_INFO, event_type="zone_alert",
            pref_key="zone_alerts",
            user_ids=user_ids,
            interruption_level=interruption_level,
        )

    def notify_brief_event(self, title: str, body: str, user_ids: list[str],
                           data: dict | None = None, interruption_level: str = "active"):
        """
        Morning brief (services/brief/brief_service.py): the 9:00 brief, a
        changed top 4, a confirm-first play awaiting approval, and limit-order
        FILLED / CANCELLED results. Sent only to `user_ids`. Gated on the
        `morning_brief` preference.
        """
        self._dispatch(
            title=title,
            body=body,
            data={"screen": "brief", **(data or {})},
            priority=P_TRADE_ENTRY if interruption_level == "active" else P_MARKET,
            tier=TIER_INFO, event_type="brief_event",
            pref_key="morning_brief",
            user_ids=user_ids,
            interruption_level=interruption_level,
        )

    def notify_review_ready(self, review_date: str, trade_count: int, net_pnl: float,
                             paper_mode: bool = True):
        """Daily performance review finished generating and saving for ONE account.
        Used only for manual single-account regeneration — the scheduled path
        calls notify_review_ready_combined instead so only one push goes out
        per day covering both accounts."""
        pnl_emoji = "📈" if net_pnl >= 0 else "📉"
        label = "Paper" if paper_mode else "Live"
        self._dispatch(
            title=f"{pnl_emoji} {label} Daily Review ready — {review_date}",
            body=f"{trade_count} trade(s) · Net P&L {'+' if net_pnl >= 0 else '-'}${abs(net_pnl):,.2f}",
            data={"screen": "daily_review", "review_date": review_date, "paper_mode": paper_mode},
            priority=P_INFO,
            tier=TIER_INFO, event_type="review_ready",
        )

    def notify_review_ready_combined(self, review_date: str, total_trade_count: int,
                                      total_net_pnl: float):
        """
        Both accounts' daily reviews finished — one notification covering
        both, not one per account. See /strategy/review/generate.
        """
        pnl_emoji = "📈" if total_net_pnl >= 0 else "📉"
        self._dispatch(
            title=f"{pnl_emoji} Daily Review ready — {review_date}",
            body=f"{total_trade_count} trade(s) · Net P&L {'+' if total_net_pnl >= 0 else '-'}${abs(total_net_pnl):,.2f}",
            data={"screen": "daily_review", "review_date": review_date},
            priority=P_INFO,
            tier=TIER_INFO, event_type="review_ready_combined",
        )

    def notify_market_digest_ready(self, digest_date: str):
        """
        Pre-market Market Digest finished generating and saving — fires
        ~8:30 AM ET on trade days (see the pg_cron migration) so it's
        already on-device by the 9 AM read-by target. Tapping it opens the
        full-screen digest modal on Home — see NotificationNavigationService.
        """
        self._dispatch(
            title="☀️ Market Digest is ready!",
            body="News, watchlist, and portfolio performance — your morning recap is ready.",
            data={"screen": "market_digest", "digest_date": digest_date},
            priority=P_INFO,
            tier=TIER_INFO, event_type="market_digest_ready",
        )

    def notify_briefing_news(self, ticker: str, headline: str, score: int,
                             tier: str, user_id: str | None = None,
                             data: dict | None = None):
        """
        Briefing v2 pertinent news (0.8.16) — a scored story on a holding
        or Swap Watch candidate cleared the pertinence threshold. Tier is
        decided by services/briefing/routing.py: 9-10 CRITICAL (never
        gated, retried, delivery-logged), 7-8 GENERAL (toggleable).
        Tapping opens the Brief tab's News view.
        """
        self._dispatch(
            title=f"{ticker} · {score}/10",
            body=headline,
            data={"type": "briefing_news", "screen": "brief",
                  "section": "news", "ticker": ticker, "score": score,
                  **(data or {})},
            priority=P_OPERATIONAL if tier == TIER_CRITICAL else P_MARKET,
            tier=tier, event_type="briefing_news",
            user_ids=[user_id] if user_id else None,
        )

    def notify_briefing_daily(self, daily_date: str,
                              user_id: str | None = None):
        """Briefing v2 Daily published — INFO tier, like the old digest
        ready push. Tapping opens the Brief tab's Daily view."""
        self._dispatch(
            title="☀️ Your Book is ready",
            body="Holdings, Swap Watch, and what needs your attention.",
            data={"type": "briefing_daily", "screen": "brief",
                  "section": "daily", "daily_date": daily_date},
            priority=P_INFO,
            tier=TIER_INFO, event_type="briefing_daily_ready",
            user_ids=[user_id] if user_id else None,
        )

    def notify_goal_snapshot_failed(self, status: str, error: str | None,
                                    snapshot_date: str):
        """Road to $100K daily Robinhood snapshot failed or was refused
        (0.8.20). GENERAL tier: the card keeps the last dated balance, so
        nothing is wrong yet — but it would otherwise go stale silently."""
        reasons = {
            "fetch_failed": "Robinhood login/fetch failed",
            "read_failed": "couldn't read stored balances",
            "write_failed": "couldn't save the new balance",
        }
        self._dispatch(
            title="Road to $100K — Robinhood snapshot didn't update",
            body=(f"{snapshot_date}: {reasons.get(status, status)}. The card keeps "
                  f"the last dated balance. {(error or '')[:140]}").strip(),
            data={"type": "goal_snapshot_failed", "screen": "brief",
                  "section": "daily"},
            priority=P_OPERATIONAL,
            tier=TIER_GENERAL, event_type="goal_snapshot_failed",
        )

    def notify_thesis_ready(self, ticker: str, user_id: str):
        """
        Bandit published the investing thesis this user asked for (Invest
        tab → Generate Thesis; see services/thesis/thesis_queue.py). Only to
        the requester. Tapping opens the ticker sheet on the thesis.
        """
        self._dispatch(
            title=f"Your {ticker} thesis is ready",
            body="Bandit wrote it for you — tap to read.",
            data={"screen": "ticker_thesis", "ticker": ticker},
            priority=P_INFO,
            tier=TIER_INFO, event_type="thesis_ready",
            user_ids=[user_id],
        )

    def notify_test(self, title: str, body: str):
        """
        Free-form push with no domain fields — used only by the Profile >
        Simulator screen's "Send Test Push" action (see
        POST /strategy/debug/test-push) to verify a device actually receives
        pushes without needing a real or simulated trade first.
        """
        self._dispatch(title=title, body=body, priority=P_INFO,
                       tier=TIER_INFO, event_type="test_push")

    # ── Internal helpers ────────────────────────────────────────────────────────

    def _dispatch(self, title: str, body: str, data: dict | None = None,
                  priority: int = P_INFO, pref_key: str | None = None,
                  user_ids: list[str] | None = None, interruption_level: str | None = None,
                  tier: str = TIER_INFO, event_type: str = "generic"):
        """
        Enqueue a notification. The worker thread drains in (priority, seq) order,
        so lower priority values always arrive on-device first. Items at the same
        priority are delivered in the order they were enqueued (FIFO via seq).

        `pref_key`, if given, additionally gates delivery on
        `notification_preferences[pref_key]` (defaults to True for users who
        haven't set it) — on top of the always-checked global `enabled` flag.

        `user_ids`, if given, restricts delivery to those users' tokens —
        required for anything user-specific (Muse changes, per-ticker zone
        alerts). An empty list sends to nobody; None keeps the legacy
        broadcast to every enabled token (single-owner trading events).

        `tier` (0.8.09) drives retry and delivery-logging policy in
        `_send_all` — CRITICAL is retried and logged to
        notification_deliveries, GENERAL gets one retry, INFO is
        best-effort. `event_type` labels the row/log line (e.g.
        "trade_exit", "confirm_entry").
        """
        if user_ids is not None and not user_ids:
            return
        with self._seq_lock:
            seq = self._seq
            self._seq += 1
        self._queue.put((priority, seq, (title, body, data or {}, pref_key, user_ids, interruption_level, tier, event_type)))

    # Seconds to wait between consecutive notifications. Gives iOS enough time to
    # deliver each banner individually so none are silently collapsed by the system.
    INTER_NOTIFICATION_DELAY = 5

    def _drain(self):
        """
        Single worker thread. Blocks on the priority queue and sends each
        notification in order. Serialising through one thread guarantees delivery
        order — multiple concurrent daemon threads would race to Expo's API and
        arrive out of order.

        A 5-second sleep between sends lets iOS surface each banner individually
        so they don't all arrive in the same delivery batch.
        Trade-critical exits (priority 0) skip the delay so stops/TPs land immediately.
        """
        last_sent_priority = None
        while True:
            try:
                priority, seq, (title, body, data, pref_key, user_ids, interruption_level, tier, event_type) = self._queue.get()
                # Skip the inter-notification delay for trade exits — stops and TPs
                # are time-critical and should arrive as fast as possible.
                if last_sent_priority is not None and priority != P_TRADE_EXIT:
                    time.sleep(self.INTER_NOTIFICATION_DELAY)
                self._send_all(title, body, data, pref_key, user_ids, interruption_level, tier, event_type)
                last_sent_priority = priority
                self._queue.task_done()
            except Exception as e:
                logger.error("[StrategyNotifier] drain error: %s", e)

    def _send_all(self, title: str, body: str, data: dict, pref_key: str | None = None,
                  user_ids: list[str] | None = None, interruption_level: str | None = None,
                  tier: str = TIER_INFO, event_type: str = "generic"):
        """Send one notification to every enabled token, with tier-driven
        retries (0.8.09). Before this change a single failed Expo POST or a
        failed token fetch silently dropped the push — only a warning log,
        no retry, no delivery record — which is how the Dec 7 SPY 720P
        entry/TP1/CASCADE/first-trail pushes were lost while the final leg
        got through. CRITICAL now retries up to 3 attempts (2s, 10s
        backoff) and every attempt is recorded to notification_deliveries;
        GENERAL gets 1 retry; INFO is a single best-effort attempt. The
        token fetch is re-run on each attempt so a transient Supabase
        failure is retried too. A final give-up logs at ERROR, never
        silently."""
        max_attempts = TIER_MAX_ATTEMPTS.get(tier, 1)
        last_error: str | None = None
        # Tokens that already got this push on an earlier attempt: a retry
        # must only re-send to the ones that failed, or a multi-device user
        # gets the same trade alert 2-3 times whenever one device errors.
        delivered: set[str] = set()
        for attempt in range(1, max_attempts + 1):
            try:
                tokens = self._fetch_tokens(pref_key, user_ids, tier)
            except Exception as e:
                last_error = f"token fetch failed: {e}"
                logger.warning("[StrategyNotifier] %s attempt %d/%d (tier=%s): %s",
                               event_type, attempt, max_attempts, tier, last_error)
                self._record_delivery(event_type, tier, title, data, "failed", last_error, attempt)
                if attempt < max_attempts:
                    time.sleep(TIER_RETRY_BACKOFF_S[attempt - 1])
                continue
            if not tokens:
                # No eligible recipients — the user opted this tier out, or
                # no tokens are registered. Not a failure: no retry, no
                # failed-delivery record, no ERROR.
                logger.info("[StrategyNotifier] %s skipped (tier=%s): no eligible tokens",
                            event_type, tier)
                return
            all_tokens = tokens
            tokens = [t for t in all_tokens if t not in delivered]
            if not tokens:
                # Everyone eligible already has it (a retry's fresh token
                # fetch returned only already-delivered devices).
                self._record_delivery(event_type, tier, title, data, "sent", None, attempt)
                return
            message = {"title": title, "body": body, "data": data, "sound": "default"}
            if interruption_level:
                # iOS interruption level (Expo push field). "passive" lands in
                # Notification Center + badge without lighting the screen, so it
                # also goes out silent.
                message["interruptionLevel"] = interruption_level
                if interruption_level == "passive":
                    message.pop("sound")
            failures: list[str] = []
            for token in tokens:
                try:
                    resp = requests.post(
                        EXPO_PUSH_URL,
                        json={"to": token, **message},
                        headers={
                            "Accept":          "application/json",
                            "Accept-Encoding": "gzip, deflate",
                            "Content-Type":    "application/json",
                        },
                        timeout=8,
                    )
                    if resp.status_code != 200:
                        failures.append(f"{token[:12]}… → {resp.status_code}: {resp.text[:120]}")
                    else:
                        delivered.add(token)
                except Exception as e:
                    failures.append(f"{token[:12]}… → {e}")
            if not failures:
                logger.info("[StrategyNotifier] %s sent (tier=%s, attempt %d/%d, tokens=%d): %s",
                            event_type, tier, attempt, max_attempts, len(tokens), title)
                self._record_delivery(event_type, tier, title, data, "sent", None, attempt)
                return
            last_error = "; ".join(failures)
            logger.warning("[StrategyNotifier] %s attempt %d/%d (tier=%s) failed: %s",
                           event_type, attempt, max_attempts, tier, last_error)
            self._record_delivery(event_type, tier, title, data, "failed", last_error, attempt)
            if attempt < max_attempts:
                time.sleep(TIER_RETRY_BACKOFF_S[attempt - 1])
        logger.error("[StrategyNotifier] %s FAILED after %d attempt(s) (tier=%s): %s — %s",
                     event_type, max_attempts, tier, title, last_error)

    def _record_delivery(self, event_type: str, tier: str, title: str, data: dict,
                         status: str, error: str | None, attempts: int):
        """Best-effort delivery-attempt log for CRITICAL notifications
        (0.8.09) — one row per attempt, so a dropped trade push is
        diagnosable from data instead of inference. Never raises: a
        missing/unapplied notification_deliveries table (the migration
        needs applying in Supabase) must never break delivery itself —
        the insert sits outside the send path. GENERAL/INFO attempts are
        log lines only, to keep the table focused on money-moving events."""
        if tier != TIER_CRITICAL:
            return
        try:
            row = {
                "event_type":  event_type,
                "tier":        tier,
                "title":       title,
                "trade_id":    (data or {}).get("trade_id"),
                "strategy_id": (data or {}).get("strategy_id"),
                "status":      status,
                "error":       error,
                "attempts":    attempts,
            }
            self._sb.table("notification_deliveries").insert(row).execute()
        except Exception as e:
            logger.warning("[StrategyNotifier] delivery log insert failed (non-fatal): %s", e)

    def _fetch_tokens(self, pref_key: str | None = None,
                      user_ids: list[str] | None = None,
                      tier: str = TIER_INFO) -> list[str]:
        """Return enabled Expo push tokens from user_profiles — every user's,
        or only `user_ids`' when given. `pref_key`, if given, additionally
        requires notification_preferences[pref_key] to be truthy (defaults to
        True — an unset key doesn't opt a user out).

        Tier gate (0.8.09): GENERAL notifications require
        notification_preferences["general"] (defaults True) and INFO
        requires notification_preferences["info"] (defaults True) — the
        user can turn those tiers off in the app's notification settings.
        CRITICAL is NEVER gated: it is sent regardless of any preference,
        even if a "critical": false value were somehow present — buys,
        sells, stops, profit and confirmation prompts must always land."""
        if user_ids is not None and not user_ids:
            return []
        q = (
            self._sb.table("user_profiles")
            .select("expo_push_token, notification_preferences")
            .neq("expo_push_token", "null")
            .neq("expo_push_token", "")
        )
        if user_ids is not None:
            q = q.in_("id", list(user_ids))
        res = q.execute()
        tokens = []
        for row in (res.data or []):
            prefs = row.get("notification_preferences") or {}
            if not prefs.get("enabled", True):
                continue
            if pref_key and not prefs.get(pref_key, True):
                continue
            if tier != TIER_CRITICAL and not prefs.get(tier, True):
                continue
            tok = row.get("expo_push_token")
            if tok:
                tokens.append(tok)
        return tokens
