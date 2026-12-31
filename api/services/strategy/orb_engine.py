"""
Profile-aware ORB trading engine.

Config is loaded from Supabase at startup and hot-reloaded when the frontend
POSTs to /strategy/config. Paper vs live trading is set by paper_mode in config.
"""

import os
import time
import uuid as _uuid
import logging
import threading
import concurrent.futures
import pytz
from datetime import datetime, timedelta
from typing import Optional

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.data.historical import OptionHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from services.strategy.profiles import get_profile, grace_fields_for_minutes
from services.strategy.contract_selector import select_contract
from services.strategy.exit_manager import ExitManager, compute_exit_levels
from services.strategy.sentiment import SentimentFilter
from services.strategy.trade_logger import TradeLogger
from services.strategy.notifier import StrategyNotifier
from services.strategy.debug_log import DebugLogBuffer
from services.strategy.limit_order_tracker import LimitOrderTracker, MAX_RUNGS as LADDER_MAX_RUNGS
from services.utils.orb_data_hub import get_orb_data_hub, OrbBar
from services.strategy.gate_watch import GateWatchMixin
from services.strategy import account_risk
from services.utils.black_scholes import estimated_delta as _bs_estimated_delta

logger = logging.getLogger(__name__)
ET = pytz.timezone("America/New_York")

# Technicals gate runs on its own small pool so ORBEngine._check_technicals_gate
# can cap how long an entry (evaluated under _tick_lock) waits on market data.
TECHNICALS_GATE_TIMEOUT_S = 4.0

# /ws/strategy/<id>/live fan-out: at most one price message per kind per
# this interval (trailing edge — the latest price after a burst is always
# delivered), and identical payloads are skipped. Option quotes arrive
# dozens/sec on 0DTE; forwarding each one strobed the app's P&L and pegged
# the phone (polling audit 2026-10-07, A3). Exit logic still sees every tick.
LIVE_PUSH_MIN_INTERVAL_S = 1 / 3
# Chart trade overlay: live delta cache lifetime (Kareem 2026-11-02:
# every 5 minutes, or immediately on a state change). Display only —
# exits never read it.
OVERLAY_DELTA_REFRESH_S = 300  # Kareem 2026-11-02: delta changes minimally;
# 5 minutes is enough for an idea of TP, no 15-second refresh.
# While NO fresh real delta has landed (entry chain carried no greeks and
# every snapshot/chain refresh misses — 2026-12-14: lines gone all trade),
# retry greeks on this shorter cadence instead; the chart draws from an
# estimated delta meanwhile (source "estimated", display only).
OVERLAY_DELTA_RETRY_S = 30
# A real delta older than this is stale (mirrors mobile DELTA_STALE_S in
# exitConversion.ts: 300s refresh + 30s grace) — past it the estimated
# delta takes over so the lines keep drawing, labelled ≈.
OVERLAY_DELTA_STALE_S = 330
# Sources that are real greeks. Anything else (None, "estimated") means
# the retry cadence applies and the estimate may stand in FOR DISPLAY.
# The distinction is load-bearing (2026-12-14 review): an estimated delta
# may place ≈-labelled chart lines, but it must never convert a stock
# price into an executable premium target. Conversion is real-only.
OVERLAY_DELTA_REAL_SOURCES = frozenset({"entry", "snapshot", "chain", "chain-full"})


def overlay_delta_conversion_eligible(source, age_s) -> bool:
    """Whether a delta may convert stock <-> premium for a saved exit.

    Display delta may be estimated; conversion delta may not. Only fresh
    real greeks (entry/snapshot/chain) are eligible.
    """
    return (source in OVERLAY_DELTA_REAL_SOURCES
            and isinstance(age_s, (int, float)) and age_s <= OVERLAY_DELTA_STALE_S)

# Stream-dead exit-evaluation fast path (2026-10-11): when the option stream
# stops delivering ticks for a held contract, the 1-minute bar cadence is too
# slow for 0DTE exits (2026-10-09 AAPL: SL/TP never fired because the stream
# never ticked). While a position is open with armed exits and no tick has
# arrived for STREAM_DEAD_AFTER_S, poll the REST quote every STREAM_DEAD_POLL_S
# and feed it through the normal tick path (serialized by _tick_lock, same as
# bars and stream ticks). The REST quote is the same rung the manual-exit path
# uses — proven to work for the contract on 2026-10-09.
STREAM_DEAD_AFTER_S = 30
STREAM_DEAD_POLL_S  = 12
_GATE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="tech-gate")

# Every constructed ORBEngine self-registers here (see _apply_config), keyed
# by strategy_id — lets any engine cheaply check what every OTHER engine
# (any profile, saved or ad-hoc "immediate" trade, paper or live) currently
# holds open, without a DB round trip or importing the routes-side registries
# (which would create a circular import). Used by _find_ticker_conflict.
#
# _live_engines_lock guards mutation vs. the snapshot in _find_ticker_conflict:
# list(dict.items()) is NOT safe against a concurrent same-size-changing
# mutation from another thread (can raise "dictionary changed size during
# iteration") — a new engine registering (config created/reloaded) while
# another engine's tick thread is mid-conflict-check is a real scenario here,
# not a hypothetical one.
_live_engines: dict[str, "ORBEngine"] = {}
_live_engines_lock = threading.Lock()

# Opening-range window is fixed at 09:30–09:45 ET to stay consistent with
# OrbService, which computes the ORB over the same 15-minute window.
ORB_WINDOW_MINUTES = 15

STRATEGY_DEFAULTS = {
    "ticker":                  "IWM",
    "paper_mode":              True,
    "active":                  True,
    "profile":                 "THUNDER_CAT",
    "trade_days":              [0, 2, 4],
    "strategy_name":           "",
    "capital_limit":           None,
    "bypass_breakout_window":  False,
    "custom_thresholds":       None,
    "exit_overrides":          None,
    "budget_otm_mode":         False,
    "otm_fib_level":           "1.0",
    "debug_mode":              False,
    "smart_contracts":         False,
    "confirm_entry":           False,  # True = pause for user approval before every auto entry
    # Per-strategy technicals gate — {"enabled": bool, "required": [factor, ...],
    # "mode"?: daily|intraday|and|composite, "watch"?: bool} with factors from
    # entry_check_service.GATE_FACTORS. Every required factor must match or
    # the signal is blocked; watch=True keeps a blocked breakout as a pending
    # watch (gate_watch.py). None = no gate.
    "technicals_gate":         None,
    "paused_by_kill_switch":   False,  # True = this config was auto-paused by the bulk
                                        # pause-all switch (not a manual per-strategy pause) —
                                        # see POST /strategy/configs/pause-all. Lets "resume"
                                        # reactivate only what the switch itself paused.
    "id":                      None,
}

# 0.8.08: pending trade confirmations no longer expire on a timer
# (Kareem: "remove the time out when awaiting confirmation"). A
# confirmation now waits until the user approves/skips, the price
# rejects back into ORB range, or the session ends. expires_at is a
# far-future sentinel — the orb_pending_confirmations.expires_at
# column is NOT NULL, so None can't be written without a migration;
# the sentinel keeps the insert and the bulk-expire sweep working
# unchanged while never firing. (A follow-up migration could drop
# the NOT NULL, but it is not required for this change.)
PENDING_CONFIRMATION_NO_EXPIRY = datetime(2999, 1, 1, tzinfo=ET)


def _pending_expired(pc: dict) -> bool:
    """True when a pending confirmation's expiry has passed. The 0.8.08
    far-future sentinel — or a missing/None expires_at — never expires."""
    expires_at = pc.get("expires_at")
    if not expires_at:
        return False
    try:
        return datetime.now(ET) > datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return False

VIX_MIN = 13.0
MIN_ORB_RANGE_PCT = 0.0005

EOD_CLOSE_TIMES = {
    # ETF options (SPY, IWM, QQQ) stop trading at 4:00 PM ET.
    # 15:58 gives a 2-minute window to route and fill the EOD market order before close.
    "SPY": "15:58",
    "QQQ": "15:58",
    "IWM": "15:58",
}
# NOTE: The EOD close fires inside evaluate() which only runs when a price tick
# arrives. If the option stream goes quiet near 15:58 (thin late-day liquidity,
# dropped WebSocket), the flatten may not fire. A scheduled hard-flatten job
# at 15:58 independent of the tick loop is the correct long-term fix (TODO).

# ── Priced exits (TP1/TP2/manual sell) ──────────────────────────────────────
# These reasons get a few seconds' patience for a better fill instead of an
# instant market order — unlike a hard stop or EOD flatten, nothing is racing
# against an adverse move, so it's worth trying. Options can move $0.05-$0.10
# in seconds even on a liquid underlying, so a plain market sell on a TP hit
# or a manual exit can leave real money on the table.
# TIME_STOP is deliberately NOT here: it must close the whole position, and a
# priced exit can't sell contracts reserved by resting ladder sells. The
# protective path cancels the ladder first, then sells everything.
# TP_RUNG (a chart / Edit-card TP line) is a take-profit like TP1/TP2.
PRICE_SEEKING_REASONS = frozenset({"TP1", "TP2", "TP2_FULL_CLOSE", "TP_RUNG", "MANUAL_EXIT"})
PRICE_SEEK_SAMPLE_WINDOW_SEC = 3.0   # total time spent sampling the bid
PRICE_SEEK_MIN_SAMPLES       = 4     # bid samples taken across that window
PRICE_SEEK_TOTAL_BUDGET_SEC  = 10.0  # ceiling on how long we'll wait for a fill
                                      # before cancelling and market-selling the rest


def composite_total_from_gate(gate_snapshot: dict | None,
                              direction: str) -> int | None:
    """Gate composite total for the expected-move tier (0.8.06, fixed 0.8.17).

    evaluate_composite_gate stores ONE compute_composite result under
    gate["composite"] — flat: {"direction": "PUT", "total": 12, ...}.
    The original read expected it nested by direction
    ({"PUT": {"total": 12}}), so composite_total was ALWAYS None and the
    selector always picked MEDIUM — LARGE/SMALL never fired (CodeRabbit
    F2 on PR #128; live evidence Dec 15, 2026: composite +12, $1.73
    extension, still MEDIUM contract params). Read the flat total;
    keep the nested shape as a defensive fallback. Missing composite
    (MUSE / no gate) stays None → MEDIUM, unchanged behavior.
    """
    comp = (gate_snapshot or {}).get("composite") or {}
    total = comp.get("total")
    if total is None:
        side = comp.get(direction)
        if isinstance(side, dict):
            total = side.get("total")
    return total


class ORBEngine(GateWatchMixin):
    def __init__(self, config: dict = None, stream_manager=None, hub=None):
        self.config = config or STRATEGY_DEFAULTS.copy()
        self._stream_manager_ref = stream_manager
        # ORB data hub — bars + ORB status are pushed here by OrbService.
        self._hub = hub or get_orb_data_hub()
        self._subscribed_ticker = None        # ticker currently subscribed on the hub
        self._subscription_type = None        # "breakout" | "reversal" — tracks active channel
        # Serializes on_price_tick across its callers (hub bar thread, option-stream
        # thread, hub breakout thread) so concurrent callers can't interleave a
        # double entry.
        self._tick_lock = threading.Lock()
        # Debug log: emits only while debug_enabled (set from config in _apply_config).
        self.debug_enabled = False
        self.debug = DebugLogBuffer(lambda: self.debug_enabled)
        self._apply_config()
        self._reset_session_state()
        # Stream-dead fast-path monitor: daemon thread, sleeps between checks,
        # only acts while a position is open with a dead stream (see
        # _stream_dead_poll_loop). Started per engine; negligible when idle.
        self._stream_dead_poll_active = False
        # Limit sell ladder: resting DAY limit sells for the open position
        # (see limit_order_tracker.py). Fills arrive via Alpaca trade_updates
        # (C1) with the tracker's own poll as the fallback.
        self.limit_orders = LimitOrderTracker(self)
        try:
            from services.alpaca.trade_events import get_trade_event_hub
            get_trade_event_hub().subscribe(self.limit_orders.on_trade_event)
        except Exception as _e:
            logger.debug("[ORBEngine] limit-order trade-event subscribe failed: %s", _e)
        threading.Thread(target=self._stream_dead_poll_loop,
                         daemon=True,
                         name=f"StreamDeadPoll-{self.ticker}").start()

    def _apply_config(self):
        self.ticker         = self.config["ticker"]
        self.paper          = self.config.get("paper_mode", True)
        self.profile_key    = self.config.get("profile", "THUNDER_CAT")
        self.trade_days     = set(self.config.get("trade_days", [0, 2, 4]))
        self.strategy_id             = self.config.get("id")
        self.strategy_name           = self.config.get("strategy_name", "")
        # Explicit paper/live pairing — see _find_ticker_conflict and the
        # 2026-07-28 strategy_configs migration.
        self.paired_strategy_id      = self.config.get("paired_strategy_id")
        self.capital_limit           = self.config.get("capital_limit")
        self.bypass_breakout_window  = self.config.get("bypass_breakout_window", False)
        self.budget_otm_mode         = self.config.get("budget_otm_mode", False)
        self.otm_fib_level           = self.config.get("otm_fib_level", "1.0")
        self.smart_contracts         = self.config.get("smart_contracts", False)
        self.debug_enabled           = self.config.get("debug_mode", False)
        self.confirm_entry           = self.config.get("confirm_entry", False)
        custom_thresholds            = self.config.get("custom_thresholds")
        exit_overrides               = self.config.get("exit_overrides")
        self.stream_manager          = getattr(self, "_stream_manager_ref", None)

        # Merge exit_overrides (sparse consol_exit/volume_exit patch channel) with
        # custom_thresholds (per-instance overrides of any field on the base
        # profile — qty_contracts, tp1_mult, max_loss_pct, etc.) on top of the
        # named profile's archetype defaults. custom_thresholds wins on overlap.
        # Applies to every profile, not just CUSTOM — get_profile() only accepts
        # keys that already exist on the base profile, so this can't inject
        # unknown fields.
        overrides = {**(exit_overrides or {}), **(custom_thresholds or {})}
        # Stop-timer shorthand from the Edit Strategy modal (2026-11-10):
        # exit_overrides carries sl_grace_minutes (null = Hard Stop, 5/10/15 =
        # timer). Translate it here — before get_profile, which would warn
        # and drop the unknown key — using the same shared translation as
        # the confirm-entry path and PATCH /exits, so the modal only ever
        # sends one number and the mapping can never drift.
        if overrides and "sl_grace_minutes" in overrides:
            try:
                raw = overrides.pop("sl_grace_minutes")
                overrides.update(grace_fields_for_minutes(
                    int(raw) if raw is not None else None))
            except (TypeError, ValueError) as e:
                logger.warning("[ORBEngine] sl_grace_minutes override ignored (%s)", e)
        self.profile = get_profile(self.profile_key, overrides or None)

        trade_key    = os.getenv("ALPACA_PAPER_API_KEY" if self.paper else "ALPACA_LIVE_API_KEY")
        trade_secret = os.getenv("ALPACA_PAPER_SECRET_KEY" if self.paper else "ALPACA_LIVE_SECRET_KEY")
        data_key     = os.getenv("ALPACA_LIVE_API_KEY")
        data_secret  = os.getenv("ALPACA_LIVE_SECRET_KEY")

        self.trading_client = TradingClient(trade_key, trade_secret, paper=self.paper)
        self.option_client  = OptionHistoricalDataClient(data_key, data_secret)
        self.stock_client   = StockHistoricalDataClient(data_key, data_secret)

        self.sentiment  = SentimentFilter()
        self.logger     = TradeLogger()
        self.notifier   = StrategyNotifier(self.logger.client)

        # Subscribe to the hub bar feed for this ticker (re-subscribe on ticker or
        # profile-type change). REVERSAL-profile engines listen on the reversal
        # channel; all others listen on the regular breakout channel.
        is_reversal_profile = self.profile_key in ("REVERSAL", "MUSE_REVERSAL")
        new_sub_type = "reversal" if is_reversal_profile else "breakout"
        if self._subscribed_ticker != self.ticker or self._subscription_type != new_sub_type:
            if self._subscribed_ticker is not None:
                self._hub.unsubscribe(self._subscribed_ticker, self.on_bar)
                self._hub.unsubscribe(self._subscribed_ticker, self._on_retest_event)
                if self._subscription_type == "reversal":
                    self._hub.unsubscribe(self._subscribed_ticker, self.on_reversal_confirmed)
                    self._hub.unsubscribe(self._subscribed_ticker, self._on_reversal_status)
                else:
                    self._hub.unsubscribe(self._subscribed_ticker, self.on_breakout_confirmed)
            self._hub.subscribe_bar(self.ticker, self.on_bar)
            self._hub.subscribe_retest_events(self.ticker, self._on_retest_event)
            if is_reversal_profile:
                self._hub.subscribe_reversal(self.ticker, self.on_reversal_confirmed)
                self._hub.subscribe_reversal_status(self.ticker, self._on_reversal_status)
            else:
                self._hub.subscribe_breakout(self.ticker, self.on_breakout_confirmed)
            self._subscribed_ticker = self.ticker
            self._subscription_type = new_sub_type

        # Register this ticker's retest-attempt tolerance with the hub — the
        # breakout-confirmation state machine (orb_service.py) reads this
        # instead of a single hardcoded value shared by every ticker/profile,
        # so a patient profile (e.g. Trend Rider) can tolerate more pre-
        # breakout chop than a scalping profile on the same ticker would want
        # (2026-07-20: a clean IWM bearish break never confirmed because the
        # ticker-wide cap of 1 had already been exhausted by earlier chop).
        self._hub.set_max_retest_attempts(
            self.ticker, self.profile.get("max_retest_attempts", 1),
        )

        # Tag every persisted debug row with this engine's identity.
        self.debug.set_context(strategy_id=self.strategy_id, ticker=self.ticker,
                               strategy_name=self.strategy_name)

        logger.info("[ORBEngine] Config applied — profile=%s ticker=%s paper=%s days=%s",
                    self.profile_key, self.ticker, self.paper, self.trade_days)
        self.debug.emit("INFO", f"Config applied — {self.ticker} {self.profile_key} "
                                f"paper={self.paper} days={sorted(self.trade_days)}")

        # Self-register (or re-register, on a hot config reload) in the
        # cross-engine lookup used by _find_ticker_conflict. Keyed by
        # strategy_id — saved strategies get a real Supabase uuid;
        # "immediate"/ad-hoc engines (_get_or_create_immediate_engine) get a
        # synthetic f"immediate-{ticker}-{paper|live}" id, so both register
        # here and both count as possible conflict sources/targets.
        if self.strategy_id:
            with _live_engines_lock:
                _live_engines[self.strategy_id] = self

    def reload_config(self, new_config: dict):
        self.config.update(new_config)
        self._apply_config()

    def _reset_session_state(self):
        self.orh              = None
        self.orl              = None
        self.orb_range        = None
        self.fib_levels       = {}
        self.position         = None
        self.contract_symbol  = None
        self.exit_manager     = None
        self.trade_taken           = False
        self._trade_was_taken_today = False  # stays True all day once any entry executes
        self.session_date          = None
        self.session_skipped       = False
        self.skip_reason           = None
        self.active_trade_id  = None
        self.trade_entry_time        = None   # used by 30-min timer notification
        self.timer_notified          = False  # ensures the 30-min update fires only once
        self.macro_today             = False  # True when a high-impact macro event is scheduled today
        self._current_option_price   = None   # latest mid-price from WebSocket stream
        self._last_stream_tick_ts    = None   # monotonic() of last _on_stream_quote
        # Set once _get_option_price() genuinely has nothing (stream, REST
        # quote, AND position-mark fallback all empty) — lets _process_tick
        # log that ONCE per occurrence instead of once per tick for as long
        # as it persists (bar cadence would otherwise flood the debug log).
        self._option_price_unavailable_logged = False
        self._last_underlying_price  = None   # latest underlying price from periodic poll
        self.session_vwap            = None   # intraday VWAP computed at ORB calc time
        self.vix                     = None   # VIX at session open, set in calculate_orb
        # Retest-entry state (used when profile entry_mode == "RETEST")
        self._awaiting_retest      = False
        self._retest_direction     = None
        self._retest_level         = None   # ORH for CALL, ORL for PUT
        self._retest_max_dist      = 0.0    # max extension past level (confirms real breakout)
        self._retest_trigger_price = None
        self._retest_deadline      = None
        # Number of times the watch has been re-armed after an invalidation (not
        # a timeout — timeout is a hard bound and always ends the watch). Capped
        # at profile["max_retest_attempts"] before falling back to _cancel_retest.
        self._retest_attempt       = 0
        # True once price has extended past MIN_EXT_PCT in the current cycle —
        # gates invalidation so the same adverse move can't burn multiple retries.
        self._retest_invalidation_eligible = False
        # Bar-close confirmation pending (used when profile bar_close_confirm == True).
        # After the 3-minute OrbService confirmation fires, entry is deferred until a
        # 1-minute bar CLOSES above ORH (CALL) or below ORL (PUT).  A single tick or
        # wick above the level cannot trigger entry — the bar body must close outside.
        # A failed bar re-arms (up to profile["max_retest_attempts"]) instead of
        # giving up outright — same reasoning as the ORH/ORL retest cap.
        self._bar_confirm_pending   = False
        self._bar_confirm_direction = None   # "CALL" | "PUT"
        self._bar_confirm_price     = None   # underlying price at the time of the signal
        self._bar_confirm_attempt   = 0      # failed bar-closes so far, capped by max_retest_attempts
        self._bar_confirm_extension = None   # best price reached (correct side) since pending started
        # confirm_entry gate: set while a candidate trade is awaiting user
        # approval via the app (see _pause_for_confirmation / approve_pending_entry
        # / skip_pending_entry). None when no confirmation is outstanding.
        self._pending_confirmation: Optional[dict] = None
        self._pending_last_price:   Optional[float] = None
        # Blocked-breakout watch (gate_watch.py) — re-checks the technicals
        # gate on each 1-min close and enters the first time it passes.
        self._gate_watch:           Optional[dict] = None
        self._gate_watch_inflight:  bool = False
        # Confirm-first auto-enter (2026-11-12): a MODERATE pending confirmation
        # is re-checked on each 1-min close, and an unanswered expiry re-arms
        # the watch instead of discarding the setup. _pending_recheck_inflight
        # mirrors _gate_watch_inflight (one gate evaluation at a time);
        # _auto_enter_streak counts consecutive STRONG closes with price beyond
        # the breakout level, shared by both paths so the 2-close confirmation
        # survives the expiry → re-arm handoff.
        self._pending_recheck_inflight: bool = False
        self._auto_enter_streak = {"direction": None, "count": 0}
        # Bar-generation counters for the auto-enter workers: each bar close
        # the hooks process advances the generation, so a worker still
        # evaluating an older close can tell its result is stale and discard
        # it instead of counting a non-consecutive STRONG close (a skipped
        # close resets the streak, and a stale result must not rebuild it).
        self._pending_recheck_generation: int = 0
        self._gate_watch_generation: int = 0
        # MUSE_REVERSAL state (spec §10) — armed by a scorer fire, entered
        # only after the 3-bar VWAP hold + intraday technicals >= 5.
        self._muse_armed:           bool = False
        self._muse_direction:       Optional[str] = None
        self._muse_hold_tracker:    None = None
        self._muse_reclaim_tracker: None = None
        self._muse_reclaim_pending: bool = False
        # Fan-out queues for /ws/strategy/<id>/live WebSocket clients
        self._live_clients: list     = []
        self._live_clients_lock      = __import__("threading").Lock()
        # Throttle state per message kind — see _publish_live.
        self._live_push: dict        = {}
        self._live_push_lock         = threading.Lock()
        # Async manual-sell outcomes by sell_id (start_manual_exit, B2).
        self._manual_exits: dict     = {}
        self._manual_exits_lock      = threading.Lock()
        # Bumped whenever the tracked position closes; _send_live drops a
        # payload built before the bump so a stale update can never land
        # after `position_closed`.
        self._position_gen           = 0
        # ── Session-level risk management ─────────────────────────────────────────
        # Cumulative realized P&L for this trading day across all trades.
        self._session_realized_pnl:   float = 0.0
        # Set to True when daily_loss_limit is breached — blocks all further entries.
        self._session_halted:         bool  = False
        # Tracks the last losing exit per direction so re-entry cooldowns can fire.
        # Key: "CALL" | "PUT" — Value: {"time": datetime, "pnl": float}
        self._last_loss_by_direction: dict  = {}
        # Accumulates P&L across partial exits for the current open trade.
        self._active_trade_pnl:       float = 0.0
        # Counts exit legs for the current open trade — feeds the
        # trade-closed summary notification (0.8.09). Reset per trade
        # alongside _active_trade_pnl.
        self._active_trade_legs:      int = 0
        # Chart trade overlay (display only — never read by exit logic):
        # banked P&L of the open trade's exited legs (restored from the row on
        # restart, unlike _active_trade_pnl), its underlying at entry, and a
        # cached live delta refreshed at most every OVERLAY_DELTA_REFRESH_S.
        # Initialised once — entry/restore reset them per trade, so a swing
        # position held across the daily reset keeps its banked P&L.
        if not hasattr(self, "_overlay_realized_pnl"):
            self._overlay_realized_pnl     = 0.0
            self._overlay_entry_underlying = None
            self._overlay_delta            = None
            self._overlay_delta_at         = 0.0
            # Last greeks-refresh ATTEMPT (cadence gate), split from
            # _overlay_delta_at (age of the cached REAL delta). Estimated
            # display delta is computed per call and never stored here, so
            # it cannot starve the 30s greeks retry or be mislabelled as
            # snapshot/chain greeks by a concurrent refresh.
            self._overlay_delta_try_at     = 0.0
            self._overlay_delta_inflight   = False
            self._overlay_delta_source     = None
        # REVERSAL-profile: timestamp when the trade first dropped below the -15%
        # bleed threshold. Cleared when price recovers above -15%.
        self._reversal_down_since:    Optional[datetime] = None
        # Tracks whether an "SL grace" push has already gone out for the
        # currently-active grace window, so the notification fires once per
        # breach (not once per tick) — reset at each new entry in
        # _execute_entry. See _process_tick's grace-transition check.
        self._sl_grace_notified:      bool = False

    def reset_session(self):
        if self.stream_manager and self.contract_symbol:
            self.stream_manager.unsubscribe(self.contract_symbol, self._on_stream_quote)
        if getattr(self, "limit_orders", None):
            self.limit_orders.reset()
        self._end_gate_watch("cancelled", "session reset", notify=False)
        self._reset_session_state()

    # ── Step 1: Called at 9:46 AM ET ──────────────────────────────────────────

    def calculate_orb(self) -> bool:
        """
        Fetch the opening-range bar, compute ORH/ORL/Fibonacci levels, and run
        all sentiment filters (VIX, macro events, premarket gap).

        NOTE: Called by the APScheduler cron job one minute after the 09:30-
        09:45 window closes (scheduler.py computes this as orb_fire_hour/
        orb_fire_minute — currently 09:46 for the default 15-minute window;
        stale as "09:35" here previously, which predates that fire-time-past-
        the-window-close logic).
        Returns True when the session is cleared for trading; False when skipped.
        """
        now_et = datetime.now(ET)
        # Clear any state left over from a prior session (trade_taken, position,
        # exit_manager, etc). calculate_orb only runs once daily at 09:35 ET before
        # any entry can happen today, so a True trade_taken here is always stale —
        # e.g. a contract from a previous day that expired without the engine
        # observing the close. Unsubscribes any leftover stream callback too.
        self.reset_session()
        self.session_date = now_et.date()

        # Re-register this ticker's retest-attempt tolerance every day — the
        # hub clears its whole registry at the start of each ORB calculation
        # window (orb_service.py), and _apply_config only runs once at
        # construction/config-reload time, not daily, so without this the
        # registration would only ever survive the first day after a restart.
        self._hub.set_max_retest_attempts(self.ticker, self.profile.get("max_retest_attempts", 1))

        # Close any open trades from prior expired sessions (crash/redeploy guard).
        self.logger.reconcile_orphaned_trades()

        # Log whether OrbService is live — but do NOT abort here. ORH/ORL is
        # fetched directly from Alpaca REST as a single 15-minute bar (see
        # _fetch_opening_range_bar), independent of the hub entirely — this
        # check is purely informational now: OrbService/the hub is still
        # needed afterward to *detect* breakouts, so a cold hub here just
        # means live tick detection will lag until it starts, not that
        # ORH/ORL is at risk.
        if not self._hub.is_service_running():
            logger.info("[ORBEngine] calculate_orb running without live hub for %s "
                        "(OrbService not yet running — breakout detection will lag "
                        "until it starts; ORH/ORL is unaffected)",
                        self.ticker)
            self.debug.emit("WARN", "calculate_orb: hub not running yet — breakout "
                                    "detection will lag until OrbService starts")

        self.debug.emit("INFO", f"calculate_orb start — {self.ticker} "
                                f"window=09:30–09:45 ({ORB_WINDOW_MINUTES}m)")

        if now_et.weekday() not in self.trade_days:
            self._skip("NOT_TRADE_DAY")
            return False

        if not self.config.get("active", True):
            self._skip("STRATEGY_DISABLED")
            return False

        bar = self._fetch_opening_range_bar()
        if not bar:
            self._skip("NO_DATA")
            return False

        self.orh = bar.high
        self.orl = bar.low
        self.orb_range = self.orh - self.orl
        mid = (self.orh + self.orl) / 2
        self.debug.emit("INFO", f"ORB window — ORH={self.orh:.2f} ORL={self.orl:.2f} "
                                f"range={self.orb_range:.2f}")

        # Single-bar VWAP seed — (close × volume) over the one 15-minute
        # opening-range bar. Used only as a static reference level for
        # breakout confirmation checks for the rest of the session (never
        # recomputed after calculate_orb — see the session_vwap field doc).
        self.session_vwap = self._compute_vwap([bar])

        if self.orb_range / mid < MIN_ORB_RANGE_PCT:
            self._skip("ORB_RANGE_TOO_TIGHT")
            return False

        self.fib_levels = self._calculate_fib_levels()

        # Load the technicals gate's slow inputs now, off-thread, so the
        # first entry signal (evaluated under _tick_lock) hits warm caches.
        gate_cfg = self.config.get("technicals_gate") or {}
        if gate_cfg.get("enabled"):
            import threading
            from services.entry_check_service import prewarm
            threading.Thread(target=prewarm, args=(self.ticker, gate_cfg.get("required"),
                                                   self._gate_mode(gate_cfg)),
                             daemon=True).start()

        result = self.sentiment.check_all(
            ticker=self.ticker,
            vix_max=self.profile.get("vix_max_override", 30),
        )

        if not result["trade"]:
            self._skip(result["reason"])
            return False

        self.macro_today = result.get("macro_event", False)
        if self.macro_today:
            logger.info("[ORBEngine] Macro event today — proceeding with caution flag")
            self.debug.emit("WARN", "Macro event today — proceeding with caution flag")

        self.vix = result.get("vix")
        self.logger.log_session(
            ticker=self.ticker,
            session_date=self.session_date,
            orh=self.orh, orl=self.orl,
            orb_range=self.orb_range,
            vix=self.vix,
            sentiment=result["sentiment"],
            profile=self.profile_key,
            strategy_id=self.strategy_id,
        )
        logger.info("[ORBEngine] ORB set — orh=%.2f orl=%.2f vix=%s sentiment=%s macro=%s",
                    self.orh, self.orl, result["vix"], result["sentiment"], self.macro_today)
        self.debug.emit("SUCCESS", f"ORB ready — armed for breakout. ORH={self.orh:.2f} "
                                   f"ORL={self.orl:.2f} VWAP={self.session_vwap}",
                        {"vix": result["vix"], "sentiment": result["sentiment"],
                         "fib_levels": {k: round(v, 2) for k, v in self.fib_levels.items()}})
        self.restore_gate_watch()
        return True

    # ── Step 2: Called every minute after ORB is set ──────────────────────────

    def on_price_tick(self, current_price: float, current_volume: float = None,
                     current_option_price: float = None):
        """
        Main decision loop: checks breakout conditions before entry or delegates
        to ExitManager once a position is open.

        current_price         — underlying stock price (always available)
        current_option_price  — live option mid-price (bid+ask)/2; None if fetch failed.
                                ExitManager uses this for the premium-based hard stop.

        NOTE: Called from on_bar (hub bar push) and from _on_stream_quote (option
        stream thread). The lock serializes these callers to prevent a double entry.
        """
        with self._tick_lock:
            self._process_tick(current_price, current_volume, current_option_price)

    def _process_tick(self, current_price: float, current_volume: float = None,
                      current_option_price: float = None):
        if self.session_skipped:
            return

        now_et = datetime.now(ET)
        total_min = 9 * 60 + 30 + ORB_WINDOW_MINUTES
        orb_close = now_et.replace(hour=total_min // 60, minute=total_min % 60, second=0,
                                   microsecond=0)
        limit_min = self.profile.get("breakout_time_limit_min", 45)
        deadline  = orb_close + timedelta(minutes=limit_min)

        if not self.trade_taken and not self.bypass_breakout_window and now_et > deadline:
            self._skip("BREAKOUT_TIME_LIMIT_EXCEEDED")
            return

        # Service-driven retest watch — only active when entry_mode == "RETEST"
        if self._awaiting_retest:
            if current_price is not None:
                self._check_retest(current_price, now_et)
            return

        # NOTE: Breakout *entry* detection no longer lives here. Entries are driven
        # solely by OrbService's confirmed 3-min breakout via on_breakout_confirmed.
        # This loop now only manages exits once a position is open (below) and the
        # pre-entry time-limit skip (above).
        if self.trade_taken and self.exit_manager:
            if current_option_price is None:
                # Previously only logger.warning — invisible outside raw
                # Railway logs, which is how a SPY position's stop-loss went
                # unevaluated for its entire life undetected (2026-10-01
                # incident: the stream never ticked, and _get_option_price's
                # REST fallback silently failed too). debug.emit surfaces
                # this on the mobile Debug tab like every other decision log;
                # throttled to once per occurrence (not once per tick) since
                # it can otherwise repeat every bar for as long as it lasts.
                if not self._option_price_unavailable_logged:
                    self.debug.emit("WARN",
                        f"Skipping exit evaluation for {self.ticker} — option price "
                        f"unavailable from stream, REST quote, AND position mark "
                        f"(contract={self.contract_symbol}). Stop-loss/take-profit "
                        f"are NOT being checked until this clears.")
                    self._option_price_unavailable_logged = True
                logger.warning(
                    "[ORBEngine] Skipping exit evaluation for %s — option price unavailable",
                    self.ticker,
                )
                return
            self._option_price_unavailable_logged = False
            # Snapshot the breakeven-grace countdown state before evaluate():
            # if this tick starts or ends it, the transition is persisted
            # below so a restart resumes (or drops) the countdown instead
            # of silently granting a fresh window.
            be_grace_was_active = self.exit_manager._be_grace_start is not None
            time_stop_met_before = self.exit_manager.time_stop_progress_met
            rung_hits_before = sum(1 for r in getattr(self.exit_manager, "_rungs", ()) if r.get("hit"))
            action = self.exit_manager.evaluate(
                current_option_price=current_option_price,
                current_underlying_price=current_price,
                current_volume=current_volume,
            )

            # REVERSAL time-weighted patience stop — if the trade has bled past
            # -15% for 20+ continuous minutes without recovering, close half to
            # limit exposure. A failed reversal rarely turns around same day.
            if action["type"] == "HOLD" and self.profile_key == "REVERSAL":
                em = self.exit_manager
                pnl_pct = ((current_option_price - em.entry_premium) / em.entry_premium
                           if em.entry_premium > 0 else 0)
                if pnl_pct < -0.15:
                    if self._reversal_down_since is None:
                        self._reversal_down_since = now_et
                    elif (now_et - self._reversal_down_since).total_seconds() >= 1200:  # 20 min
                        qty_cut = max(1, em.qty_remaining // 2)
                        self.debug.emit("WARN",
                            f"REVERSAL bleed stop — down {pnl_pct*100:.1f}% for "
                            f"{(now_et - self._reversal_down_since).total_seconds()/60:.0f}m "
                            f"— closing {qty_cut} contract(s)")
                        action = {"type": "CLOSE_PARTIAL", "qty": qty_cut,
                                  "reason": "REVERSAL_TIME_CUT"}
                        self._reversal_down_since = None
                else:
                    self._reversal_down_since = None

            # MUSE_REVERSAL VWAP-reclaim bleed cut (spec §10.3): the
            # reclaim tracker fires in _muse_on_bar; the actual close
            # happens here, on the next evaluate() tick, through the
            # normal protective-close path - same shape as the REVERSAL
            # bleed block above. Full close, not a trim: a VWAP reclaim
            # is a thesis break.
            if (action["type"] == "HOLD" and self.profile_key == "MUSE_REVERSAL"
                    and getattr(self, "_muse_reclaim_pending", False)):
                # CodeRabbit PR #118: em was only assigned inside the
                # REVERSAL branch above, so it was unbound here and the
                # reclaim close raised UnboundLocalError every tick.
                em = self.exit_manager
                self._muse_reclaim_pending = False
                action = {"type": "CLOSE_ALL", "qty": em.qty_remaining,
                          "reason": "MUSE_VWAP_RECLAIM"}
                self.debug.emit("WARN",
                                f"MUSE_REVERSAL VWAP reclaim - closing "
                                f"{em.qty_remaining} contract(s)")

            self._handle_exit_action(action, current_price, current_option_price)

            # Persist breakeven-grace countdown transitions (started / ended
            # this tick) into the trade row's exit_overrides JSON so
            # recover_position() can resume the remaining window after a
            # restart instead of granting a fresh one. Transition-only, so
            # this is at most two small writes per grace episode, not per
            # tick. Best-effort: a failed persist only affects a later
            # restart, never this session's in-memory countdown.
            if (self.exit_manager and self.active_trade_id and not time_stop_met_before
                    and self.exit_manager.time_stop_progress_met):
                try:
                    self.logger.update_exit_levels(
                        trade_id=self.active_trade_id,
                        exit_overrides_patch={"time_stop_progress_met": True},
                    )
                except Exception:
                    logger.error("[ORBEngine] Failed to persist time_stop_progress_met", exc_info=True)
            # A user TP line fired this tick: persist its hit flag (and the
            # ladder) so a restart can never re-fire the same contracts (§4.5).
            if (self.exit_manager and self.active_trade_id
                    and sum(1 for r in getattr(self.exit_manager, "_rungs", ()) if r.get("hit")) != rung_hits_before):
                try:
                    self.logger.update_exit_levels(
                        trade_id=self.active_trade_id,
                        exit_overrides_patch={"rung_state": self.exit_manager.rungs_state()},
                    )
                except Exception:
                    logger.error("[ORBEngine] Failed to persist TP line hit", exc_info=True)
            self._persist_runner_state()
            if self.exit_manager and self.active_trade_id:
                be_grace_now = self.exit_manager._be_grace_start
                if (be_grace_now is not None) != be_grace_was_active:
                    try:
                        self.logger.update_exit_levels(
                            trade_id=self.active_trade_id,
                            exit_overrides_patch={
                                "be_grace_start":
                                    be_grace_now.isoformat() if be_grace_now else None,
                            },
                        )
                    except Exception:
                        logger.error(
                            "[ORBEngine] Failed to persist be_grace_start transition",
                            exc_info=True,
                        )

            # Contract price alerts — user-defined "notify me when THIS
            # CONTRACT hits $X" (contract_alert_routes.py / PositionInfoModal's
            # PRICE ALERT section), checked against the same live option price
            # driving the exit logic above. self.exit_manager may be None here
            # if the action just fully closed the position — nothing left to
            # watch in that case, same guard the SL_GRACE block below uses.
            if self.exit_manager:
                for alert in self.exit_manager.check_price_alerts(current_option_price):
                    self.notifier.notify_contract_price_alert(
                        ticker=self.ticker,
                        contract_symbol=self.contract_symbol,
                        target_price=float(alert["target_price"]),
                        current_price=current_option_price,
                        direction=alert["direction"],
                    )
                    try:
                        self.logger.client.table("contract_price_alerts").update({
                            "status": "triggered",
                            "triggered_at": datetime.now(ET).isoformat(),
                            "triggered_price": current_option_price,
                        }).eq("id", alert["id"]).execute()
                    except Exception as e:
                        logger.error("[ORBEngine] Failed to mark contract_price_alert %s triggered: %s",
                                     alert.get("id"), e)

            # SL grace-timer notification — fires once the instant the grace
            # window opens (this is the user's window to intervene manually
            # if they disagree with the pending auto-exit), not on every tick
            # while it's active. self.exit_manager may be None here if the
            # action above just fully closed the position (e.g. HARD_STOP_FLOOR
            # bypassing grace) — nothing to notify about in that case.
            if self.exit_manager and action.get("reason") == "SL_GRACE" and not self._sl_grace_notified:
                self._sl_grace_notified = True
                self.notifier.notify_sl_grace_started(
                    ticker=self.ticker,
                    contract_symbol=self.contract_symbol,
                    current_premium=current_option_price,
                    hard_stop=self.exit_manager.hard_stop,
                    grace_seconds=self.profile.get("sl_grace_seconds", 0),
                    paper_mode=self.paper,
                )

            # 30-minute P&L notification (fires once per trade)
            if (
                not self.timer_notified
                and self.trade_entry_time is not None
                and (now_et - self.trade_entry_time).total_seconds() >= 1800
            ):
                entry_p = self.exit_manager.entry_premium
                pnl     = (current_option_price - entry_p) * self.exit_manager.qty_remaining * 100
                self.notifier.notify_timer_update(
                    ticker=self.ticker,
                    contract_symbol=self.contract_symbol,
                    current_pnl=pnl,
                    entry_premium=entry_p,
                    current_premium=current_option_price,
                    paper_mode=self.paper,
                )
                self.timer_notified = True
            return

    # ── Service-driven entry ─────────────────────────────────────────────────────

    def _on_retest_event(self, level: str, message: str):
        """
        Hub callback: OrbService's breakout-confirmation state machine changed
        state for this ticker (break detected, invalidated/re-armed, exhausted,
        confirmed). Previously this only ever reached server-side logs, so a
        session that got capped out — like IWM on 2026-07-20 — was invisible
        from the app; now it shows up in the Debug tab like everything else.
        """
        self.debug.emit(level, message)

    def on_breakout_confirmed(self, direction: str, price: float):
        """
        Hub callback: OrbService confirmed a 3-minute breakout for this ticker.
        This is the sole entry trigger. The engine enters using its OWN ORB / fib /
        VWAP (from calculate_orb); the service only supplies the GO + direction +
        confirming price. Guarded so a missed/duplicate signal can't double-enter.

        direction — "CALL" (above ORH) | "PUT" (below ORL)
        price     — the confirming underlying tick from OrbService.

        NOTE: Invoked on the OrbService asyncio-loop thread; serialized with the
        bar/option-stream callers via self._tick_lock.
        """
        with self._tick_lock:
            self.debug.emit("INFO", f"Confirmed {direction} breakout received from "
                                    f"OrbService @ {price:.2f}")

            if self.trade_taken:
                self.debug.emit("WARN", "Ignoring confirmed breakout — trade already taken")
                return
            if self.session_skipped:
                self.debug.emit("WARN", f"Ignoring confirmed breakout — session skipped "
                                        f"({self.skip_reason})")
                return
            # config.get("active") was previously only checked ONCE, in
            # calculate_orb() at session start — an engine already armed for
            # the day never re-checked it, so pausing (or pause-all) mid-
            # session had no effect on an engine whose ORB had already been
            # calculated: session_skipped stayed False from the morning
            # check, and new entries kept firing all day regardless of the
            # later pause. Re-checking the LIVE flag here (pause-all mutates
            # engine.config in place — see POST /configs/pause-all) closes
            # that gap without touching exit management, which must keep
            # running for an already-open position regardless of pause state.
            if not self.config.get("active", True):
                self.debug.emit("WARN", "Ignoring confirmed breakout — strategy paused")
                return
            if not self.orh or not self.orl:
                self.debug.emit("WARN", "Ignoring confirmed breakout — engine ORB not set "
                                        "(calculate_orb did not run/produce a range)")
                return

            now_et = datetime.now(ET)
            if now_et.weekday() not in self.trade_days:
                self.debug.emit("WARN", "Ignoring confirmed breakout — not a trade day")
                return

            # Honor the post-ORB time limit unless bypassed.
            total_min = 9 * 60 + 30 + ORB_WINDOW_MINUTES
            orb_close = now_et.replace(hour=total_min // 60, minute=total_min % 60,
                                       second=0, microsecond=0)
            limit_min = self.profile.get("breakout_time_limit_min", 45)
            deadline  = orb_close + timedelta(minutes=limit_min)
            if not self.bypass_breakout_window and now_et > deadline:
                self.debug.emit("WARN", "Ignoring confirmed breakout — past breakout time limit")
                self._skip("BREAKOUT_TIME_LIMIT_EXCEEDED")
                return

            entry_mode = self.profile.get("entry_mode", "BREAK")
            if entry_mode == "RETEST":
                self._start_retest_watch(direction, price, now_et, deadline)
            elif self.profile.get("bar_close_confirm", False):
                # Bar-close confirmation: defer entry until the next 1-minute bar
                # closes on the correct side of the ORH/ORL.  A single tick or wick
                # that momentarily crosses the level cannot trigger entry.
                self._bar_confirm_pending   = True
                self._bar_confirm_direction = direction
                self._bar_confirm_price     = price
                self._bar_confirm_attempt   = 0
                self._bar_confirm_extension = price
                side_str = "above ORH" if direction == "CALL" else "below ORL"
                self.debug.emit("INFO",
                    f"3-min breakout confirmed ({direction} @ {price:.2f}) — "
                    f"waiting for bar close {side_str} to enter [{self.profile_key}]")
            else:
                logger.info("[ORBEngine] Confirmed %s breakout for %s @ %.2f — entering",
                            direction, self.ticker, price)
                self.debug.emit("INFO", f"Entry conditions clear — running entry pipeline for "
                                        f"{direction}")
                self._enter_trade(direction, price)

    def on_reversal_confirmed(self, direction: str, price: float):
        """
        Hub callback: OrbService's multi-bar reversal scorer crossed the fire
        threshold for this ticker. Only called for REVERSAL-profile engines.

        direction — opposite of the original breakout ("PUT" if breakout was CALL)
        price     — underlying price at the time the reversal was confirmed.

        Unlike on_breakout_confirmed, we skip the RETEST entry mode (the score
        itself is the confirmation).

        We do NOT skip the time-limit guard, despite the original breakout
        having already been validated as within-window — that only bounds
        when the ORIGINAL breakout happened, not how long the multi-bar
        reversal SCORE then takes to cross its fire threshold afterward,
        which can run well past the deadline (2026-08-31: a REVERSAL fired
        at 1:45pm ET, right at this profile's own 240-minute nominal limit,
        on a 0DTE contract with ~2h15m left before worthless — every
        contract selection in this codebase is same-day expiry regardless of
        profile, see contract_selector.py, so "swing" here is intent, not a
        structural multi-day position). Reusing the exact same deadline
        on_breakout_confirmed already enforces keeps this consistent instead
        of inventing a second, REVERSAL-specific number.
        """
        with self._tick_lock:
            self.debug.emit("INFO",
                f"Reversal confirmed for {self.ticker} — direction={direction} @ {price:.2f}")

            if self.trade_taken:
                self.debug.emit("WARN", "Ignoring reversal — trade already open")
                return
            if self.session_skipped:
                self.debug.emit("WARN",
                    f"Ignoring reversal — session skipped ({self.skip_reason})")
                return
            total_min = 9 * 60 + 30 + ORB_WINDOW_MINUTES
            now_et    = datetime.now(ET)
            orb_close = now_et.replace(hour=total_min // 60, minute=total_min % 60,
                                       second=0, microsecond=0)
            limit_min = self.profile.get("breakout_time_limit_min", 45)
            deadline  = orb_close + timedelta(minutes=limit_min)
            if not self.bypass_breakout_window and now_et > deadline:
                self.debug.emit("WARN", "Ignoring reversal — past breakout time limit")
                return
            # See the matching check in on_breakout_confirmed — active is
            # otherwise only checked once, at session start, so a mid-session
            # pause/pause-all was silently ignored by an already-armed
            # engine. Reversal entries are especially exposed to this: they
            # already skip the time-limit guard (see this function's own
            # docstring) and can fire hours after the original breakout.
            if not self.config.get("active", True):
                self.debug.emit("WARN", "Ignoring reversal — strategy paused")
                return
            if not self.orh or not self.orl:
                self.debug.emit("WARN",
                    "Ignoring reversal — engine ORB not set (calculate_orb did not run)")
                return
            if datetime.now(ET).weekday() not in self.trade_days:
                self.debug.emit("WARN", "Ignoring reversal — not a trade day")
                return

            if self.profile_key == "MUSE_REVERSAL":
                # Spec §10.2: do NOT enter on the scorer fire. Arm the
                # 3-bar VWAP hold; entry happens in _muse_on_bar once the
                # hold completes and intraday technicals reach >= 5
                # (>= 6 in account confirmation mode, 0.8.05).
                # The old REVERSAL path below is untouched.
                from services.strategy.muse_reversal import VwapSideTracker
                # No confirmation-mode lengthening of the hold (0.8.05): a
                # reversal's edge is the first minutes, so a 10-min hold would
                # all but disable MUSE after the soft cap. The extra caution
                # lives in the technicals bar (>= 6) instead.
                hold_bars = int(self.profile.get("vwap_hold_bars", 3))
                reclaim_bars = int(self.profile.get("vwap_reclaim_bars", 3))
                self._muse_armed = True
                self._muse_direction = direction
                self._muse_hold_tracker = VwapSideTracker(direction, hold_bars)
                self._muse_last_score_log = None  # fresh episode — log the failing score again if the gate stalls
                # Reclaim tracker with the OPPOSITE direction so its
                # "reversal side" is back across VWAP (the trend side).
                self._muse_reclaim_tracker = VwapSideTracker(
                    "CALL" if direction == "PUT" else "PUT", reclaim_bars)
                self._muse_reclaim_pending = False
                logger.info("[ORBEngine] MUSE_REVERSAL armed %s %s @ %.2f "
                            "- waiting for %d-bar VWAP hold",
                            direction, self.ticker, price, hold_bars)
                self.debug.emit("INFO",
                                f"MUSE_REVERSAL armed - {direction} @ {price:.2f}, "
                                f"waiting for {hold_bars}-bar VWAP hold")
                return

            logger.info("[ORBEngine] Reversal confirmed %s %s @ %.2f — entering",
                        direction, self.ticker, price)
            self.debug.emit("INFO",
                f"Entering reversal trade — {direction} @ {price:.2f}")
            # Flag so a technicals-gate block inside _enter_trade is reported
            # back to the scorer (publish_reversal_declined) — see there.
            self._reversal_entry_in_progress = True
            try:
                self._enter_trade(direction, price)
            finally:
                self._reversal_entry_in_progress = False

    def _start_retest_watch(self, direction: str, breakout_price: float,
                             now_et, deadline):
        """
        Called instead of _enter_trade when entry_mode == "RETEST".
        Arms the retest watcher: we wait for price to return to the ORB
        level (ORH for CALLs, ORL for PUTs) after extending past it.
        """
        level             = self.orh if direction == "CALL" else self.orl
        window_min        = self.profile.get("retest_window_min", 60)
        retest_deadline   = min(deadline, now_et + timedelta(minutes=window_min))

        self._awaiting_retest      = True
        self._retest_direction     = direction
        self._retest_level         = level
        self._retest_max_dist      = 0.0
        self._retest_trigger_price = breakout_price
        self._retest_deadline      = retest_deadline
        self._retest_attempt       = 0
        self._retest_invalidation_eligible = False

        self.debug.emit("INFO",
            f"RETEST armed: watching for {direction} retest of {level:.2f} "
            f"(breakout @ {breakout_price:.2f}) "
            f"until {retest_deadline.strftime('%H:%M ET')}")

    def _check_retest(self, current_price: float, now_et):
        """
        Called each tick while _awaiting_retest is True.
        Cancels on timeout or invalidation; enters on confirmed retest hold.
        """
        direction = self._retest_direction
        level     = self._retest_level
        MIN_EXT_PCT = 0.0008   # 0.08% past the level

        # Track max extension past the level
        dist = (current_price - level) if direction == "CALL" else (level - current_price)
        if dist > self._retest_max_dist:
            self._retest_max_dist = dist
        if self._retest_max_dist >= level * MIN_EXT_PCT:
            self._retest_invalidation_eligible = True

        # Timeout
        if now_et > self._retest_deadline:
            self.debug.emit("WARN", "RETEST timed out — no retest within window")
            self._cancel_retest("RETEST_TIMEOUT")
            return

        # Invalidation: price closed significantly through the level the wrong way
        INVALID_PCT = 0.0015   # 0.15%
        invalidated = (
            (direction == "CALL" and current_price < level * (1 - INVALID_PCT)) or
            (direction == "PUT" and current_price > level * (1 + INVALID_PCT))
        )
        if invalidated:
            if self._retest_invalidation_eligible:
                reason = "fell through ORH" if direction == "CALL" else "rose through ORL"
                self._handle_retest_invalidated(direction, level, current_price, reason)
            return

        # Need enough extension to confirm it was a real breakout (not just a tick)
        if self._retest_max_dist < level * MIN_EXT_PCT:
            return  # not extended far enough yet

        # Check if price has pulled back to the retest zone
        ZONE_PCT = 0.0012      # within 0.12% of the level
        near_level = abs(current_price - level) / level <= ZONE_PCT

        # Still must be on the correct side (don't enter if it has crossed through)
        correct_side = (
            (direction == "CALL" and current_price >= level * (1 - 0.0005)) or
            (direction == "PUT"  and current_price <= level * (1 + 0.0005))
        )

        if near_level and correct_side:
            self.debug.emit("SUCCESS",
                f"RETEST confirmed: {direction} price {current_price:.2f} "
                f"held level {level:.2f} after extending {self._retest_max_dist:.3f}")
            self._awaiting_retest = False
            self._enter_trade(direction, current_price)

    def _handle_retest_invalidated(self, direction: str, level: float, current_price: float, reason_str: str):
        """
        Price closed back through the level the wrong way while awaiting a
        retest. Re-arm and keep watching (within the same overall deadline)
        up to profile["max_retest_attempts"] times before giving up — mirrors
        the OrbService-level fix so a single failed retest attempt doesn't
        permanently kill the session the way it used to.

        Only called when the current extension/pullback cycle had already
        reached MIN_EXT_PCT (_retest_invalidation_eligible); staying beyond
        the invalidation threshold on subsequent ticks does not re-enter here.

        Timeout is NOT retried here — the deadline is already the bound on how
        long we'll wait; capping retries only bounds how many times a fresh
        extension-and-pullback cycle gets tried within that window.
        """
        max_attempts = self.profile.get("max_retest_attempts", 1)
        if self._retest_attempt >= max_attempts:
            self.debug.emit("WARN",
                f"RETEST invalidated — price {current_price:.2f} {reason_str} {level:.2f} — "
                f"exhausted after {self._retest_attempt} retest(s), giving up")
            self._cancel_retest("RETEST_INVALIDATED")
            return

        self._retest_attempt  += 1
        self._retest_max_dist  = 0.0
        self._retest_invalidation_eligible = False
        self.debug.emit("WARN",
            f"RETEST invalidated — price {current_price:.2f} {reason_str} {level:.2f} — "
            f"re-armed (attempt {self._retest_attempt}/{max_attempts}), still watching "
            f"until {self._retest_deadline.strftime('%H:%M ET')}")

    def _cancel_retest(self, reason: str):
        """Reset retest watch state and skip the session."""
        self._awaiting_retest  = False
        self._retest_direction = None
        self._retest_level     = None
        self._retest_max_dist  = 0.0
        self._retest_deadline  = None
        self._retest_invalidation_eligible = False
        self._skip(reason)

    # ── Entry ──────────────────────────────────────────────────────────────────

    def _check_daily_loss_limit(self) -> bool:
        """Returns True if the daily loss limit is active and entry should be blocked."""
        return self._session_halted

    def _check_reentry_cooldown(self, direction: str) -> bool:
        """
        Returns True if a same-direction loss is recent enough to block re-entry.
        Cooldown window comes from profile['re_entry_cooldown_min'] (default 45 min).
        Only fires on LOSSES — a winning exit never blocks re-entry.
        """
        cooldown_min = self.profile.get("re_entry_cooldown_min", 45)
        last = self._last_loss_by_direction.get(direction)
        if not last:
            return False
        elapsed = (datetime.now(ET) - last["time"]).total_seconds() / 60
        if elapsed < cooldown_min:
            remaining = cooldown_min - elapsed
            self.debug.emit(
                "WARN",
                f"Re-entry blocked — {direction} lost ${abs(last['pnl']):.0f} "
                f"{elapsed:.0f}m ago. Cooldown: {remaining:.0f}m remaining.",
            )
            return True
        return False

    def _gate_mode(self, gate_cfg: dict) -> str:
        """technicals_gate.mode, defaulting to daily (the original gate). The
        composite score replaces the binary gate for breakout profiles only —
        REVERSAL keeps its binary gate (TODO a3e2a3d9), so composite on a
        REVERSAL strategy falls back to daily."""
        from services.entry_check_service import normalize_gate_mode
        mode = normalize_gate_mode(gate_cfg.get("mode"))
        if mode == "composite" and self.profile_key == "REVERSAL":
            return "daily"
        return mode

    def _live_session_vwap(self) -> Optional[float]:
        """OrbService's running session VWAP for today (hub status), the one
        the technicals gate judges against. None if unavailable."""
        try:
            status = self._hub.get_status(self.ticker)
            if status and status.session_date == datetime.now(ET).date() and status.vwap:
                return float(status.vwap)
        except Exception:
            pass
        return None

    def _clock_session_vwap(self, bar) -> Optional[float]:
        """Full-session VWAP (09:30 ET through `bar`) for the TP1 clock's
        5m-close test. Not the hub-status value, which only refreshes at ORB
        finalization / breakout, omits 09:30-09:45, and is None after a
        restart. Uses the hub's 1m buffer when it still reaches back to the
        open (it holds 240 bars, so after ~13:30 it doesn't), else a REST
        fetch of the session's 1m bars. None when unknown — the caller then
        neither advances nor resets the streak."""
        try:
            ts = bar.ts if bar.ts.tzinfo else ET.localize(bar.ts)
            ts = ts.astimezone(ET)
            open_ = ts.replace(hour=9, minute=30, second=0, microsecond=0)
            hub_bars = [b for b in self._hub.get_recent_bars(self.ticker)
                        if getattr(b, "ts", None) is not None
                        and open_ <= (b.ts if b.ts.tzinfo else ET.localize(b.ts)).astimezone(ET) <= ts]
            if hub_bars and (hub_bars[0].ts if hub_bars[0].ts.tzinfo
                             else ET.localize(hub_bars[0].ts)).astimezone(ET) <= open_ + timedelta(minutes=1):
                return self._compute_vwap(hub_bars)
            resp = self.stock_client.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=self.ticker, timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                start=open_, end=ts + timedelta(minutes=1), feed="iex"))
            raw = [b for b in (resp.data.get(self.ticker, []) or [])
                   if b.close is not None and b.timestamp.astimezone(ET) <= ts]
            return self._compute_vwap(raw) if raw else None
        except Exception:
            logger.warning("[ORBEngine] session VWAP for TP1 clock unavailable for %s",
                           self.ticker, exc_info=True)
            return None

    def _check_technicals_gate(self, direction: str, trigger_price: float, required: list,
                               mode: str = "daily", notify: bool = True,
                               quiet: bool = False,
                               confirmation_mode: Optional[bool] = None) -> tuple[bool, bool, Optional[dict]]:
        """
        (passed, needs_confirm, gate) — gate is evaluate_gate's dict, None
        when it couldn't be evaluated. notify=False skips the "blocked" push
        for an evaluated fail (a gate watch sends its own); quiet=True (a
        watch re-check, every bar) skips every push and debug line. Passed when every technical in `required`
        matches this signal (daily / intraday / and modes), or the composite
        score is STRONG / MODERATE (composite mode — MODERATE sets
        needs_confirm, routing the entry through a confirmation pause) — see
        entry_check_service.evaluate_gate for the per-factor rules. Uses the
        engine's own live inputs: the trigger price, OrbService's running
        session VWAP (hub status — self.session_vwap is only the opening
        bar's), and this engine's ORB high/low. Fails closed: if the gate
        can't be evaluated, the entry is blocked, not waved through.

        Confirmation mode (account daily loss caps, 0.8.05; user-confirm
        path, 0.8.08): when the account's day P&L is past the soft cap,
        the composite bar rises to +10 with a 10-close hold for
        unattended entry — a STRONG score below it (or the full score
        with the hold unmet) pauses for user confirmation instead of
        blocking. The bar is enforced regardless of the configured gate
        mode: a daily/intraday/"and" gate ignores min_composite/
        min_hold_bars, so in confirmation mode the evaluation is forced
        to composite mode (CodeRabbit PR #126). `confirmation_mode=None`
        reads the live account state (so the gate watch and
        pending-confirmation re-checks pick it up automatically); pass
        True/False explicitly only in tests.
        """
        from services.entry_check_service import evaluate_gate

        if confirmation_mode is None:
            confirmation_mode = account_risk.mode(self.paper) == account_risk.CONFIRMATION

        if confirmation_mode:
            # The confirmation bar (+10 composite + 10 closes beyond the
            # level) is the only bar in confirmation mode, and only the
            # composite gate evaluates it — a daily/intraday/"and" gate
            # silently drops min_composite/min_hold_bars. Force composite
            # mode so the requirements hold whatever the strategy
            # configured. Placed before the intraday_closes fetch: the
            # hold check needs the hub's 1-min bars, which are only
            # fetched when mode != "daily".
            mode = "composite"

        vwap = self._live_session_vwap()

        intraday_closes = None
        if "trend_intraday" in required or mode != "daily":
            try:
                intraday_closes = [(b.ts, b.close) for b in self._hub.get_recent_bars(self.ticker)]
            except Exception:
                intraday_closes = None  # evaluate_gate falls back to fetched bars

        # Bounded: this runs under _tick_lock (via _enter_trade), so a cold
        # cache must never turn into an unbounded yfinance call that freezes
        # this engine's ticks — exits included. On timeout the worker keeps
        # running (and warms the cache for the next signal) but THIS entry
        # is blocked: fail closed, same as any other gate error.
        future = _GATE_EXECUTOR.submit(
            evaluate_gate, self.ticker, direction, required, trigger_price,
            vwap=vwap, orh=self.orh, orl=self.orl, intraday_closes=intraday_closes,
            mode=mode,
            min_composite=(account_risk.CONFIRM_COMPOSITE_MIN if confirmation_mode else None),
            min_hold_bars=(account_risk.CONFIRM_HOLD_BARS if confirmation_mode else 0),
        )
        try:
            gate = future.result(timeout=TECHNICALS_GATE_TIMEOUT_S)
        except concurrent.futures.TimeoutError:
            msg = f"technicals gate timed out after {TECHNICALS_GATE_TIMEOUT_S:.0f}s"
            logger.error("[ORBEngine] %s for %s", msg, self.ticker)
            if quiet:
                return False, False, None
            self.debug.emit("ERROR", f"Entry blocked — {msg} (market data slow)")
            self.notifier.notify_entry_blocked_technicals(
                self.ticker, self.strategy_name or self.profile_key, direction,
                f"{msg} — entry blocked for safety")
            return False, False, None
        except Exception as e:
            logger.error("[ORBEngine] technicals gate failed for %s: %s", self.ticker, e, exc_info=True)
            if quiet:
                return False, False, None
            self.debug.emit("ERROR", f"Entry blocked — technicals gate could not be evaluated ({e})")
            self.notifier.notify_entry_blocked_technicals(
                self.ticker, self.strategy_name or self.profile_key, direction,
                "technicals unavailable — entry blocked for safety")
            return False, False, None

        detail = ", ".join(
            f"{r['key'].upper()} {'skip' if r['skipped'] else 'ok' if r['ok'] else 'no'}"
            for r in gate["results"]
        )
        if quiet:
            return bool(gate["passed"]), bool(gate["passed"] and gate.get("needs_confirm")), gate
        if gate["passed"]:
            self.debug.emit("INFO", f"Technicals gate passed [{gate.get('mode', 'daily')}] — "
                                    f"{gate['summary']} ({detail})"
                                    + (" — routing through confirm-first" if gate.get("needs_confirm") else ""))
            return True, bool(gate.get("needs_confirm")), gate

        if notify:
            self.debug.emit("WARN", f"Entry blocked — technicals gate [{gate.get('mode', 'daily')}]: "
                                    f"{gate['summary']} ({detail})")
            self.notifier.notify_entry_blocked_technicals(
                self.ticker, self.strategy_name or self.profile_key, direction, gate["summary"])
        return False, False, gate

    def _enter_trade(self, direction: str, trigger_price: float,
                     gate_result: Optional[bool] = None,
                     gate_snapshot: Optional[dict] = None,
                     watch_deadline: Optional[tuple] = None):
        """
        Select a contract, validate buying power, and submit a market order
        via Alpaca.  Sets trade state and initialises ExitManager on success.

        gate_result — set only by a confirmed gate watch (gate_watch.py): the
        gate already passed on this bar, so it isn't re-run; the value is its
        needs_confirm (composite MODERATE → confirm-first).

        gate_snapshot — the gate dict from a confirmed gate watch, carried to
        the pending row so an expired confirmation can re-arm the watch with
        the same score. watch_deadline — the confirmed watch's (expires_at,
        expiry_reason), preserved across the re-arm.

        NOTE: Called by on_price_tick when price closes above ORH (CALL) or
        below ORL (PUT) for the first time in the session.
        """
        # Final choke point for every entry path (direct breakout, bar-close-
        # confirm, RETEST completion, reversal) — a RETEST watch or bar-close-
        # confirm armed BEFORE a pause can still complete afterward without
        # going back through on_breakout_confirmed's own active check, so this
        # is the one place that's guaranteed to catch all of them. See the
        # matching comment in on_breakout_confirmed for why this check exists
        # at all (previously active was only read once, at session start).
        if not self.config.get("active", True):
            self.debug.emit("WARN", "Ignoring entry signal — strategy paused")
            return
        if self._pending_confirmation is not None:
            self.debug.emit("WARN", "Ignoring signal — a trade confirmation is "
                                    "already awaiting your response")
            return

        # Cross-engine guard: does another engine (any profile, or a manual/
        # immediate position) already hold this exact ticker+direction open?
        # Computed here (cheap — in-memory registry lookup, no API calls) but
        # only acted on further down, once a contract is actually selected —
        # forces a confirmation pause instead of auto-entering, regardless of
        # this engine's own confirm_entry setting (2026-07-24: IWM REVERSAL
        # held an open CALL while a separate TREND_RIDER engine auto-entered
        # its own IWM CALL 14 minutes later, no coordination between them).
        ticker_conflict = self._find_ticker_conflict(direction)

        # ── Risk guards — checked before any API / broker call ───────────────────
        if self._check_daily_loss_limit():
            self.debug.emit(
                "WARN",
                f"Entry blocked — daily loss limit reached "
                f"(session P&L: ${self._session_realized_pnl:.0f}). "
                f"Strategy paused for today.",
            )
            return

        # Account-level daily loss caps (0.8.05) — one day P&L shared by
        # every strategy in this paper/live account. HALTED blocks every
        # entry here, before any contract is selected. The per-engine limit
        # above stays as a backstop.
        if account_risk.mode(self.paper) == account_risk.HALTED:
            self.debug.emit(
                "WARN",
                f"Entry blocked — account daily loss limit reached "
                f"(account day P&L: ${account_risk.realized_pnl(self.paper):.0f}). "
                f"All strategies paused for today.",
            )
            return

        # After-loss done-for-day (0.8.18): a trade in this book already
        # fully closed net-negative today — no new entries from any
        # strategy, no composite/STRONG exception (Dec 14 backtest).
        # This choke point covers fresh ORB breakouts, gate-watch
        # auto-enter/re-arm (both call _enter_trade), and MUSE reversal
        # entries (_muse_on_bar calls _enter_trade); deferred pending
        # confirmations are re-checked in _execute_entry. Exits are
        # untouched — open positions keep being managed.
        if account_risk.after_loss_latched(self.paper):
            self.debug.emit(
                "WARN",
                "Entry blocked — after-loss done-for-day: a trade in this "
                f"{'paper' if self.paper else 'live'} account already closed "
                "net-negative today. No new entries this session.",
            )
            return

        if self._check_reentry_cooldown(direction):
            cooldown_min = self.profile.get("re_entry_cooldown_min", 45)
            last = self._last_loss_by_direction.get(direction, {})
            elapsed = int(
                (datetime.now(ET) - last["time"]).total_seconds() / 60
            ) if last.get("time") else 0
            self.debug.emit(
                "WARN",
                f"Entry blocked — re-entry cooldown ({direction}, "
                f"{cooldown_min - elapsed}m remaining)",
            )
            return

        # Technicals gate — opt-in per strategy (strategy_configs.technicals_gate).
        # Blocks this signal only; the session stays armed for a later one.
        # gate_snapshot is logging-only: the decision-time gate dict, carried
        # into _execute_entry so the v2 entry record can store the composite
        # rows that were actually judged. It never re-decides anything.
        gate_cfg = self.config.get("technicals_gate") or {}
        gate_mode = self._gate_mode(gate_cfg)
        gate_needs_confirm = False
        _gate_checked = False  # did _check_technicals_gate run for this signal?
        if gate_snapshot is None and self.profile_key == "MUSE_REVERSAL":
            # MUSE has no composite gate (bypassed by design); its internal
            # gate — scorer fire + 3-bar VWAP hold + intraday technicals ≥5 —
            # already passed in _muse_on_bar before this entry was attempted.
            gate_snapshot = {
                "mode": "muse_internal",
                "summary": "MUSE internal gate: scorer fire + 3-bar VWAP hold + intraday technicals ≥5",
            }
        if gate_result is not None:
            gate_needs_confirm = gate_result
        elif gate_cfg.get("enabled") and (gate_cfg.get("required") or gate_mode == "composite"):
            watch = self._gate_watch_eligible(gate_cfg)
            gate_ok, gate_needs_confirm, gate = self._check_technicals_gate(
                direction, trigger_price, gate_cfg.get("required") or [], mode=gate_mode,
                notify=not watch)
            _gate_checked = True
            if not gate_ok:
                # A blocked REVERSAL entry tells the scorer, which un-latches
                # with a cooldown so it may fire again later this session —
                # and keeps scoring, which a reversal watch re-checks against.
                if getattr(self, "_reversal_entry_in_progress", False):
                    self._hub.publish_reversal_declined(self.ticker, direction)
                if watch and gate is not None and not self._start_gate_watch(
                        direction, trigger_price, gate, gate_mode):
                    # Too late in the day to watch — the plain block push.
                    self.notifier.notify_entry_blocked_technicals(
                        self.ticker, self.strategy_name or self.profile_key, direction, gate["summary"])
                return
            # This signal passed on its own — any watch is superseded.
            self._end_gate_watch("cancelled", "a new signal passed the gate", notify=False)
            gate_snapshot = gate

        # Account confirmation mode (0.8.05, CodeRabbit PR #126): the +10
        # composite + 10-close hold must be enforced even when the
        # technicals gate never ran for this signal — a disabled gate
        # skips _check_technicals_gate entirely, and a confirmed gate
        # watch (gate_result) was validated when the watch confirmed, which
        # may predate the soft cap. _check_technicals_gate forces composite
        # mode in confirmation mode, so this one call enforces the bar.
        # Skipped when the gate already ran above, and for MUSE — its
        # confirmation bar (VWAP hold + intraday technicals) is enforced
        # in _muse_on_bar, not by the composite gate.
        if (account_risk.mode(self.paper) == account_risk.CONFIRMATION
                and not _gate_checked
                and self.profile_key != "MUSE_REVERSAL"):
            gate_ok, _conf_needs_confirm, _conf_gate = self._check_technicals_gate(
                direction, trigger_price, [], mode="composite", notify=True)
            if not gate_ok:
                return
            gate_snapshot = _conf_gate
            # Confirmation-mode STRONG-below-10 (or full score with the
            # hold unmet) must pause for the user, not enter directly —
            # this re-check runs when the gate never ran above (disabled
            # gate, or a watch that confirmed before the soft cap), so
            # carry its needs_confirm into the pause decision (0.8.08).
            gate_needs_confirm = bool(_conf_needs_confirm)

        # VWAP soft confirmation (log only — does not block entry)
        if self.session_vwap is not None:
            vwap_confirmed = (
                (direction == "CALL" and trigger_price > self.session_vwap) or
                (direction == "PUT"  and trigger_price < self.session_vwap)
            )
            if not vwap_confirmed:
                logger.warning(
                    "[ORBEngine] VWAP misalignment: %s %s price=%.2f vwap=%.2f"
                    " — proceeding anyway",
                    self.ticker, direction, trigger_price, self.session_vwap,
                )

        # How far into the session this entry is landing — narrows OTM
        # strike/delta targeting as the day runs down (an OTM contract
        # entered late has much less time to work than one entered right
        # after the open). See contract_selector.py's TOD-scaling doc.
        _total_min  = 9 * 60 + 30 + ORB_WINDOW_MINUTES
        _orb_close  = datetime.now(ET).replace(hour=_total_min // 60, minute=_total_min % 60,
                                               second=0, microsecond=0)
        minutes_since_orb_close = max(0.0, (datetime.now(ET) - _orb_close).total_seconds() / 60)

        # Composite total for the expected-move tier (0.8.06): the gate
        # dict carries it FLAT under ["composite"]["total"] — see
        # composite_total_from_gate (0.8.17 F2 fix; the old nested read
        # always yielded None → always MEDIUM). Use gate_snapshot, not
        # the `gate` local: `gate` is only bound when the composite gate
        # ran, but gate_snapshot is the _enter_trade parameter and is
        # always defined (None when no gate ran, the MUSE dict for MUSE
        # entries — both read as None → MEDIUM).
        composite_total = composite_total_from_gate(gate_snapshot, direction)

        contract = select_contract(
            ticker=self.ticker,
            direction=direction,
            trigger_price=trigger_price,
            orh=self.orh,
            orl=self.orl,
            fib_levels=self.fib_levels,
            data_client=self.option_client,
            profile=self.profile,
            vwap=self.session_vwap,
            minutes_since_orb_close=minutes_since_orb_close,
            composite_total=composite_total,
        )

        # Budget-OTM fallback on an initial None (0.8.17, CodeRabbit F1 on
        # PR #128): standard selection can return None when no strike meets
        # the live-OTM minimum, but a cheaper budget strike may still be
        # affordable — the capital-guard retry below never ran because this
        # branch returned first. Attempt budget selection here when enabled;
        # rejection behavior is unchanged when budget mode is off.
        budget_contract = False
        if not contract and getattr(self, "budget_otm_mode", False):
            _acct = self.get_account_info()
            _bp = _acct["options_buying_power"] if _acct else 0
            if _bp > 0:
                logger.info(
                    "[ORBEngine] Standard selection empty — budget OTM retry "
                    "fib=%s max_ask=%.2f", self.otm_fib_level, _bp / 100,
                )
                contract = select_contract(
                    ticker=self.ticker,
                    direction=direction,
                    trigger_price=trigger_price,
                    orh=self.orh,
                    orl=self.orl,
                    fib_levels=self.fib_levels,
                    data_client=self.option_client,
                    profile=self.profile,
                    vwap=self.session_vwap,
                    budget_mode=True,
                    budget_max_ask=_bp / 100,
                    budget_fib_level=self.otm_fib_level,
                )
                budget_contract = contract is not None

        if not contract:
            logger.warning("[ORBEngine] No suitable contract found — skipping entry")
            self.debug.emit("ERROR", "Entry blocked — no suitable 0DTE contract found")
            self.notifier.notify_no_contract(self.ticker)
            return
        self.debug.emit("INFO", f"Contract selected — {contract['symbol']} "
                                f"strike={contract['strike']} ask={contract['ask']:.2f}")

        qty = self.profile["qty_contracts"]
        effective_profile = self.profile  # may be replaced by budget OTM override
        if budget_contract:
            # Same tighter hard stop the capital-guard budget retry applies
            # for deeper-OTM contracts (faster premium decay).
            import copy
            _OTM_STOP = {"1.0": 0.45, "1.618": 0.55, "2.618": 0.65}
            effective_profile = copy.copy(self.profile)
            effective_profile["max_loss_pct"] = _OTM_STOP.get(self.otm_fib_level, 0.45)

        # Capital guard: reduce qty if buying power is insufficient, skip if unaffordable
        ask = contract["ask"]
        acct = self.get_account_info()

        # Smart contracts: adjust qty by a tier based on the ask price. Cheaper
        # options buy more contracts; expensive ones buy fewer. This adapts
        # position sizing to available capital without a fixed profile qty.
        # force_smart_qty (profile key) enables this regardless of the user config flag.
        # min_smart_qty (profile key) floors the result — used by REVERSAL to ensure
        # at least 2 contracts so the TP1+runner structure is always funded.
        #
        # Capped at the profile's OWN qty_contracts (the ceiling) — smart sizing
        # can only ever size DOWN from what's configured, never inflate past it.
        # Before this cap, a live account with qty_contracts deliberately
        # customized down to 3 (for a small live-capital account) still got
        # blown up to 6 contracts whenever the ask was under $1.00 — the exact
        # config the user set to manage risk was silently discarded every time
        # (2026-07-08 incident: every live entry attempt failed on buying power
        # as a direct result). The capital_limit and buying_power checks below
        # still apply on top of whichever number comes out of this block.
        if self.smart_contracts or self.profile.get("force_smart_qty", False):
            from services.strategy.profiles import smart_qty
            ceiling = qty  # the profile's configured qty_contracts, pre-smart-sizing
            smart = smart_qty(ask)
            min_sq = self.profile.get("min_smart_qty", 1)
            if smart < min_sq:
                smart = min_sq
            if smart > ceiling:
                self.debug.emit("INFO",
                    f"[{self.strategy_name} | {self.profile_key}] Smart contracts: "
                    f"tier suggested {smart} but capped at configured qty_contracts={ceiling}")
                smart = ceiling
            if smart < min_sq:
                # The configured ceiling is below the profile's own structural
                # floor (e.g. REVERSAL's min_smart_qty=2 for TP1+runner) — flag
                # it, but the user's explicit qty still wins on a live account.
                self.debug.emit("WARN",
                    f"[{self.strategy_name} | {self.profile_key}] qty_contracts={ceiling} "
                    f"is below this profile's min_smart_qty={min_sq} — structure may be degraded")
            self.debug.emit("INFO",
                f"[{self.strategy_name} | {self.profile_key}] Smart contracts: "
                f"ask=${ask:.2f} → qty={smart} (min={min_sq}, ceiling={ceiling})")
            qty = smart

        # Enforce user-configured capital_limit — cap qty to what the limit allows.
        # This is independent of account buying power; it lets the user ring-fence
        # a fixed dollar amount per strategy regardless of total account size.
        if self.capital_limit is not None and ask > 0:
            cap_qty = int(self.capital_limit / (ask * 100))
            if cap_qty < 1:
                self.debug.emit("ERROR",
                    f"Entry blocked — capital_limit=${self.capital_limit} too low for "
                    f"1 contract at ask=${ask:.2f} (need ${ask*100:.0f})")
                self.notifier.notify_insufficient_capital(
                    self.ticker,
                    ask * 100,          # cost for 1 contract
                    self.capital_limit,
                )
                return
            if cap_qty < qty:
                self.debug.emit("INFO",
                    f"Qty capped by capital_limit: {qty}→{cap_qty} "
                    f"(limit=${self.capital_limit}, ask=${ask:.2f})")
                qty = cap_qty

        if acct:
            required = qty * ask * 100
            buying_power = acct["options_buying_power"]
            if required > buying_power:
                affordable = int(buying_power / (ask * 100))
                if affordable < 1:
                    if self.budget_otm_mode:
                        # Retry with a cheaper OTM contract anchored to a fib extension
                        import copy
                        budget_max_ask = buying_power / 100  # max premium for 1 contract
                        logger.info(
                            "[ORBEngine] Budget OTM retry — fib=%s max_ask=%.2f",
                            self.otm_fib_level, budget_max_ask,
                        )
                        contract = select_contract(
                            ticker=self.ticker,
                            direction=direction,
                            trigger_price=trigger_price,
                            orh=self.orh,
                            orl=self.orl,
                            fib_levels=self.fib_levels,
                            data_client=self.option_client,
                            profile=self.profile,
                            vwap=self.session_vwap,
                            budget_mode=True,
                            budget_max_ask=budget_max_ask,
                            budget_fib_level=self.otm_fib_level,
                        )
                        if not contract:
                            logger.warning("[ORBEngine] Budget OTM: no affordable contract — skipping")
                            self.debug.emit("ERROR", "Entry blocked — budget OTM: no affordable "
                                                     f"contract (have ${buying_power:.0f})")
                            self.notifier.notify_insufficient_capital(
                                self.ticker, required, buying_power
                            )
                            return
                        ask = contract["ask"]
                        qty = max(1, int(buying_power / (ask * 100)))
                        # Tighter hard stop for deeper OTM — faster premium decay
                        _OTM_STOP = {"1.0": 0.45, "1.618": 0.55, "2.618": 0.65}
                        effective_profile = copy.copy(self.profile)
                        effective_profile["max_loss_pct"] = _OTM_STOP.get(self.otm_fib_level, 0.45)
                        logger.info(
                            "[ORBEngine] Budget OTM — %s ask=%.2f qty=%d stop=%.0f%%",
                            contract["symbol"], ask, qty,
                            effective_profile["max_loss_pct"] * 100,
                        )
                    else:
                        logger.warning(
                            "[ORBEngine] Insufficient capital — need $%.0f, have $%.0f",
                            required, buying_power,
                        )
                        self.debug.emit("ERROR", f"Entry blocked — insufficient capital "
                                                 f"(need ${required:.0f}, have ${buying_power:.0f})")
                        self.notifier.notify_insufficient_capital(
                            self.ticker, required, buying_power
                        )
                        return
                else:
                    logger.info(
                        "[ORBEngine] Reducing qty %d→%d (buying_power=$%.0f, cost/contract=$%.0f)",
                        qty, affordable, buying_power, ask * 100,
                    )
                    qty = affordable

        # Verify real-time stream BEFORE placing the order.
        # If the symbol can't be streamed we refuse to enter — a trade without
        # real-time pricing is effectively blind (stop-losses won't fire promptly).
        if self.stream_manager:
            symbol_to_verify = contract["symbol"]
            logger.info("[ORBEngine] Verifying stream for %s ...", symbol_to_verify)
            if not self.stream_manager.verify_stream(symbol_to_verify, timeout=8.0):
                # REST fallback (2026-08-11) — mirrors the same fallback
                # added to the manual entry path. Re-fetch ONE fresh REST
                # quote for the SAME already-selected contract (not a new
                # chain scan — select_contract() above already committed to
                # this strike/expiry) before giving up. This is a genuinely
                # different data path from the WS stream, so it succeeds
                # independently of whatever's wrong there — including the
                # common case where the stream is fine but every tick during
                # a fast breakout happened to be one-sided (see
                # option_stream.py's handler, which now tolerates that too,
                # so this fallback should only be needed for a real gap).
                logger.warning("[ORBEngine] Stream unverified for %s — trying REST fallback",
                               symbol_to_verify)
                fresh = self._resolve_contract(symbol_to_verify, direction)
                if fresh:
                    contract = fresh
                    logger.info("[ORBEngine] REST fallback OK for %s — proceeding",
                               symbol_to_verify)
                    self.debug.emit(
                        "WARN",
                        f"Stream didn't confirm for {symbol_to_verify} — "
                        f"entered off a fresh REST quote instead",
                    )
                else:
                    # Both the stream AND a fresh REST quote failed — a real
                    # pricing gap, not a transient one-sided-quote blip.
                    # Recorded as a proper skip_reason (2026-08-11 — this
                    # used to just `return` with no skip_reason at all,
                    # invisible in the Trade Log's skipped-sessions list;
                    # see docs/incidents or the 2026-08-10 daily review for
                    # the "SPY did not enter, blind-entry" report this
                    # fixes). stream_health is attached to the debug log so
                    # a specific historical skip can be diagnosed after the
                    # fact instead of only showing the timeout outcome.
                    health = self.stream_manager.get_health()
                    logger.warning("[ORBEngine] Stream unavailable for %s — trade skipped "
                                   "(stream health: %s)", symbol_to_verify, health)
                    self.debug.emit(
                        "ERROR",
                        f"Entry blocked — stream unavailable for {symbol_to_verify} "
                        f"and REST fallback also failed",
                        data={"stream_health": health},
                    )
                    self.notifier.notify_stream_failed(self.ticker, symbol_to_verify)
                    self._skip("STREAM_UNAVAILABLE")
                    return

        if ticker_conflict is not None:
            conflict_context = {
                "ticker":       ticker_conflict.ticker,
                "direction":    ticker_conflict.position,
                "profile":      ticker_conflict.profile_key,
                "strategy_id":  ticker_conflict.strategy_id,
                "strategy_name": ticker_conflict.strategy_name,
                "paper_mode":   ticker_conflict.paper,
                "entry_premium": (
                    ticker_conflict.exit_manager.entry_premium
                    if ticker_conflict.exit_manager else None
                ),
                "entry_time": (
                    ticker_conflict.exit_manager.entry_time.isoformat()
                    if ticker_conflict.exit_manager else None
                ),
            }
            self.debug.emit("WARN",
                f"Entry paused — {ticker_conflict.strategy_name or ticker_conflict.profile_key} "
                f"already has an open {direction} on {self.ticker} "
                f"({'paper' if ticker_conflict.paper else 'live'})")
            self._pause_for_confirmation(direction, trigger_price, contract, qty, effective_profile,
                                         conflict_context=conflict_context,
                                         gate_snapshot=gate_snapshot)
            return

        if self.confirm_entry or gate_needs_confirm:
            # A composite MODERATE entry must be confirmed — fail closed if
            # the confirmation can't be persisted (unlike plain opt-in).
            self._pause_for_confirmation(direction, trigger_price, contract, qty, effective_profile,
                                         require_confirm=gate_needs_confirm and not self.confirm_entry,
                                         gate_snapshot=gate_snapshot,
                                         watch_deadline=watch_deadline)
            return

        self._execute_entry(direction, contract, qty, effective_profile, self.fib_levels,
                            gate_snapshot=gate_snapshot,
                            buying_power=(acct["options_buying_power"] if acct else None),
                            trigger_price=trigger_price)

    def _find_ticker_conflict(self, direction: str) -> "ORBEngine | None":
        """
        Returns another live engine in the SAME paper/live account that
        already holds an open position on this same ticker + direction (any
        profile, saved or immediate) — used to force a confirmation pause
        instead of silently stacking duplicate directional exposure.
        Same-ticker only; an open SPY CALL does not gate an unrelated TSLA
        CALL signal.

        Paper and live are separate books with zero real overlap — a paper
        strategy's automatic entry must never be paused just because the
        LIVE account happens to hold a same-direction position (or vice
        versa). 2026-07-30 incident: SPY RIDER and IWM RIDER (both paper)
        each had an automatic entry wrongly routed to confirmation because
        an unrelated LIVE immediate trade already held the same ticker+
        direction — the user then skipped both, so two fully-automatic
        paper trades that should have entered on their own never did. This
        check used to be paper/live-agnostic on purpose (see the removed
        docstring note); that turned out to be the actual bug, not a
        deliberate feature — paper vs. live isolation should always win.

        Uses getattr defensively: a sibling engine self-registers into
        _live_engines partway through its own __init__ (_apply_config, before
        _reset_session_state runs), so another thread could in principle
        observe it here before trade_taken/position/ticker/paper exist yet. A
        plain attribute access would raise AttributeError and abort this
        engine's entire entry attempt over a construction-ordering race on a
        totally unrelated engine — getattr with a safe default just treats a
        not-yet-initialized sibling as "not a conflict" instead.

        Skips an engine explicitly paired with this one (paired_strategy_id,
        checked both directions) — a paper config and its live counterpart
        both taking "the same" signal is intentional mirroring, not
        accidental duplicate exposure, and pausing one of them for
        confirmation only introduces price drift between the two fills for
        no risk-management benefit (2026-07-27 IWM TREND_RIDER incident).
        """
        with _live_engines_lock:
            engines_snapshot = list(_live_engines.items())
        for sid, eng in engines_snapshot:
            if eng is self:
                continue
            if getattr(eng, "ticker", None) != self.ticker:
                continue
            if getattr(eng, "paper", None) != self.paper:
                continue
            if (sid == self.paired_strategy_id
                    or getattr(eng, "paired_strategy_id", None) == self.strategy_id):
                continue
            if getattr(eng, "trade_taken", False) and getattr(eng, "position", None) == direction:
                return eng
        return None

    def _execute_entry(self, direction: str, contract: dict, qty: int,
                       effective_profile: dict, fib_levels: dict, manual: bool = False,
                       profile_key_override: str | None = None,
                       prefilled_order=None, trade_type_override: str | None = None,
                       gate_snapshot: dict | None = None,
                       buying_power: float | None = None,
                       trigger_price: float | None = None):
        """
        Submit the market order, set trade state, initialise ExitManager, log and
        notify. Shared by the auto path (_enter_trade) and the manual conviction
        path (submit_manual_trade). Assumes capital/stream checks already passed.

        profile_key_override: the profile key actually used for this trade (differs
        from self.profile_key when the user selects a profile at trade submission time).
        Always pass this from submit_manual_trade so immediate trades log correctly.

        prefilled_order: an order that's ALREADY filled (the morning brief's
        managed limit buy — services/brief/limit_entry.py). Skips submitting a
        market order and runs only the post-fill setup below, anchored to that
        order's fill price. trade_type_override labels the trade log row (e.g.
        "BRIEF") so brief trades can be counted for the daily kill switch.
        """
        try:
            if prefilled_order is not None:
                submitted = prefilled_order
            else:
                # Account-level halt re-check (0.8.05, CodeRabbit PR #126):
                # _enter_trade's HALTED check doesn't cover the deferred
                # path — approve_pending_entry -> _enter_pending -> here —
                # so another strategy can trigger the hard cap while a
                # confirmation is pending. Recheck immediately before the
                # BUY; when HALTED, refuse to submit. _enter_pending's
                # except path resolves the row EXPIRED (no trade was taken)
                # and the error surfaces to the approver. Manual trades
                # (an explicit user order) and prefilled orders (already
                # filled — this is post-fill setup only) are exempt. Exit
                # management is untouched — this only gates new BUYs.
                if (not manual
                        and account_risk.mode(self.paper) == account_risk.HALTED):
                    self.debug.emit(
                        "WARN",
                        "Entry blocked — account daily loss limit reached "
                        f"(account day P&L: ${account_risk.realized_pnl(self.paper):.0f}). "
                        "No order submitted.",
                    )
                    raise RuntimeError("account daily loss limit reached — entry blocked")
                # After-loss done-for-day (0.8.18), same deferred-path
                # reasoning as the HALTED re-check above: a pending
                # confirmation created before another strategy's losing
                # close must not enter after the latch sets — user
                # approval of the card included. Manual trades and
                # prefilled orders keep the HALTED exemption (an explicit
                # user order / already-filled post-fill setup).
                if not manual and account_risk.after_loss_latched(self.paper):
                    self.debug.emit(
                        "WARN",
                        "Entry blocked — after-loss done-for-day: a trade in "
                        f"this {'paper' if self.paper else 'live'} account "
                        "already closed net-negative today. No order submitted.",
                    )
                    raise RuntimeError("after-loss done-for-day — entry blocked")
                order_req = MarketOrderRequest(
                    symbol=contract["symbol"],
                    qty=qty,
                    side=OrderSide.BUY,
                    time_in_force=TimeInForce.DAY
                )
                submitted = self.trading_client.submit_order(order_req)

            # Prefer the actual fill price over the pre-order ask so that all
            # TP/SL levels are anchored to what was actually paid.
            entry_premium = self._resolve_entry_premium(submitted, contract["ask"])

            # Cheap-contract stop-loss safety rail: sub-$0.50 fills are the
            # ones that get whipsawed out by an instant stop (2026-07-27
            # discussion) — force a grace-timer stop onto them regardless of
            # what was configured/selected, so a cheap fill never silently
            # loses stop-loss protection. Contracts $0.50+ are untouched.
            #
            # 2026-07-30: this used to REPLACE the entire profile with SL_5/
            # SL_10 (get_profile("SL_5")/("SL_10")) — losing the trader's own
            # sizing/targets, and (for NO_STOP_LOSS specifically) silently
            # re-enabling automatic TP1 exits, since SL_5/SL_10 don't set
            # disable_tp1_exit. Stop-type is now independent of sizing (see
            # profiles.py's grace_fields_for_minutes) — this just layers the
            # grace fields onto whatever effective_profile was already
            # resolved, leaving its sizing/other flags (including
            # disable_tp1_exit) untouched. profile_key_override is
            # deliberately NOT renamed to SL_5/SL_10 anymore — the trade log
            # should show the real sizing profile that was actually used;
            # the grace timer is now its own separate, visible field
            # (ExitManager.to_dict()'s sl_grace_minutes).
            #
            # Morning-brief entries (trade_type_override="BRIEF") are exempt:
            # their SCALP_* profiles are an agreed −30% HARD stop, and their
            # 0DTE OTM contracts are routinely under $0.50 — a grace window
            # would quietly turn that hard stop into a timer.
            if trade_type_override == "BRIEF":
                pass
            elif entry_premium < 0.25:
                effective_profile = {**effective_profile, **grace_fields_for_minutes(10)}
            elif entry_premium < 0.50:
                effective_profile = {**effective_profile, **grace_fields_for_minutes(5)}

            self.position               = direction
            self.contract_symbol        = contract["symbol"]
            self.trade_taken            = True
            self._trade_was_taken_today = True  # survives the position close
            self.trade_entry_time = datetime.now(ET)
            self.timer_notified   = False
            self._sl_grace_notified = False  # reset for this trade's own grace window
            # A full close still waiting on an in-flight priced exit must be
            # judged on ITS legs before this entry zeroes the accumulator.
            self._settle_deferred_full_close(force=True)
            self._active_trade_pnl = 0.0  # reset accumulator for this trade
            self._active_trade_legs = 0  # reset leg counter for this trade
            self._overlay_realized_pnl = 0.0
            self._overlay_entry_underlying = self._last_underlying_price
            # Seed the overlay delta from the contract just selected, so the
            # chart lines draw from the first push instead of waiting on the
            # snapshot refresh — which is exactly how the lines went missing
            # on 2026-11-02 (snapshot greeks absent -> delta stayed None ->
            # the client silently skipped every line). contract["delta"] is
            # unsigned, so sign it by direction. A 0.0 delta means the chain
            # carried no greeks at entry; leave delta None then so the
            # snapshot/chain refresh below is the only source.
            _entry_delta = contract.get("delta") or 0.0
            if _entry_delta > 0:
                self._overlay_delta = round(float(_entry_delta) if direction == "CALL" else -float(_entry_delta), 4)
                self._overlay_delta_at = self._overlay_delta_try_at = time.monotonic()
                self._overlay_delta_source = "entry"
            else:
                # No greeks at entry: delta stays None, the first payload
                # draws from an estimated delta, and the greeks refresh
                # retries every OVERLAY_DELTA_RETRY_S until a real one lands.
                self._overlay_delta, self._overlay_delta_at = None, 0.0
                self._overlay_delta_try_at = 0.0
                self._overlay_delta_source = None
            # `or` alone isn't enough here: immediate-trade engines are created
            # with active=False/trade_days=[] specifically so they're NEVER put
            # on the daily calculate_orb() schedule (that's the only other place
            # session_date gets refreshed) — so a long-lived immediate engine
            # (one that traded on a prior calendar day and was never restarted,
            # e.g. after the boot auto-start changes reduced restarts) would
            # keep re-using yesterday's session_date forever, mis-dating every
            # trade_date this trade logs under and making it invisible to any
            # "today" filter. Always refresh once the calendar day has actually
            # rolled over. See the 2026-07-17 "profitable META trade missing
            # from Trade Log" incident.
            today_et = datetime.now(ET).date()
            if self.session_date != today_et:
                self.session_date = today_et

            eod_time = EOD_CLOSE_TIMES.get(self.ticker, "15:58")
            try:
                _, expiry_str = self._parse_occ_symbol(contract["symbol"])
                is_zero_dte = datetime.strptime(expiry_str, "%Y-%m-%d").date() <= today_et
            except Exception:
                is_zero_dte = True  # unparseable — fail closed/safe, same as the stream-verify fix
            self.exit_manager = ExitManager(
                entry_premium=entry_premium,
                qty=qty,
                fib_levels=fib_levels,
                direction=direction,
                eod_close_time=eod_time,
                profile=effective_profile,
                is_zero_dte=is_zero_dte,
            )
            self.exit_manager.log_context = {"ticker": self.ticker, "contract": contract.get("symbol"),
                                             "strategy_id": self.strategy_id}
            # Cascade decisions → v2 events (logging only; the sink never
            # raises into ExitManager.evaluate()).
            self.exit_manager.v2_sink = lambda ev: self._log_v2_cascade_event(ev)

            # Use the override key when the user selected a profile at trade time
            # (immediate trades). This fixes the bug where all immediate trades were
            # logged as THUNDER_CAT regardless of the profile the user picked.
            logged_profile_key = profile_key_override or self.profile_key
            trade_type = trade_type_override or ("IMMEDIATE" if manual else "STRATEGY")

            # Update engine's profile_key so /immediate-positions reflects it correctly.
            if profile_key_override:
                self.profile_key = profile_key_override

            # Only pass strategy_id if it is a valid UUID — synthetic immediate-engine
            # ids (e.g. "immediate-QQQ-paper") are not UUIDs and cause Supabase to
            # reject the insert with a type error that is otherwise silently swallowed.
            try:
                _uuid.UUID(str(self.strategy_id))
                log_strategy_id = self.strategy_id
            except (ValueError, AttributeError, TypeError):
                log_strategy_id = None

            # Trade Logging v2 entry record — built from decision-time data
            # only and written atomically with log_entry, so a trade can
            # never exist with a half-written v2 record. Anything the engine
            # does not hold here is omitted (→ MISSING), never guessed.
            from services.strategy.trade_logger import build_log_v2_entry, utcnow_iso
            _entry_underlying = self._get_underlying_price()
            try:
                _v2 = build_log_v2_entry(
                strategy_name=self.strategy_name or logged_profile_key,
                profile_key=logged_profile_key,
                effective_profile=effective_profile,
                direction=direction,
                trigger_price=trigger_price,
                # No trigger price = no breakout signal (manual entries):
                # never record a breakout claim for a trade that had none.
                breakout_level=(fib_levels.get("orh") if direction == "CALL" else fib_levels.get("orl"))
                    if trigger_price is not None else None,
                vwap=self._live_session_vwap() or self.session_vwap,
                gate=gate_snapshot,
                contract=contract,
                buying_power=buying_power,
                hard_stop=self.exit_manager.hard_stop,
                tp1=self.exit_manager.tp1,
                tp2=self.exit_manager.tp2,
                entry_premium=entry_premium,
                qty=qty,
                entry_time_iso=utcnow_iso(),
                )
                if _v2.get("events"):
                    _v2["events"][0]["underlying"] = (
                        round(float(_entry_underlying), 2) if _entry_underlying is not None else None)
            except Exception as _v2_e:
                # v2 logging is best-effort: a failed record build must never
                # block log_entry (a filled position with no DB row).
                logger.warning("[ORBEngine] v2 entry record failed (non-fatal): %s", _v2_e)
                _v2 = None
            self.active_trade_id = self.logger.log_entry(
                ticker=self.ticker,
                direction=direction,
                contract=contract,
                entry_premium=entry_premium,
                orh=fib_levels.get("orh"), orl=fib_levels.get("orl"),
                fib_levels=fib_levels,
                session_date=self.session_date,
                profile=logged_profile_key,
                qty=qty,
                underlying_price_entry=_entry_underlying,
                vix_at_entry=self.vix,
                strategy_id=log_strategy_id,
                paper_mode=self.paper,
                trade_type=trade_type,
                trading_client=self.trading_client,
                log_v2=_v2,
                # Full effective profile snapshot (not just the named profile
                # key) + the exact computed levels — so a restart can recover
                # this exact position's exit management, including any
                # manual/custom override, rather than re-deriving a named
                # profile's defaults. See
                # docs/incidents/2026-07-14-position-lost-on-restart.md.
                # 0.8.21: the original pre-TP1 stop rides in the snapshot so
                # the post-TP1 breakeven move can never overwrite it (the
                # runner's 15-min-grace backstop under structure-hold).
                exit_overrides={**(effective_profile or {}),
                                "runner_orig_stop": round(float(self.exit_manager.hard_stop), 4)
                                if self.exit_manager.hard_stop else None},
                hard_stop_price=self.exit_manager.hard_stop,
                tp1_price=self.exit_manager.tp1,
                tp2_price=self.exit_manager.tp2,
            )
            if self.active_trade_id is None:
                self.debug.emit("ERROR",
                    f"Supabase log_entry failed — {contract['symbol']} trade not recorded in DB. "
                    "Check Railway logs or Supabase connectivity.")
            elif trade_type == "STRATEGY":
                # Paper-testing loop, path B (ORB breakout) — zone/gate
                # snapshot + setup levels, off-thread (network calls).
                from services.brief.signal_log import record_orb_signal
                threading.Thread(
                    target=record_orb_signal, daemon=True, name=f"orb-signal-{self.ticker}",
                    args=(self.ticker, direction, self.active_trade_id, fib_levels.get("orh"),
                          fib_levels.get("orl"), entry_premium, qty, contract["symbol"],
                          logged_profile_key, self.paper, self._get_underlying_price()),
                ).start()
            self.notifier.notify_entry(
                ticker=self.ticker,
                direction=direction,
                contract=contract,
                qty=qty,
                entry_premium=entry_premium,
                trade_id=self.active_trade_id,
                profile_key=logged_profile_key,
                macro_event=self.macro_today,
                paper_mode=self.paper,
            )
            # Subscribe to real-time option quotes now that the position is open
            if self.stream_manager:
                self.stream_manager.subscribe(contract["symbol"], self._on_stream_quote)

            logger.info("[ORBEngine] Entered %s %s qty=%d @ %.2f (manual=%s)",
                        direction, contract["symbol"], qty, entry_premium, manual)
            _tag = f"[{self.strategy_name} | {logged_profile_key}]"
            self.debug.emit("SUCCESS", f"{_tag} {'MANUAL ' if manual else ''}ENTERED {direction} "
                                       f"{contract['symbol']} qty={qty} @ {entry_premium:.2f}")
        except Exception as e:
            logger.error("[ORBEngine] Order failed: %s", e)
            self.debug.emit("ERROR", f"Order submission failed: {e}")
            raise

    def recover_position(self, row: dict, broker_qty: float | None = None,
                          broker_avg_entry_price: float | None = None) -> bool:
        """
        Reattach exit management to a position that's still open at the broker
        but whose in-memory state was lost to a process restart — every
        ORBEngine/ExitManager is plain in-memory Python state with no recovery
        path before this, so a restart mid-position meant it silently stopped
        being displayed AND stopped being monitored (no stop-loss, no TP) even
        though the real Alpaca position was untouched. See
        docs/incidents/2026-07-14-position-lost-on-restart.md — this is what
        cost real money on 2026-07-13. Called once per open orb_trades row at
        boot, before this engine (or a freshly-created immediate engine) has
        taken any other action.

        `row` is a full orb_trades row (TradeLogger.get_open_trades()).
        Returns False (and does nothing) if there's nothing left to recover —
        e.g. qty_exited already caught up to qty_entered despite exit_time
        being null (shouldn't happen, but never re-arm a closed position).

        broker_qty / broker_avg_entry_price: the position's actual qty and
        cost basis at Alpaca (from _reconcile_trade_with_broker), used as
        ground truth over the DB row when they disagree. Without this, a
        divergence between what add_to_position() blended in memory and what
        it actually persisted (a DB write can fail silently after the broker
        order already filled) gets baked back in on every restart — the app
        would keep showing a stale qty/entry forever even though Alpaca has
        always known the real numbers. See the 2026-07-17 8-contracts-added-
        showed-2-after-restart incident.
        """
        db_qty_remaining = max(int(row["qty_entered"]) - int(row.get("qty_exited") or 0), 0)
        qty_remaining = db_qty_remaining
        entry_premium = float(row["entry_premium"])
        qty_entered = int(row["qty_entered"])

        if broker_qty is not None:
            broker_qty_int = int(round(broker_qty))
            if broker_qty_int != db_qty_remaining:
                logger.warning(
                    "[ORBEngine] Position recovery: %s broker qty=%d != DB "
                    "qty_remaining=%d (qty_entered=%s qty_exited=%s) — trusting "
                    "Alpaca as ground truth and correcting the DB row",
                    row.get("contract_symbol"), broker_qty_int, db_qty_remaining,
                    row.get("qty_entered"), row.get("qty_exited"),
                )
                qty_remaining = broker_qty_int
                qty_entered = broker_qty_int + int(row.get("qty_exited") or 0)
                if broker_avg_entry_price:
                    entry_premium = broker_avg_entry_price
                try:
                    self.logger.log_add_to_position(
                        trade_id=row["id"], entry_premium=entry_premium, qty_entered=qty_entered,
                    )
                except Exception:
                    logger.error(
                        "[ORBEngine] Failed to persist broker-reconciled qty for %s",
                        row.get("contract_symbol"), exc_info=True,
                    )

        if qty_remaining <= 0:
            return False

        self.position          = row["direction"]
        self.contract_symbol   = row["contract_symbol"]
        self.trade_taken       = True
        self._overlay_realized_pnl = float(row.get("pnl") or 0.0)
        # The after-loss latch (0.8.18) judges a trade by its NET across all
        # legs (_active_trade_pnl at the full close). Without restoring the
        # banked legs here, a TP1-banked trade restarted mid-runner would be
        # judged on its final leg alone — a +$150 TP1 then a -$5 BE stop
        # would falsely latch the book done for the day (PR #141 review).
        self._active_trade_pnl = float(row.get("pnl") or 0.0)
        self._active_trade_legs = len(row.get("exit_stages") or [])
        self._overlay_entry_underlying = row.get("underlying_price_entry")
        self._overlay_delta, self._overlay_delta_at = None, 0.0
        self._overlay_delta_try_at = 0.0
        self._overlay_delta_source = None
        self._trade_was_taken_today = True
        self.active_trade_id   = row["id"]
        self.profile_key       = row.get("profile") or self.profile_key
        try:
            self.session_date = datetime.strptime(row["trade_date"], "%Y-%m-%d").date()
        except Exception:
            self.session_date = self.session_date or datetime.now(ET).date()

        # Prefer the exact effective-profile snapshot captured at entry
        # (post-2026-07-14 trades) over re-deriving the named profile's
        # *default* thresholds — a manual/custom override wouldn't otherwise
        # be recoverable from just the profile key. be_grace_start is runtime
        # countdown state persisted alongside (see the tick handler), not a
        # profile field — lift it out before the dict is used as a profile.
        stored_overrides = dict(row.get("exit_overrides") or {})
        be_grace_start_iso = stored_overrides.pop("be_grace_start", None)
        rung_state = stored_overrides.pop("rung_state", None)
        sl_stock_price = stored_overrides.pop("sl_stock_price", None)
        time_stop_met = bool(stored_overrides.pop("time_stop_progress_met", False))
        profile = stored_overrides or get_profile(self.profile_key)
        fib_levels = dict(row.get("fib_targets") or {})
        fib_levels.setdefault("orh", row.get("orh"))
        fib_levels.setdefault("orl", row.get("orl"))
        eod_time = EOD_CLOSE_TIMES.get(self.ticker, "15:58")
        try:
            _, expiry_str = self._parse_occ_symbol(row["contract_symbol"])
            is_zero_dte = datetime.strptime(expiry_str, "%Y-%m-%d").date() <= datetime.now(ET).date()
        except Exception:
            is_zero_dte = True  # unparseable — fail closed/safe, same as the stream-verify fix

        self.exit_manager = ExitManager(
            entry_premium=entry_premium,
            qty=qty_entered,
            fib_levels=fib_levels,
            direction=row["direction"],
            eod_close_time=eod_time,
            profile=profile,
            is_zero_dte=is_zero_dte,
        )
        self.exit_manager.log_context = {"ticker": self.ticker, "contract": row.get("contract_symbol"),
                                         "strategy_id": self.strategy_id, "recovered": True}
        # Recovered trades keep logging cascade decisions to v2 (the
        # active_trade_id was restored from the row above).
        self.exit_manager.v2_sink = lambda ev: self._log_v2_cascade_event(ev)
        self.exit_manager.qty_remaining = qty_remaining
        try:
            self.exit_manager.entry_time = datetime.fromisoformat(
                row["entry_time"].replace("Z", "+00:00")
            ).astimezone(ET)
        except Exception:
            pass  # keep ExitManager's own now() default — only affects hold-time-gated exits, not the stop
        # Time stop: entry_time (above) keeps the 60-min clock; a trade that
        # already made its progress stays disarmed.
        self.exit_manager.time_stop_progress_met = time_stop_met
        # Chart / Edit-card TP lines + the TP1 carve, exactly as last saved
        # (hit flags included) — lines never live in memory only (§6).
        self.exit_manager.restore_rungs(rung_state)
        # Chart stop by stock price, as last saved (inline exit lines §4).
        if isinstance(sl_stock_price, (int, float)) and sl_stock_price > 0:
            self.exit_manager._sl_stock = float(sl_stock_price)

        # Restore stop/TP progress so a restart never silently reverts to a
        # wider stop or re-fires an already-completed TP1/TP2.
        stages = row.get("exit_stages") or []
        reasons_hit = {s.get("reason") for s in stages}
        if "TP1" in reasons_hit or row.get("tp1_premium") is not None:
            self.exit_manager.tp1_hit = True
            if row.get("tp1_premium") is not None:
                self.exit_manager.tp1_hit_premium = float(row["tp1_premium"])
            self.exit_manager.be_stop_active = True
        if {"TP2", "TP2_FULL_CLOSE"} & reasons_hit or row.get("tp2_premium") is not None:
            self.exit_manager.tp2_hit = True
            if row.get("tp2_premium") is not None:
                self.exit_manager.tp2_hit_premium = float(row["tp2_premium"])

        # Resume an in-flight breakeven-grace countdown instead of granting
        # a fresh window: the tick handler persists be_grace_start into
        # exit_overrides when the countdown starts (and clears it when it
        # ends). Only a timestamp still inside its window is honored — a
        # stale one (grace ended pre-restart, or the persisted value was
        # never cleared) is ignored and evaluate() starts fresh, which is
        # the safe direction.
        # Runner hold cancels the countdown — never resurrect one into a
        # held runner (covers rows persisted before the PATCH path learned
        # to clear be_grace_start when hold turns on, PR #139 review).
        if (be_grace_start_iso and self.exit_manager.be_stop_active
                and not self.exit_manager._runner_hold_eod):
            try:
                grace_start = datetime.fromisoformat(be_grace_start_iso)
                if grace_start.tzinfo is None:
                    grace_start = grace_start.replace(tzinfo=ET)
                elapsed = (datetime.now(ET) - grace_start).total_seconds()
                grace_secs = self.exit_manager._be_grace_seconds
                if 0 <= elapsed < grace_secs:
                    self.exit_manager._be_grace_start = grace_start
                    logger.info(
                        "[ORBEngine] Position recovery: resuming breakeven-grace "
                        "countdown with %.0fs remaining (started %s)",
                        grace_secs - elapsed, be_grace_start_iso,
                    )
            except Exception:
                logger.error("[ORBEngine] Position recovery: bad be_grace_start %r — "
                             "starting fresh", be_grace_start_iso, exc_info=True)

        # Exact persisted levels win over whatever the reconstructed profile
        # would recompute — except the breakeven stop, which must reflect the
        # TP1-hit state restored just above (a stale pre-TP1 hard_stop_price
        # would otherwise re-widen the stop past where it had already moved).
        if self.exit_manager.be_stop_active:
            # Restore the breakeven grace's guard (the pre-TP1 stop) too —
            # recovery sets be_stop_active directly rather than going through
            # mark_breakeven(), which is what normally records it.
            pre_stop = row.get("hard_stop_price")
            if pre_stop is not None and 0 < float(pre_stop) < self.exit_manager.entry_premium:
                self.exit_manager._be_guard = float(pre_stop)
            elif profile.get("max_loss_pct", 1.0) < 1.0:
                self.exit_manager._be_guard = self.exit_manager.entry_premium * (1 - profile["max_loss_pct"])
            tp1_fill = row.get("tp1_premium")
            self.exit_manager.hard_stop = self.exit_manager.breakeven_level(
                cap=float(tp1_fill) if tp1_fill is not None else self.exit_manager.tp1)
        elif row.get("hard_stop_price") is not None:
            self.exit_manager.hard_stop = float(row["hard_stop_price"])
        if row.get("tp1_price") is not None:
            self.exit_manager.tp1 = float(row["tp1_price"])
        if row.get("tp2_price") is not None:
            self.exit_manager.tp2 = float(row["tp2_price"])
        # Same reasoning, for a mid-trade runner_mode/cascade_enabled edit
        # (see update_strategy_exits/apply_overrides) — without this a
        # restart silently re-armed cascade or reset to the profile's
        # default runner mode even though the user had explicitly turned
        # them off for this trade (2026-08-04).
        if row.get("runner_mode") is not None:
            self.exit_manager._runner_mode = row["runner_mode"]
        if row.get("cascade_enabled") is not None:
            self.exit_manager._cascade_enabled = bool(row["cascade_enabled"])

        # 2026-11-02 fix: cascade peak restore (see _seed_restored_cascade_peak).
        # Called AFTER runner_mode/cascade_enabled are restored above,
        # so the seeding respects the trade's own overrides.
        self._seed_restored_cascade_peak(row, stages, entry_premium)

        # Re-arm any still-watching contract price alerts (PositionInfoModal's
        # PRICE ALERT section) — these live only on the in-memory ExitManager
        # (see ExitManager.add_price_alert), so without this a restart would
        # silently drop a pending alert the same way a lost stop/TP override
        # would, if the reasoning above weren't already handling that case.
        try:
            alert_rows = (
                self.logger.client.table("contract_price_alerts")
                .select("*")
                .eq("strategy_id", self.strategy_id)
                .eq("status", "watching")
                .execute()
                .data or []
            )
            for alert_row in alert_rows:
                self.exit_manager.add_price_alert(alert_row)
        except Exception:
            logger.error("[ORBEngine] Failed to reload contract price alerts for %s",
                         self.strategy_id, exc_info=True)

        if self.stream_manager:
            self.stream_manager.subscribe(self.contract_symbol, self._on_stream_quote)

        logger.warning(
            "[ORBEngine] RECOVERED open position after restart: %s %s qty=%d "
            "entry=$%.2f stop=$%.2f (tp1_hit=%s tp2_hit=%s)",
            row["direction"], self.contract_symbol, qty_remaining,
            row["entry_premium"], self.exit_manager.hard_stop,
            self.exit_manager.tp1_hit, self.exit_manager.tp2_hit,
        )
        self.debug.emit(
            "WARN",
            f"Recovered open position after restart: {self.contract_symbol} "
            f"qty={qty_remaining} — stop-loss monitoring resumed",
        )
        self.notifier.notify_position_recovered(
            ticker=self.ticker,
            contract_symbol=self.contract_symbol,
            direction=row["direction"],
            qty=qty_remaining,
            entry_premium=float(row["entry_premium"]),
            paper_mode=self.paper,
        )
        return True

    # ── Confirm-entry gate ───────────────────────────────────────────────────────

    def _compute_confidence(self, direction: str, trigger_price: float) -> tuple[float, dict]:
        """
        0-100 technicals-based confidence score for a confirmed breakout/reversal,
        composed entirely from price/volume/VWAP already tracked by this engine —
        deliberately independent of options flow. Three equally-reasoned signals:

          - breakout_strength: how far price cleared ORH/ORL relative to the
            opening range itself (a marginal clear is weaker than a clean one).
          - vwap_alignment: is the trigger price on the side of session VWAP that
            actually agrees with the trade direction (trend confirmation).
          - volume_surge: is the triggering bar's volume elevated vs. the recent
            trailing average (real participation vs. a low-volume drift).

        Any signal that can't be computed (VWAP not yet set, too few bars for a
        volume baseline) contributes a neutral 0.5 rather than skewing the score.
        """
        breakdown: dict = {}

        if self.orb_range and self.orb_range > 0:
            if direction == "CALL":
                raw = (trigger_price - (self.orh or trigger_price)) / self.orb_range
            else:
                raw = ((self.orl or trigger_price) - trigger_price) / self.orb_range
            breakout_score = max(0.0, min(1.0, raw / 0.5))
        else:
            breakout_score = 0.5
        breakdown["breakout_strength"] = round(breakout_score, 2)

        if self.session_vwap is not None:
            aligned = (
                (direction == "CALL" and trigger_price > self.session_vwap) or
                (direction == "PUT"  and trigger_price < self.session_vwap)
            )
            vwap_score = 1.0 if aligned else 0.3
        else:
            vwap_score = 0.5
        breakdown["vwap_alignment"] = round(vwap_score, 2)

        volume_score = 0.5
        try:
            bars = list(self._hub.get_recent_bars(self.ticker))[-10:]
            vols = [b.volume for b in bars if getattr(b, "volume", None)]
            if len(vols) >= 4:
                avg_prior = sum(vols[:-1]) / len(vols[:-1])
                if avg_prior > 0:
                    ratio = vols[-1] / avg_prior
                    volume_score = max(0.0, min(1.0, (ratio - 0.5) / 1.5))
        except Exception:
            pass  # missing/short bar history — keep the neutral default
        breakdown["volume_surge"] = round(volume_score, 2)

        weights = {"breakout_strength": 0.4, "vwap_alignment": 0.3, "volume_surge": 0.3}
        confidence = round(100 * (
            weights["breakout_strength"] * breakout_score +
            weights["vwap_alignment"]    * vwap_score +
            weights["volume_surge"]      * volume_score
        ), 1)
        breakdown["weights"] = weights
        return confidence, breakdown

    def _pause_for_confirmation(self, direction: str, trigger_price: float,
                                 contract: dict, qty: int, effective_profile: dict,
                                 conflict_context: dict | None = None,
                                 require_confirm: bool = False,
                                 gate_snapshot: dict | None = None,
                                 watch_deadline: Optional[tuple] = None):
        """
        Instead of submitting the order, persist the candidate trade, push a
        notification, and stream the live premium so the user can Enter or
        Skip from the app. Called from _enter_trade in place of _execute_entry
        when either self.confirm_entry is True, or conflict_context is set
        (another engine already holds this ticker+direction open — see
        _find_ticker_conflict).
        """
        confidence, breakdown = self._compute_confidence(direction, trigger_price)
        entry_estimate = contract["ask"]
        hard_stop, tp1, tp2 = compute_exit_levels(entry_estimate, effective_profile)
        # 0.8.08: no timer expiry (see PENDING_CONFIRMATION_NO_EXPIRY).
        # The wait ends only on user Approve/Skip, price rejection back
        # into ORB range, or session end.
        expires_at = PENDING_CONFIRMATION_NO_EXPIRY

        payload = {
            "strategy_id":          self.strategy_id,
            "ticker":               self.ticker,
            "profile":              self.profile_key,
            # This strategy's OWN account mode — distinct from
            # conflict_context.paper_mode below, which describes the OTHER
            # (conflicting) position's mode. Previously omitted entirely, so
            # the only Paper/Live tag ever visible on the confirmation card
            # was the conflicting position's — easy to misread as describing
            # this strategy itself (2026-07-30: a PAPER strategy's card only
            # showed "(Live)" from a conflicting LIVE position, with nothing
            # indicating the strategy asking for confirmation was Paper).
            "paper_mode":           self.paper,
            "direction":            direction,
            "contract_symbol":      contract["symbol"],
            "strike":               contract["strike"],
            "qty":                  qty,
            "trigger_price":        trigger_price,
            "entry_estimate":       entry_estimate,
            "confidence":           confidence,
            "confidence_breakdown": breakdown,
            "effective_profile":    effective_profile,
            "hard_stop":            hard_stop,
            "tp1":                  tp1,
            "tp2":                  tp2,
            "expires_at":           expires_at.isoformat(),
        }
        # Only included when set — added as a nullable column via the
        # 2026-07-24 migration. Omitting the key entirely (rather than
        # sending it as None) means an ordinary confirm_entry pause (which
        # never sets this) keeps working unchanged even before that
        # migration has been applied to a given environment; only a
        # ticker-conflict pause needs the column to actually exist.
        if conflict_context is not None:
            payload["conflict_context"] = conflict_context
        row = self.logger.create_pending_confirmation(payload)
        if row is None:
            if require_confirm:
                # Composite MODERATE: the score alone isn't enough to enter
                # unattended — never fall back to entering directly.
                self.debug.emit("ERROR",
                    "Confirmation persist failed — skipping entry (composite MODERATE, fail-closed)")
                return
            if conflict_context is not None:
                # Fail CLOSED here, unlike the opt-in confirm_entry case below —
                # this pause exists specifically to prevent stacking duplicate
                # directional exposure; falling back to entering anyway would
                # defeat the entire point in exactly the failure case where it
                # matters most. Skip the signal instead and let the next one
                # (or the user, manually) decide.
                self.debug.emit("ERROR",
                    "Confirmation persist failed — skipping entry (ticker conflict, fail-closed)")
                return
            # Ordinary confirm_entry opt-in: don't strand the signal where the
            # user can never approve it. Fall back to entering directly, same
            # as if confirm_entry were off.
            self.debug.emit("ERROR", "Confirmation persist failed — entering without confirmation")
            self._execute_entry(direction, contract, qty, effective_profile, self.fib_levels,
                                gate_snapshot=gate_snapshot, trigger_price=trigger_price)
            return

        self._pending_confirmation = {
            **row,
            "_contract":          contract,
            "_qty":               qty,
            "_effective_profile": effective_profile,
            # In-memory only (never a DB column): the decision-time gate
            # snapshot, carried to _execute_entry if the user approves.
            "_gate_snapshot":      gate_snapshot,
        }
        if require_confirm:
            # MODERATE path only (not the confirm_entry opt-in, not a ticker
            # conflict) — and, since 0.8.08, the confirmation-mode
            # STRONG-below-10 path: this confirmation may auto-enter — the
            # gate is re-checked on each 1-min close while it is pending,
            # and it auto-enters once the gate reaches the full bar
            # (STRONG in normal mode, +10 + 10 closes in confirmation
            # mode). There is no expiry anymore (0.8.08): the wait ends
            # only on user Approve/Skip, price rejection into ORB range,
            # or session end. _watch_deadline is the confirmed watch's
            # (expires_at, expiry_reason), kept for the record.
            self._pending_confirmation["_auto_enter"] = True
            self._pending_confirmation["_watch_deadline"] = watch_deadline

        if self.stream_manager:
            self.stream_manager.subscribe(contract["symbol"], self._on_pending_quote)

        self.debug.emit("INFO",
            f"Entry paused for confirmation — {direction} {contract['symbol']} "
            f"confidence={confidence:.0f} — no expiry, waits for your response or a price rejection"
            + (" (ticker conflict)" if conflict_context else ""))
        self.notifier.notify_confirm_entry(
            ticker=self.ticker,
            direction=direction,
            profile_key=self.profile_key,
            confidence=confidence,
            contract=contract,
            pending_id=row["id"],
            expires_in_min=None,
            paper_mode=self.paper,
            conflict_context=conflict_context,
        )

    def _enter_pending(self, pc: dict, overrides: dict | None, status: str) -> None:
        """
        Execute a paused entry. Caller must hold _tick_lock.

        `status` is the terminal pending-confirmation status: APPROVED for a
        user tap, AUTO_ENTERED for the auto-enter paths (the gate reached
        the full bar while waiting). `overrides` is the user-edited
        qty/stop/floor from the confirm card, or None for an auto-enter
        (no user edits exist there).
        """
        contract          = pc["_contract"]
        qty               = pc["_qty"]
        effective_profile = pc["_effective_profile"]
        direction         = pc["direction"]

        # qty is an entry-time decision (how many contracts the order
        # itself buys), not a post-fill exit-level tweak like hard_stop/
        # tp1/tp2 — pulled out of `overrides` here, before _execute_entry,
        # rather than left for the apply_overrides() call below (which
        # only knows about exit levels).
        if overrides and overrides.get("qty") is not None:
            try:
                requested_qty = int(overrides.pop("qty"))
                if requested_qty > 0:
                    qty = requested_qty
                else:
                    self.debug.emit("WARN",
                        f"Approve requested qty={requested_qty} (must be > 0) — "
                        f"using original qty={qty} instead")
            except (TypeError, ValueError):
                self.debug.emit("WARN",
                    f"Approve requested a non-numeric qty override — using "
                    f"original qty={qty} instead")

        # Stop type, floor and breakeven grace chosen on the confirm card
        # (2026-10-02 — set at entry, not hand-armed afterward). Merged into
        # the effective profile BEFORE the order so the trade's persisted
        # profile snapshot carries them through a restart.
        if overrides:
            effective_profile = dict(effective_profile)
            try:
                if "sl_grace_minutes" in overrides:
                    from services.strategy.profiles import grace_fields_for_minutes
                    raw = overrides.pop("sl_grace_minutes")
                    effective_profile.update(grace_fields_for_minutes(int(raw) if raw is not None else None))
                if overrides.get("sl_outer_floor_pct") is not None:
                    pct = float(overrides.pop("sl_outer_floor_pct"))
                    if 0.05 <= pct <= 0.99:
                        effective_profile.update(sl_outer_floor_pct=pct, sl_floor_custom=True,
                                                 sl_floor_enabled=True)
                if overrides.get("be_grace_seconds") is not None:
                    secs = int(overrides.pop("be_grace_seconds"))
                    if 0 <= secs <= 120:
                        effective_profile["be_grace_seconds"] = secs
            except (TypeError, ValueError) as e:
                self.debug.emit("WARN", f"Confirm-entry stop/floor/grace override ignored ({e})")

        if self.stream_manager:
            self.stream_manager.unsubscribe(contract["symbol"], self._on_pending_quote)

        self.debug.emit("SUCCESS",
            f"Confirmation {'approved by user' if status == 'APPROVED' else 'auto-entered — gate STRONG'}"
            f" — entering {direction} {contract['symbol']}")
        try:
            self._execute_entry(direction, contract, qty, effective_profile, self.fib_levels,
                                gate_snapshot=pc.get("_gate_snapshot"),
                                trigger_price=pc.get("trigger_price"))
        except Exception:
            # Either the order itself failed (broker rejection — nothing
            # happened, safe to mark EXPIRED) or a downstream step in
            # _execute_entry raised AFTER the order already filled
            # (self.trade_taken flips True before logging/notifying) — in
            # that case a real trade IS open, so the confirmation's audit
            # trail should say APPROVED/AUTO_ENTERED, not EXPIRED. Either way,
            # clear _pending_confirmation so this engine isn't stuck refusing
            # every future signal (_enter_trade's guard blocks while it's
            # set), then let the error surface to the caller.
            self._resolve_pending(status if self.trade_taken else "EXPIRED")
            raise

        if overrides and self.exit_manager:
            try:
                self.exit_manager.apply_overrides(
                    hard_stop=overrides.get("hard_stop"),
                    tp1=overrides.get("tp1"),
                    tp2=overrides.get("tp2"),
                )
            except ValueError as e:
                self.debug.emit("WARN",
                    f"Confirmation SL/TP override rejected post-fill ({e}) — "
                    "using profile-computed defaults instead")

        self._resolve_pending(status)

    def _pending_session_bounds_reason(self, pc: dict,
                                         now: Optional[datetime] = None) -> Optional[str]:
        """Reason a pending confirmation must not execute now, or None.

        0.8.08 removed the 5-minute expiry, so a confirmation can sit open
        for hours — the old TTL used to reject a late approval for free.
        The session bounds are the replacement (CodeRabbit PR #129 T2): a
        pending entry may only execute while its breakout window is still
        open (ORB close + profile breakout_time_limit_min — the same window
        that bounds a fresh signal in _process_tick, and the same deadline
        the confirmed gate watch retains), the session hasn't been skipped,
        and the session hasn't ended (16:00 ET, same definition as
        expire_pending_if_stale). A confirmation created on a prior session
        is out of bounds too. Checked before both a manual approval and
        an auto-enter. `now` is a clock-injection seam for tests; callers
        pass nothing and the wall clock is used."""
        if self.session_skipped:
            return "session skipped"
        now_et = now or datetime.now(ET)
        created = pc.get("created_at")
        try:
            created_dt = datetime.fromisoformat(created) if created else now_et
        except (TypeError, ValueError):
            created_dt = now_et
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=ET)
        if created_dt.astimezone(ET).date() < now_et.date():
            return "created on a prior session"
        if now_et.hour >= 16:
            return "session ended"
        if not self.bypass_breakout_window:
            orb_close = now_et.replace(hour=9, minute=45, second=0, microsecond=0)
            limit_min = self.profile.get("breakout_time_limit_min", 45)
            deadline = orb_close + timedelta(minutes=limit_min)
            if now_et > deadline:
                return f"breakout window ended {deadline.strftime('%H:%M ET')}"
        return None

    def approve_pending_entry(self, pending_id: str,
                               overrides: dict | None = None,
                               now: Optional[datetime] = None) -> dict:
        """
        User tapped Enter in the confirmation modal. Submits the order using the
        exact contract/profile already shown to the user (qty defaults to what
        was shown too, unless the user changed it in the modal — see the
        "qty" key in overrides), then applies any user-edited SL/TP1/TP2 on top
        of the real fill.

        NOTE: guarded by _tick_lock so a near-simultaneous approve+skip (or
        approve racing the expiry sweep) can't both act on the same pending row.
        `now` is a clock-injection seam for tests (see
        _pending_session_bounds_reason); the route passes nothing.
        """
        with self._tick_lock:
            pc = self._pending_confirmation
            if not pc or pc["id"] != pending_id:
                self.debug.emit("WARN",
                    f"Approve requested for pending {pending_id} but no matching "
                    "confirmation is open — already resolved or expired")
                return {"status": "error", "message": "No matching pending confirmation"}
            if _pending_expired(pc):
                self.debug.emit("WARN",
                    f"Approve requested for {pc['direction']} {pc['contract_symbol']} "
                    "but the confirmation had already expired")
                self._resolve_pending("EXPIRED")
                return {"status": "error", "message": "Confirmation expired"}
            bounds_reason = self._pending_session_bounds_reason(pc, now=now)
            if bounds_reason:
                self.debug.emit("WARN",
                    f"Approve requested for {pc['direction']} {pc['contract_symbol']} "
                    f"but the confirmation is out of bounds ({bounds_reason})")
                self._resolve_pending("EXPIRED")
                return {"status": "error",
                        "message": f"Confirmation expired — {bounds_reason}"}

            self._enter_pending(pc, overrides, "APPROVED")
            return {"status": "ok"}

    def _auto_enter_pending(self, now: Optional[datetime] = None) -> bool:
        """
        Enter a MODERATE pending confirmation without user input: the gate
        strengthened to STRONG and the move confirmed (2 consecutive STRONG
        closes, rule 2a/2c of the 2026-11-12 confirm-first auto-enter spec).
        Caller must hold _tick_lock. Returns True if an entry executed.
        `now` is a clock-injection seam for tests (see
        _pending_session_bounds_reason); the re-check worker passes nothing.
        """
        pc = self._pending_confirmation
        if not pc or not pc.get("_auto_enter"):
            return False
        if _pending_expired(pc):
            return False  # expired — the sweep owns expiry now
        # Session bounds (CodeRabbit PR #129 T2): the window that bounds a
        # fresh signal bounds an auto-enter too — unlike a ticker conflict
        # (below), which can clear, a passed window never re-opens, so
        # resolve EXPIRED instead of leaving the row open.
        bounds_reason = self._pending_session_bounds_reason(pc, now=now)
        if bounds_reason:
            self.debug.emit("INFO",
                f"Auto-enter blocked — {bounds_reason} — expiring "
                f"{pc['direction']} {pc['contract_symbol']}")
            self._resolve_pending("EXPIRED")
            return False
        # After-loss done-for-day (0.8.18): the latch never re-opens this
        # session, so expire the confirmation instead of leaving it to
        # re-check every bar (and _execute_entry would refuse it anyway).
        if account_risk.after_loss_latched(self.paper):
            self.debug.emit("INFO",
                "Auto-enter blocked — after-loss done-for-day — expiring "
                f"{pc['direction']} {pc['contract_symbol']}")
            self._resolve_pending("EXPIRED")
            return False
        # R7: a ticker conflict arising during the confirmation window must
        # block unattended entry. Leave the row open for the user — the
        # expiry sweep owns the expiry (spec §6: conflict pauses die on
        # expiry; do NOT auto-resolve as EXPIRED here).
        if self._find_ticker_conflict(pc["direction"]) is not None:
            self.debug.emit("INFO",
                f"Auto-enter blocked — ticker conflict on {pc['direction']} "
                f"{pc['contract_symbol']} — leaving confirmation open")
            return False
        self._enter_pending(pc, overrides=None, status="AUTO_ENTERED")
        return True

    def skip_pending_entry(self, pending_id: str) -> dict:
        """
        User tapped Skip — decline this specific signal. The engine keeps
        listening for a later breakout/reversal the same session (same as any
        other declined/timed-out entry attempt).
        """
        with self._tick_lock:
            pc = self._pending_confirmation
            if not pc or pc["id"] != pending_id:
                self.debug.emit("WARN",
                    f"Skip requested for pending {pending_id} but no matching "
                    "confirmation is open — already resolved or expired")
                return {"status": "error", "message": "No matching pending confirmation"}

            self.debug.emit("INFO", f"Confirmation skipped — {pc['direction']} {pc['contract_symbol']}")
            self._resolve_pending("SKIPPED")
            return {"status": "ok"}

    def expire_pending_if_stale(self, now: Optional[datetime] = None) -> bool:
        """
        Called by the periodic sweep (pg_cron → POST /pending-confirmations/sweep).
        Returns True if a stale confirmation was found and expired.

        0.8.08: there is no timer expiry anymore — a pending confirmation
        waits until the user approves/skips, the price rejects back into
        ORB range (checked per-bar in _on_bar_pending_confirmation), or
        the session ends. This sweep is only the session-end safety net:
        it expires a confirmation still open after the 4:00 PM ET close
        (or one created on a prior day), so a stale PENDING row never
        survives overnight. A user Skip still kills the wait immediately,
        no re-arm — there is no expiry to re-arm from.

        `now` is a clock-injection seam for tests (CodeRabbit PR #129 T4):
        the sweep passes nothing and the wall clock is used. Without it the
        no-timer tests — which assert a 10-minute-old confirmation survives
        — fail whenever the suite runs after 4:00 PM ET.
        """
        with self._tick_lock:
            pc = self._pending_confirmation
            if not pc:
                return False
            now_et = now or datetime.now(ET)
            created = pc.get("created_at")
            try:
                created_dt = datetime.fromisoformat(created) if created else now_et
            except (TypeError, ValueError):
                created_dt = now_et
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=ET)
            created_et = created_dt.astimezone(ET)
            session_ended = (
                now_et.date() > created_et.date()
                or (now_et.date() == created_et.date() and now_et.hour >= 16)
            )
            if not session_ended:
                return False
            self.debug.emit("WARN",
                f"Confirmation expired at session end — {pc['direction']} {pc['contract_symbol']}")
            self._resolve_pending("EXPIRED")
            return True

    def _resolve_pending(self, status: str):
        """
        Common teardown for approve/skip/expire: unsubscribe the preview stream,
        persist the terminal status, and clear in-memory state. Caller must
        already hold _tick_lock.
        """
        pc = self._pending_confirmation
        if not pc:
            return
        if self.stream_manager:
            try:
                self.stream_manager.unsubscribe(pc["contract_symbol"], self._on_pending_quote)
            except Exception:
                pass
        self.logger.update_pending_confirmation(pc["id"], {
            "status":      status,
            "resolved_at": datetime.now(ET).isoformat(),
        })
        self._pending_confirmation = None
        self._pending_last_price = None
        # Every terminal state starts the next setup at zero (0.8.08: the
        # EXPIRED_REARMED / re-arm path is gone with the TTL — there is no
        # expiry to re-arm from, so no streak survives a resolve).
        self._reset_auto_enter_streak()

    def _beyond_breakout_level(self, direction: str, close: float) -> bool:
        """True when the bar closed on the trade's side of the ORB level."""
        level = self.orh if direction == "CALL" else self.orl
        if level is None:
            return False
        return close > level if direction == "CALL" else close < level

    def _auto_enter_streak_count(self, direction: str, strong: bool) -> int:
        """Consecutive STRONG closes with price beyond the breakout level, for
        the auto-enter paths. Caller must hold _tick_lock."""
        s = self._auto_enter_streak
        if s["direction"] != direction:
            s.update(direction=direction, count=0)
        s["count"] = s["count"] + 1 if strong else 0
        return s["count"]

    def _expire_pending_for_after_loss(self) -> None:
        """Resolve an open pending confirmation EXPIRED because the
        after-loss done-for-day latch is set (0.8.18). Caller holds
        _tick_lock. No-op without a pending confirmation."""
        pc = self._pending_confirmation
        if not pc:
            return
        self.debug.emit(
            "INFO",
            "Pending confirmation expired — after-loss done-for-day — "
            f"{pc.get('direction')} {pc.get('contract_symbol')}")
        self._resolve_pending("EXPIRED")

    def _reset_auto_enter_streak(self) -> None:
        """Zero the STRONG-close streak (setup ended, skipped, or entered)."""
        self._auto_enter_streak.update(direction=None, count=0)

    def _on_pending_quote(self, mid: float):
        """
        Streams the live premium (and a recomputed SL/TP1/TP2 preview) for a
        contract awaiting user confirmation — fans out over the same
        /ws/strategy/<id>/live socket used for open positions, under a distinct
        message type. Deliberately a separate callback from _on_stream_quote
        (rather than subscribing that one early) so approving never risks
        double-subscribing the same callback — OptionStreamManager.subscribe()
        appends without de-duplication, which would otherwise fire every tick
        twice once _execute_entry does its own normal post-entry subscribe.
        """
        if not self._pending_confirmation:
            return
        self._pending_last_price = mid
        self._publish_live("pending_price_update", self._build_pending_payload)

    def _build_pending_payload(self) -> "str | None":
        """pending_price_update JSON from the CURRENT pending state (built at
        send time, so a throttled/trailing send never carries a stale price)."""
        import json as _json
        pc = self._pending_confirmation
        mid = self._pending_last_price
        if not pc or mid is None:
            return None
        hard_stop, tp1, tp2 = compute_exit_levels(mid, pc["_effective_profile"])
        return _json.dumps({
            "type":              "pending_price_update",
            "pending_id":        pc["id"],
            "contract":          pc["contract_symbol"],
            "mid_price":         round(mid, 4),
            "hard_stop_preview": round(hard_stop, 4),
            "tp1_preview":       round(tp1, 4),
            "tp2_preview":       round(tp2, 4) if tp2 is not None else None,
        })

    # ── Live WebSocket fan-out (throttled) ─────────────────────────────────────

    def _register_live_client(self, q) -> None:
        """Append a WS client queue and seed it with the latest cached payload
        per throttled kind, so a client connecting mid-session doesn't sit
        silent until the next price change. Lock order (_live_push_lock →
        _live_clients_lock) matches _send_live; never nest the reverse."""
        with self._live_push_lock:
            cached = [st.get("last") for st in self._live_push.values() if st.get("last")]
            with self._live_clients_lock:
                self._live_clients.append(q)
                for payload in cached:
                    try:
                        q.put_nowait(payload)
                    except Exception:
                        pass

    def _publish_live(self, kind: str, build) -> None:
        """
        Throttled fan-out of a coalescible message `kind` (price/pending
        updates): at most one per LIVE_PUSH_MIN_INTERVAL_S; ticks inside the
        window schedule ONE trailing send, which builds from the state current
        at send time. Nothing is built when nobody is listening.
        """
        if not self._live_clients:
            return
        now = time.monotonic()
        with self._live_push_lock:
            st = self._live_push.setdefault(kind, {"at": float("-inf"), "last": None, "timer": None})
            wait = st["at"] + LIVE_PUSH_MIN_INTERVAL_S - now
            if wait > 0:
                if st["timer"] is None:
                    t = threading.Timer(wait, self._flush_live, args=(kind, build))
                    t.daemon = True
                    st["timer"] = t
                    t.start()
                return
            # Immediate send: claim and cancel any outstanding trailing timer
            # first, so it can't fire a duplicate milliseconds later.
            timer = st["timer"]
            st["timer"] = None
            st["at"] = now
        if timer is not None:
            timer.cancel()
        self._send_live(kind, build)

    def _flush_live(self, kind: str, build) -> None:
        with self._live_push_lock:
            st = self._live_push.get(kind)
            if st is not None:
                st["timer"] = None
                st["at"] = time.monotonic()
        self._send_live(kind, build)

    def _send_live(self, kind: str, build) -> None:
        # Capture the position generation before building: if the position
        # closes while the payload is being built, the stale update is dropped
        # below instead of landing after `position_closed`. getattr guards
        # engines constructed without __init__ (tests).
        gen = getattr(self, "_position_gen", 0)
        try:
            payload = build()
        except Exception as ex:
            logger.debug("[ORBEngine] live %s build failed: %s", kind, ex)
            return
        if payload is None:
            return
        with self._live_push_lock:
            with self._live_clients_lock:
                if gen != getattr(self, "_position_gen", 0):
                    return  # position closed mid-build — drop the stale update
                st = self._live_push.setdefault(kind, {"at": time.monotonic(), "last": None, "timer": None})
                if payload == st["last"]:
                    return  # unchanged — nothing new to show
                st["last"] = payload
                for q in list(self._live_clients):
                    try:
                        q.put_nowait(payload)
                    except Exception:
                        pass

    # ── Manual / conviction entry ───────────────────────────────────────────────

    def submit_manual_trade(self, direction: str, contract_symbol: str,
                            qty: int | None = None, profile_key: str | None = None,
                            exit_overrides: dict | None = None,
                            bypass_stream_check: bool = False) -> dict:
        """
        Immediately submit a conviction trade for a user-chosen 0DTE contract,
        skipping the breakout wait / sentiment filters. Exits are managed
        by the chosen profile (premium-based TP/SL), exactly like an auto trade.

        Returns {"status": "ok"|"error"|"stream_unavailable", "message": ...}.
        Called by the POST /strategy/configs/<id>/immediate-trade route.

        bypass_stream_check=True is the "Blind Entry" path: the client already
        saw a "stream_unavailable" response (with the last REST-polled
        bid/ask) and the user explicitly confirmed entering anyway, so the
        8s websocket-tick wait is skipped entirely and entry proceeds off the
        REST quote already resolved below.
        """
        direction = (direction or "").upper()
        if direction not in ("CALL", "PUT"):
            return {"status": "error", "message": "direction must be CALL or PUT"}
        if self.trade_taken:
            return {"status": "error",
                    "message": "A position is already open for this strategy"}

        # Check the market clock before doing any quote/stream work — outside
        # regular trading hours, Alpaca will reject the order anyway, but only
        # after the (up to 8s) stream-verify wait and with a raw, unfriendly
        # error message. Failing this check open (continue on error) since
        # it's a UX nicety, not a safety guard — verify_stream still gates entry.
        try:
            clock = self.trading_client.get_clock()
            if not clock.is_open:
                msg = "Market is closed — immediate trades are only available during regular trading hours (9:30 AM–4:00 PM ET)"
                self.debug.emit("WARN", f"Manual trade blocked — {msg}")
                return {"status": "error", "message": msg}
        except Exception as e:
            logger.debug("[ORBEngine] market clock check failed, continuing: %s", e)

        # Cutoff moved from 3:00 PM to 4:05 PM ET at the user's request — that's
        # after the 4:00 PM market close, so combined with the is_open check
        # above this no longer blocks anything during regular trading hours.
        # Was originally a 30-min pre-close cutoff (2026-07-06 daily review
        # recommendation #4, 0DTE theta/gamma risk); left in place rather than
        # removed in case a tighter cutoff is wanted again later.
        now_et = datetime.now(ET)
        cutoff = now_et.replace(hour=16, minute=5, second=0, microsecond=0)
        if now_et >= cutoff:
            msg = "Manual trades are disabled after 4:05 PM ET"
            self.debug.emit("WARN", f"Manual trade blocked — {msg}")
            return {"status": "error", "message": msg}

        effective_profile = self.profile
        effective_profile_key = self.profile_key
        if profile_key and profile_key != self.profile_key:
            try:
                effective_profile = get_profile(profile_key, exit_overrides)
                effective_profile_key = profile_key
            except Exception:
                return {"status": "error", "message": f"Unknown profile {profile_key}"}
        elif exit_overrides:
            effective_profile = get_profile(self.profile_key, exit_overrides)

        qty = int(qty) if qty else effective_profile["qty_contracts"]
        self.debug.emit("INFO", f"Manual trade requested — {direction} {contract_symbol} "
                                f"qty={qty} profile={profile_key or self.profile_key}")

        # Resolve the chosen contract's live quote + metadata.
        self.debug.emit("INFO", f"Fetching live quote for {contract_symbol} ...")
        contract = self._resolve_contract(contract_symbol, direction)
        if not contract:
            self.debug.emit("ERROR", f"Manual trade blocked — could not price {contract_symbol}")
            return {"status": "error", "message": f"Could not fetch a quote for {contract_symbol}"}
        self.debug.emit("INFO", f"Contract priced — {contract['symbol']} "
                                f"ask=${contract['ask']:.2f} bid=${contract['bid']:.2f}")

        # Use the engine's ORB/fib if armed, else synthesize from the underlying so
        # ExitManager (premium-based) has the orh/orl + fib targets it expects.
        if self.orh and self.orl and self.fib_levels:
            fib_levels = self.fib_levels
        else:
            anchor = self._get_underlying_price() or contract["strike"]
            fib_levels = self._synthetic_fib_levels(anchor)

        # Capital guard (reduce qty / block) — reuse the same affordability math.
        ask = contract["ask"]
        acct = self.get_account_info()
        if acct:
            buying_power = acct["options_buying_power"]
            required = qty * ask * 100
            if required > buying_power:
                affordable = int(buying_power / (ask * 100))
                if affordable < 1:
                    msg = f"Insufficient capital — need ${required:.0f}, have ${buying_power:.0f}"
                    self.debug.emit("ERROR", f"Manual trade blocked — {msg}")
                    return {"status": "error", "message": msg}
                self.debug.emit("WARN", f"Manual trade — reducing qty {qty}→{affordable} (capital)")
                qty = affordable
            else:
                self.debug.emit("INFO",
                    f"Capital OK — ask=${ask:.2f} qty={qty} cost=${required:.0f} "
                    f"buying_power=${buying_power:.0f}")

        # Verify the option can be streamed (same blind-trade guard as auto entry)
        # — but only for 0DTE. That guard exists because a 0DTE contract's price
        # can move fast enough that entering without a live tick is genuinely
        # blind; a multi-day swing/LEAPS hold has no such urgency, and a lower-
        # volume far-dated contract may simply not print a WS tick within 8s
        # even though it's perfectly tradeable off the REST snapshot bid/ask
        # already fetched above. Gating swing entries on this blocked every one
        # of them with "Real-time stream unavailable" (2026-07-17 incident) even
        # though the stream is still subscribed normally right after entry, for
        # ongoing exit management, regardless of this pre-check.
        try:
            _, expiry_str = self._parse_occ_symbol(contract["symbol"])
            days_to_expiry = (
                datetime.strptime(expiry_str, "%Y-%m-%d").date() - datetime.now(ET).date()
            ).days
        except Exception:
            days_to_expiry = 0  # unparseable — treat as 0DTE, the stricter/safer default
        is_zero_dte = days_to_expiry <= 0

        if is_zero_dte and self.stream_manager and not bypass_stream_check:
            self.debug.emit("INFO",
                f"Verifying stream for {contract['symbol']} (timeout=8s) ...")
            if not self.stream_manager.verify_stream(contract["symbol"], timeout=8.0):
                msg = f"Real-time stream unavailable for {contract['symbol']}"
                self.debug.emit("WARN", f"Manual trade held for blind-entry confirmation — {msg} "
                                        f"(last polled ask=${contract['ask']:.2f} bid=${contract['bid']:.2f})")
                return {
                    "status":     "stream_unavailable",
                    "message":    msg,
                    "contract":   contract["symbol"],
                    "last_price": contract["ask"],
                    "bid":        contract["bid"],
                    "ask":        contract["ask"],
                    "qty":        qty,
                }
            self.debug.emit("INFO", f"Stream verified for {contract['symbol']}")
        elif is_zero_dte and bypass_stream_check:
            self.debug.emit("WARN",
                f"Blind entry confirmed by user — proceeding without live stream for "
                f"{contract['symbol']} (last polled ask=${contract['ask']:.2f} bid=${contract['bid']:.2f})")

        try:
            self._execute_entry(direction, contract, qty, effective_profile, fib_levels,
                                manual=True, profile_key_override=effective_profile_key)
        except Exception as e:
            self.debug.emit("ERROR", f"Manual trade blocked — order submission failed: {e}")
            return {"status": "error", "message": f"Order submission failed: {e}"}
        return {"status": "ok", "message": f"Entered {direction} {contract['symbol']} qty={qty}",
                "contract": contract["symbol"], "qty": qty, "trade_id": self.active_trade_id}

    def _resolve_exit_premium(self, order, mid_fallback: float) -> float:
        """Return the actual Alpaca fill price for a sell order, falling back to stream mid."""
        import time as _time
        try:
            fp = getattr(order, "filled_avg_price", None)
            if fp and float(fp) > 0:
                return float(fp)
            _time.sleep(0.5)
            refreshed = self.trading_client.get_order_by_id(str(order.id))
            fp = getattr(refreshed, "filled_avg_price", None)
            if fp and float(fp) > 0:
                return float(fp)
        except Exception as e:
            logger.debug("[ORBEngine] _resolve_exit_premium fallback: %s", e)
        return mid_fallback

    def _resolve_entry_premium(self, order, ask_fallback: float) -> float:
        """
        Return the best entry premium to anchor TP/SL to.

        Alpaca fills market options orders immediately (paper + live). The
        submitted Order object often already has `filled_avg_price`. If not (the
        order is still pending at API-return time), we poll once with a short
        delay, then fall back to the pre-order ask so the trade is never blocked.
        """
        import time as _time
        try:
            fp = getattr(order, "filled_avg_price", None)
            if fp and float(fp) > 0:
                return float(fp)
            # Give Alpaca up to ~1 s to fill (options market orders are near-instant).
            _time.sleep(0.5)
            refreshed = self.trading_client.get_order_by_id(str(order.id))
            fp = getattr(refreshed, "filled_avg_price", None)
            if fp and float(fp) > 0:
                return float(fp)
        except Exception as e:
            logger.debug("[ORBEngine] _resolve_entry_premium fallback: %s", e)
        return ask_fallback

    def _get_underlying_price(self) -> float | None:
        """
        Best-effort underlying price for logging/fib-anchor purposes.

        `_last_underlying_price` is only populated once the hub has pushed at
        least one bar for this ticker; a manual trade fired before that first
        bar arrives would otherwise log `underlying_price_entry=None` and fall
        back to the contract strike as the fib anchor (2026-07-06 daily review
        recommendation #5). Falls back to a live REST quote in that case.
        """
        if self._last_underlying_price is not None:
            return self._last_underlying_price
        try:
            from alpaca.data.requests import StockLatestTradeRequest
            trades = self.stock_client.get_stock_latest_trade(
                StockLatestTradeRequest(symbol_or_symbols=self.ticker)
            )
            trade = trades.get(self.ticker)
            return float(trade.price) if trade and trade.price else None
        except Exception as e:
            logger.warning("[ORBEngine] Live underlying price fallback failed for %s: %s", self.ticker, e)
            return None

    def _resolve_contract(self, contract_symbol: str, direction: str) -> dict | None:
        """
        Build a contract dict ({symbol, strike, expiry, ask, bid}) for a chosen
        option symbol by fetching its latest quote. Strike/expiry are parsed from
        the OCC symbol so a trade can be logged without a chain lookup.
        """
        try:
            from alpaca.data.requests import OptionLatestQuoteRequest
            quotes = self.option_client.get_option_latest_quote(
                OptionLatestQuoteRequest(symbol_or_symbols=contract_symbol)
            )
            quote = quotes.get(contract_symbol)
            if not quote or not quote.ask_price:
                return None
            strike, expiry = self._parse_occ_symbol(contract_symbol)
            return {
                "symbol": contract_symbol,
                "strike": strike,
                "expiry": expiry,
                "ask":    float(quote.ask_price),
                "bid":    float(quote.bid_price or 0),
            }
        except Exception as e:
            logger.error("[ORBEngine] _resolve_contract failed for %s: %s", contract_symbol, e)
            return None

    @staticmethod
    def _parse_occ_symbol(symbol: str) -> tuple:
        """Parse strike (float) and expiry (YYYY-MM-DD) from an OCC option symbol.
        Format: <ROOT><YYMMDD><C|P><strike*1000, 8 digits>. Falls back to (0.0, today).
        """
        from datetime import date as _date
        try:
            body = symbol[-15:]                       # YYMMDD + C/P + 8-digit strike
            yy, mm, dd = body[0:2], body[2:4], body[4:6]
            strike = int(body[7:15]) / 1000.0
            expiry = f"20{yy}-{mm}-{dd}"
            return strike, expiry
        except Exception:
            return 0.0, str(_date.today())

    def _synthetic_fib_levels(self, anchor: float) -> dict:
        """
        Build a minimal fib_levels dict for a manual trade with no real ORB. Uses a
        small symmetric band around the underlying so ExitManager (which only reads
        orh/orl) and the trade log have sane values. Exits remain premium-based.
        """
        band = max(anchor * 0.002, 0.05)              # ~0.2% band, floored
        orh, orl = anchor + band, anchor - band
        r = orh - orl
        return {
            "up_1.0": orh + r, "up_1.618": orh + r * 1.618, "up_2.618": orh + r * 2.618,
            "dn_1.0": orl - r, "dn_1.618": orl - r * 1.618, "dn_2.618": orl - r * 2.618,
            "mid": anchor, "orh": orh, "orl": orl,
        }

    # ── Exit ───────────────────────────────────────────────────────────────────

    def _handle_exit_action(self, action: dict, current_price: float,
                            current_option_price: float = None):
        """
        Execute a full or partial close based on the action dict returned by
        ExitManager.evaluate().  Updates qty_remaining and logs the exit.

        current_option_price is used for accurate P&L when available; falls back
        to action["current_premium"] then current_price (underlying) as last resort.

        NOTE: Called by on_price_tick immediately after ExitManager.evaluate(),
        which runs under self._tick_lock — a TP1/TP2 priced exit below spawns
        a background thread and returns immediately specifically so this call
        (and the lock its caller holds) doesn't block for the exit's up-to-10s
        price-seeking window; a hard stop on the remaining position (e.g. the
        runner after a TP1 partial) must still be able to fire while that's
        in flight.
        """
        if not action or action["type"] == "HOLD":
            return

        qty_to_close = action.get("qty", self.exit_manager.qty_remaining)
        closing_all  = qty_to_close >= self.exit_manager.qty_remaining
        # Preserve-one floor (runner-exempt confluence sale): however the
        # remaining quantity changes between evaluation and submission (a
        # ladder cancel can book a concurrent fill), never sell into the
        # final `preserve` contracts.
        preserve = int(action.get("preserve") or 0)
        em       = self.exit_manager
        reason   = action.get("reason", "")
        entry_p  = em.entry_premium
        opt_str  = f"${current_option_price:.2f}" if current_option_price is not None else "N/A"
        _tag = f"[{self.strategy_name} | {self.profile_key}]"
        self.debug.emit("INFO",
            f"{_tag} Exit triggered — {action['type']} reason={reason} "
            f"qty={qty_to_close} option_price={opt_str} "
            f"entry=${em.entry_premium:.2f} hard_stop=${em.hard_stop:.2f} "
            f"tp1=${em.tp1:.2f} tp2=${em.tp2:.2f}",
            {"action": action})

        contract_snapshot  = self.contract_symbol  # capture before any reset
        direction_snapshot = self.position          # capture before closing_all resets it

        ladder = getattr(self, "limit_orders", None)

        if reason in PRICE_SEEKING_REASONS:
            # Limit sell ladder: a TP only sells contracts that aren't already
            # resting at the user's own limit prices — the ladder IS their
            # take-profit plan for those.
            reserved = self._ladder_reserved()
            if reserved:
                available = em.qty_remaining - reserved
                if available <= 0:
                    self.debug.emit("INFO", f"{_tag} {reason} skipped — all {em.qty_remaining} "
                                            f"contract(s) have resting limit sells")
                    return
                qty_to_close = min(qty_to_close, available)
                closing_all = qty_to_close >= em.qty_remaining
            # Reserve the qty up front (see _reserve_exit_qty) so the engine's
            # own state already reflects "these contracts are spoken for"
            # before we spend up to 10s trying for a good fill off-thread.
            self._reserve_exit_qty(closing_all, contract_snapshot, qty_to_close)
            self._begin_priced_exit()
            try:
                threading.Thread(
                    target=self._run_priced_exit_and_finalize,
                    args=(action, contract_snapshot, direction_snapshot,
                          qty_to_close, closing_all, current_price, entry_p, None),
                    daemon=True, name=f"PricedExit-{contract_snapshot}",
                ).start()
            except Exception:
                self._end_priced_exit()
                raise
            return

        # ── Instant market order (HARD_STOP / BREAKEVEN_STOP / EOD_CLOSE /
        # RUNNER_TRAIL_STOP / CONSOLIDATION / LOW_VOLUME_EXIT) — speed matters
        # more than price here, there's no time to sample or wait. ─────────────

        # Limit sell ladder: a protective exit protects the WHOLE position
        # (decided 2026-10-12). Resting sells hold contracts at Alpaca, so a
        # market sell for them would be rejected — cancel the ladder first
        # (booking any fills that land meanwhile), then sell what's held.
        if ladder and ladder.has_working():
            unconfirmed = ladder.cancel_all(self._apply_ladder_fill_locked)
            if not self.trade_taken or not self.exit_manager or em.qty_remaining <= 0:
                self.debug.emit("INFO", f"{_tag} {reason}: limit sells filled the rest — nothing left to sell")
                return
            held_back = self._ladder_reserved() if unconfirmed else 0
            qty_to_close = (em.qty_remaining if closing_all else min(qty_to_close, em.qty_remaining)) - held_back
            if unconfirmed:
                self.debug.emit("WARN", f"{_tag} {reason}: {len(unconfirmed)} limit sell cancel(s) not "
                                        f"confirmed yet — selling {max(qty_to_close, 0)} now, the rest "
                                        f"as soon as they cancel")
                threading.Thread(target=self._stop_follow_through,
                                 args=(unconfirmed, action, current_price),
                                 daemon=True, name=f"StopFollowThrough-{contract_snapshot}").start()
            if qty_to_close <= 0:
                return
            closing_all = qty_to_close >= em.qty_remaining

        if preserve:
            qty_to_close = min(qty_to_close, max(0, em.qty_remaining - preserve))
            closing_all = False
            if qty_to_close <= 0:
                self.debug.emit("INFO", f"{_tag} {reason}: final runner preserved — "
                                        f"nothing left to sell above the floor")
                return

        order_ok   = False
        fill_order = None
        try:
            # Always submit an exact-qty SELL order rather than close_position().
            # close_position() would close the entire Alpaca position for the symbol,
            # which stomps on contracts owned by sibling engines on the same account
            # (e.g. two IWM strategies that both entered the same contract).
            order = MarketOrderRequest(
                symbol=contract_snapshot,
                qty=qty_to_close,
                side=OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
            )
            fill_order = self.trading_client.submit_order(order)
            self._reserve_exit_qty(closing_all, contract_snapshot, qty_to_close)
            order_ok = True
        except Exception as e:
            logger.error("[ORBEngine] Exit order failed: %s", e)
            self.debug.emit("ERROR", f"Exit order failed: {e}")

        if not order_ok:
            return
        # Broker accepted: only now is a confluence signal spent / an
        # expired SL grace finished (a rejection above retries next tick).
        try:
            em.on_exit_submitted(action)
        except Exception:
            logger.error("[ORBEngine] on_exit_submitted failed", exc_info=True)

        mid_price    = (action.get("current_premium") or current_option_price or current_price)
        exit_premium = self._resolve_exit_premium(fill_order, mid_price) if fill_order else mid_price
        self._finalize_exit(action, contract_snapshot, direction_snapshot,
                             qty_to_close, closing_all, current_price, exit_premium, entry_p)

    def _reserve_exit_qty(self, closing_all: bool, contract_symbol: str, qty: int):
        """
        Immediately reflects an in-flight exit in the engine's own state —
        decrementing qty_remaining (or fully closing out) — regardless of
        whether the actual broker fill has completed yet. For the instant
        market-order path this happens right after a successful submit; for
        a priced exit it happens BEFORE the up-to-10s price-seeking window so
        no other tick can act on the same contracts again meanwhile. See
        _reconcile_exit_shortfall for what undoes this if the priced exit
        ultimately sells fewer than `qty`.
        """
        if closing_all:
            self.exit_manager.update_qty(self.exit_manager.qty_remaining)
            self.trade_taken = False
            self.position    = None
            if self.stream_manager and contract_symbol:
                self.stream_manager.unsubscribe(contract_symbol, self._on_stream_quote)
            import json as _json
            _closed_msg = _json.dumps({"type": "position_closed"})
            with self._live_clients_lock:
                # Bump the position generation while holding the clients lock:
                # any _send_live that built its payload before this point sees
                # the mismatch and drops it instead of enqueueing after close.
                self._position_gen = getattr(self, "_position_gen", 0) + 1
                for _q in list(self._live_clients):
                    try:
                        _q.put_nowait(_closed_msg)
                    except Exception:
                        pass
        else:
            self.exit_manager.update_qty(qty)

    def _reconcile_exit_shortfall(self, shortfall: int, was_closing_all: bool,
                                   contract_symbol: str, direction_snapshot: str):
        """
        Restores `shortfall` contracts to tracking when a priced exit sells
        fewer than requested — e.g. the market fallback itself errored after
        the limit order and cancel. Rare, but the app's state must never
        claim fewer contracts are open than actually are at the broker.
        """
        if shortfall <= 0:
            return
        if was_closing_all:
            self.trade_taken = True
            self.position    = direction_snapshot
            self.exit_manager.qty_remaining = shortfall
            if self.stream_manager and contract_symbol:
                self.stream_manager.subscribe(contract_symbol, self._on_stream_quote)
        else:
            self.exit_manager.qty_remaining += shortfall
        logger.error("[ORBEngine] Priced exit for %s only sold part of the request — "
                     "%d contract(s) still open, restored to tracking",
                     contract_symbol, shortfall)
        self.debug.emit("ERROR", f"Priced exit for {contract_symbol} only partially filled — "
                                  f"{shortfall} contract(s) still open, restored to tracking")

    def _fetch_option_quote(self, symbol: str) -> tuple[float | None, float | None]:
        """Best-effort (bid, ask) snapshot for `symbol`. Never raises."""
        try:
            from alpaca.data.requests import OptionLatestQuoteRequest
            quotes = self.option_client.get_option_latest_quote(
                OptionLatestQuoteRequest(symbol_or_symbols=symbol)
            )
            q = quotes.get(symbol)
            if not q:
                return None, None
            bid = float(q.bid_price) if q.bid_price else None
            ask = float(q.ask_price) if q.ask_price else None
            return bid, ask
        except Exception as e:
            logger.debug("[ORBEngine] _fetch_option_quote failed for %s: %s", symbol, e)
            return None, None

    def _execute_priced_exit(self, qty_to_close: int, contract_symbol: str,
                              limit_price_override: float | None = None) -> dict:
        """
        Sells `qty_to_close` contracts of `contract_symbol`, seeking a good
        price instead of firing an instant market order.

        If `limit_price_override` is given (the user typed their own limit
        price), skips sampling and submits a limit order there directly.
        Otherwise samples the option's bid PRICE_SEEK_MIN_SAMPLES (4) times
        across PRICE_SEEK_SAMPLE_WINDOW_SEC (3s), submits a limit SELL at the
        best (highest) bid observed, and waits up to the remaining
        PRICE_SEEK_TOTAL_BUDGET_SEC (10s total) for it to fill. Whatever's
        still unfilled when that budget expires gets cancelled and
        market-sold immediately — the 10s bounds how long we'll *try* for a
        better price, never whether the position actually closes.

        Runs with no locking of its own — callers must have already reserved
        qty_to_close (e.g. via _reserve_exit_qty) before calling this, and
        must not call it while holding self._tick_lock (it can take up to
        ~10 real seconds).

        Returns {"filled_qty": int, "avg_fill_price": float | None,
        "order_ids": [str, ...]}. avg_fill_price is None only if filled_qty
        is 0 (both the limit attempt and the market fallback failed outright
        — e.g. broker rejected both, contract already gone).
        """
        import time as _time
        from alpaca.trading.requests import LimitOrderRequest

        t_start = _time.monotonic()
        order_ids: list[str] = []

        if limit_price_override is not None:
            target_price = round(float(limit_price_override), 2)
            self.debug.emit("INFO", f"Priced exit — user limit ${target_price:.2f} "
                                     f"for {contract_symbol}")
        else:
            samples: list[float] = []
            interval = PRICE_SEEK_SAMPLE_WINDOW_SEC / PRICE_SEEK_MIN_SAMPLES
            for i in range(PRICE_SEEK_MIN_SAMPLES):
                bid, _ask = self._fetch_option_quote(contract_symbol)
                if bid:
                    samples.append(bid)
                if i < PRICE_SEEK_MIN_SAMPLES - 1:
                    _time.sleep(interval)
            target_price = round(max(samples), 2) if samples else None
            self.debug.emit("INFO", f"Priced exit — sampled {len(samples)} bid(s) for "
                                     f"{contract_symbol}, best="
                                     f"{f'${target_price:.2f}' if target_price else 'none'}")

        filled_qty     = 0
        fill_notional  = 0.0  # sum(price * qty) across every fill, for a correct blended average

        if target_price is not None:
            try:
                limit_order = LimitOrderRequest(
                    symbol=contract_symbol, qty=qty_to_close, side=OrderSide.SELL,
                    time_in_force=TimeInForce.DAY, limit_price=target_price,
                )
                submitted = self.trading_client.submit_order(limit_order)
                order_ids.append(str(submitted.id))

                deadline = t_start + PRICE_SEEK_TOTAL_BUDGET_SEC
                refreshed = submitted
                while _time.monotonic() < deadline:
                    _time.sleep(0.5)
                    refreshed = self.trading_client.get_order_by_id(str(submitted.id))
                    status = str(refreshed.status).rsplit(".", 1)[-1].upper()
                    if status in ("FILLED", "CANCELED", "REJECTED", "EXPIRED"):
                        break

                filled_qty = int(refreshed.filled_qty or 0)
                if filled_qty > 0:
                    fill_notional = filled_qty * float(refreshed.filled_avg_price or target_price)

                if filled_qty < qty_to_close:
                    try:
                        self.trading_client.cancel_order_by_id(str(submitted.id))
                        _time.sleep(0.3)
                        refreshed = self.trading_client.get_order_by_id(str(submitted.id))
                        newly_filled = int(refreshed.filled_qty or 0)
                        if newly_filled > filled_qty:
                            fill_notional += (newly_filled - filled_qty) * float(
                                refreshed.filled_avg_price or target_price)
                            filled_qty = newly_filled
                    except Exception as e:
                        logger.warning("[ORBEngine] cancel_order_by_id failed for %s: %s",
                                       submitted.id, e)
            except Exception as e:
                logger.error("[ORBEngine] Priced exit limit order failed for %s: %s",
                             contract_symbol, e)
                self.debug.emit("ERROR", f"Priced exit limit order failed: {e}")

        remaining_qty = qty_to_close - filled_qty
        if remaining_qty > 0:
            try:
                market_order = MarketOrderRequest(
                    symbol=contract_symbol, qty=remaining_qty,
                    side=OrderSide.SELL, time_in_force=TimeInForce.DAY,
                )
                market_fill = self.trading_client.submit_order(market_order)
                order_ids.append(str(market_fill.id))
                market_price = self._resolve_exit_premium(
                    market_fill, target_price or self._get_option_price() or 0.0)
                fill_notional += remaining_qty * market_price
                filled_qty    += remaining_qty
                self.debug.emit("WARN", f"Priced exit — {remaining_qty} unfilled after "
                                         f"{PRICE_SEEK_TOTAL_BUDGET_SEC:.0f}s, market-sold "
                                         f"@ ${market_price:.2f}")
            except Exception as e:
                logger.error("[ORBEngine] Priced exit fallback market order failed for %s: %s",
                             contract_symbol, e)
                self.debug.emit("ERROR", f"Priced exit fallback market order failed: {e}")

        avg_fill_price = (fill_notional / filled_qty) if filled_qty > 0 else None
        return {"filled_qty": filled_qty, "avg_fill_price": avg_fill_price, "order_ids": order_ids}

    def _run_priced_exit_and_finalize(self, action: dict, contract_snapshot: str,
                                       direction_snapshot: str, qty_requested: int,
                                       closing_all: bool, current_price: float,
                                       entry_premium: float,
                                       limit_price_override: float | None):
        """Background-thread entry point for the tick-driven (TP1/TP2) priced
        exit path — see _handle_exit_action. Not used by submit_manual_exit,
        which runs _execute_priced_exit synchronously so the HTTP response can
        report the real fill."""
        try:
            result = self._execute_priced_exit(qty_requested, contract_snapshot, limit_price_override)
            shortfall = qty_requested - result["filled_qty"]
            if shortfall > 0:
                with self._tick_lock:
                    self._reconcile_exit_shortfall(shortfall, closing_all, contract_snapshot,
                                                    direction_snapshot)
            if result["filled_qty"] <= 0:
                logger.error("[ORBEngine] Priced exit for %s filled nothing", contract_snapshot)
                self.debug.emit("ERROR", f"Priced exit for {contract_snapshot} did not fill any "
                                          f"contracts — check server logs / broker manually")
                return
            self._finalize_exit(action, contract_snapshot, direction_snapshot,
                                 result["filled_qty"], closing_all and shortfall == 0,
                                 current_price, result["avg_fill_price"], entry_premium,
                                 from_priced=True)
        finally:
            # Order matters: drop this exit from the in-flight count first,
            # then let the last one out settle any deferred full close.
            self._end_priced_exit()
            self._settle_deferred_full_close()

    # Priced exits (TP1/TP2) reserve their contracts up front and book on a
    # worker thread; this counts the ones still in flight so a full close can
    # tell whether it has seen every leg of its trade (0.8.18). Class-level
    # defaults + one shared lock: the critical sections are a counter bump.
    _priced_exits_inflight: int = 0
    _deferred_full_close: dict | None = None
    _INFLIGHT_LOCK = threading.Lock()

    def _begin_priced_exit(self) -> None:
        with self._INFLIGHT_LOCK:
            self._priced_exits_inflight += 1

    def _end_priced_exit(self) -> None:
        with self._INFLIGHT_LOCK:
            self._priced_exits_inflight = max(0, self._priced_exits_inflight - 1)

    def _settle_full_close(self, contract_snapshot: str, direction_snapshot: str,
                           cum_pnl: float) -> bool:
        """Net-P&L bookkeeping for a fully closed trade: after-loss latch
        (0.8.18), direction re-entry cooldown, the per-engine daily loss
        limit, and the accumulator reset. `cum_pnl` is the trade's net
        across every leg. Returns True when this close newly set the
        after-loss latch (caller notifies once)."""
        # After-loss done-for-day (0.8.18): judge the trade on its NET
        # across every leg, not the final leg and not the day total — a
        # TP1-banked trade BE-stopping net positive does not latch; any
        # net-negative full close ends entries for this book today.
        newly_latched = account_risk.record_trade_close(self.paper, cum_pnl)
        if newly_latched:
            self.debug.emit(
                "WARN",
                f"After-loss done-for-day latched — {contract_snapshot} "
                f"closed net ${cum_pnl:.0f} across {self._active_trade_legs} "
                f"leg(s). No new entries in this "
                f"{'paper' if self.paper else 'live'} account this session; "
                "open positions keep their exits.",
            )
        # Full close: record a direction-specific loss for re-entry cooldown,
        # then check whether the daily loss limit has now been breached.
        if self._active_trade_pnl < 0 and direction_snapshot:
            self._last_loss_by_direction[direction_snapshot] = {
                "time": datetime.now(ET),
                "pnl":  self._active_trade_pnl,
            }
            self.debug.emit(
                "WARN",
                f"Loss recorded for {direction_snapshot} "
                f"(${self._active_trade_pnl:.0f}). "
                f"Re-entry cooldown active for "
                f"{self.profile.get('re_entry_cooldown_min', 45)} min.",
            )

        limit = self.profile.get("daily_loss_limit", 0)
        if limit > 0 and not self._session_halted and self._session_realized_pnl < -limit:
            self._session_halted = True
            self.debug.emit(
                "ERROR",
                f"Daily loss limit reached — session P&L: "
                f"${self._session_realized_pnl:.0f} "
                f"(limit: -${limit:.0f}). No more entries today.",
            )

        self._active_trade_pnl = 0.0  # reset for next trade
        return newly_latched

    def _settle_deferred_full_close(self, force: bool = False) -> None:
        """Run a full close's net-P&L bookkeeping that _finalize_exit
        deferred because another priced exit of the trade was still in
        flight. Called when a priced-exit worker ends (the last one to
        finish settles), and with force=True just before a new entry
        resets the accumulator. By then every leg has booked into
        _active_trade_pnl."""
        if self._deferred_full_close is None:
            return
        if self._priced_exits_inflight > 0 and not force:
            return
        d, self._deferred_full_close = self._deferred_full_close, None
        try:
            cum = self._active_trade_pnl
            if self._settle_full_close(d["contract"], d["direction"], cum):
                self.notifier.notify_after_loss_done(
                    ticker=self.ticker,
                    strategy_label=self.strategy_name or self.profile_key,
                    net_pnl=cum,
                    paper_mode=self.paper,
                )
        except Exception as e:
            logger.error("[ORBEngine] Deferred full-close settlement failed: %s", e,
                         exc_info=True)
            self.debug.emit("ERROR", f"Deferred full-close settlement failed: {e}")

    def _finalize_exit(self, action: dict, contract_snapshot: str, direction_snapshot: str,
                        qty_closed: int, closing_all: bool, current_price: float,
                        exit_premium: float, entry_premium: float,
                        from_priced: bool = False):
        """
        Logs the exit, updates session-level risk tracking, and notifies —
        shared by the instant market-order path and both priced-exit paths
        (tick-driven and manual), each of which resolves its own exit_premium
        first (instant fill price, or the priced exit's actual blended fill).
        """
        reason = action.get("reason", "")
        _tag = f"[{self.strategy_name} | {self.profile_key}]"
        pnl = (exit_premium - entry_premium) * qty_closed * 100
        # Capture cumulative P&L BEFORE the full-close reset below, so the
        # v2 leg event carries the trade's true running total.
        _cum_pnl = self._active_trade_pnl + pnl

        # Breakeven guarantee: ANY exit that locks in a profit (TP hit, manual
        # profit-take, cascade, ...) — not just the automatic TP1 path in
        # ExitManager.evaluate() — raises the stop to entry for whatever's
        # left, so a partial profit-take can never be given all the way back
        # down to the original stop. Only ever moves the stop UP (never
        # overrides a tighter manual stop already above breakeven), and
        # no-ops on a full close (nothing left to protect). 2026-07-30: a
        # manual sell bypasses evaluate() entirely, so this was the one path
        # that never armed breakeven at all.
        if not closing_all and exit_premium > entry_premium and self.exit_manager:
            be_level = self.exit_manager.breakeven_level(cap=exit_premium)
            if self.exit_manager.hard_stop < be_level:
                self.exit_manager.hard_stop = be_level
                self.exit_manager.be_stop_active = True

        self._active_trade_pnl     += pnl
        self._active_trade_legs     += 1
        self._session_realized_pnl += pnl
        self._overlay_realized_pnl += pnl

        # Account-level day P&L (0.8.05): every leg close feeds the shared
        # account total, so the soft/hard caps see the same P&L the session
        # does. Log on a mode transition so the flip is visible in debug.
        _prev_acct_mode = account_risk.mode(self.paper)
        _new_acct_mode = account_risk.record_pnl(self.paper, pnl)
        if _new_acct_mode != _prev_acct_mode:
            self.debug.emit(
                "WARN",
                f"Account day P&L ${account_risk.realized_pnl(self.paper):.0f} — "
                f"account mode now {_new_acct_mode} "
                f"(soft cap ${account_risk.ACCOUNT_SOFT_CAP_PNL:.0f} / "
                f"hard cap ${account_risk.ACCOUNT_HARD_CAP_PNL:.0f}).",
            )

        _after_loss_newly_latched = False
        if closing_all:
            # Another priced exit of THIS trade still in flight (e.g. a TP1
            # whose contracts were reserved but whose fill hasn't booked)
            # means the legs seen so far are NOT the trade's net: a stop on
            # the remainder landing first would be judged alone and could
            # latch a trade that actually nets positive (PR #141 review).
            # Defer the net-based settlement (latch / loss cooldown / daily
            # limit / accumulator reset) until the last in-flight leg
            # books — see _settle_deferred_full_close.
            _others_inflight = self._priced_exits_inflight - (1 if from_priced else 0)
            if _others_inflight > 0:
                self._deferred_full_close = {
                    "contract": contract_snapshot, "direction": direction_snapshot}
                self.debug.emit(
                    "INFO",
                    f"Full close of {contract_snapshot} recorded with "
                    f"{_others_inflight} priced exit(s) still in flight — "
                    "net-P&L rules (after-loss latch, loss cooldown) "
                    "deferred until they book.")
            else:
                _after_loss_newly_latched = self._settle_full_close(
                    contract_snapshot, direction_snapshot, _cum_pnl)

        # Automatic runner structure-hold (0.8.18): judged once, at the
        # TP2 FILL (here, not at the evaluate() tick that requested the
        # priced exit), only when a runner actually remains. Never
        # breaks the exit flow — any failure leaves trail/BE/cascade.
        if reason == "TP2" and not closing_all:
            try:
                self._maybe_structure_hold_at_tp2(direction_snapshot, current_price)
            except Exception as e:
                logger.error("[ORBEngine] structure-hold decision failed: %s", e,
                             exc_info=True)
                self.debug.emit("ERROR",
                                f"Runner structure-hold decision failed ({e}) — "
                                "runner stays on trail/BE/cascade")

        try:
            self.logger.log_exit(
                contract_symbol=contract_snapshot,
                exit_reason=reason,
                exit_premium=exit_premium,
                qty_closed=qty_closed,
                profile=self.profile_key,
                strategy_id=self.strategy_id,
                underlying_price_exit=current_price,
                trading_client=self.trading_client,
                trade_id=self.active_trade_id,
                armed_levels=self._armed_levels_snapshot(),
            )
            # Trade Logging v2 leg event (logging only — never breaks the
            # exit flow). qty_remaining was already decremented by
            # _reserve_exit_qty, so before = remaining + closed.
            try:
                from services.strategy.trade_logger import build_log_v2_exit_event, utcnow_iso
                _qty_after = self.exit_manager.qty_remaining if self.exit_manager else 0
                _v2_underlying = current_price or None
                _vwap_txt, _orb_txt = self._v2_exit_technicals(_v2_underlying)
                self.logger.log_v2_event(self.active_trade_id, build_log_v2_exit_event(
                    code=reason,
                    qty_before=_qty_after + qty_closed,
                    qty_closed=qty_closed,
                    qty_after=_qty_after,
                    premium=exit_premium,
                    underlying=_v2_underlying,
                    leg_pnl=pnl,
                    cum_pnl=_cum_pnl,
                    armed=self._armed_levels_snapshot(),
                    vwap_txt=_vwap_txt,
                    orb_txt=_orb_txt,
                    time_iso=utcnow_iso(),
                ))
            except Exception as _v2_e:
                logger.warning("[ORBEngine] v2 leg event failed (non-fatal): %s", _v2_e)
            logger.info("[ORBEngine] Exit %s qty=%d reason=%s @ $%.2f",
                        action["type"], qty_closed, reason, exit_premium)
            self.debug.emit("SUCCESS", f"{_tag} Exit {action['type']} qty={qty_closed} "
                                       f"reason={reason} @ ${exit_premium:.2f} pnl=${pnl:.2f} "
                                       f"session_pnl=${self._session_realized_pnl:.0f}")
        except Exception as e:
            logger.error("[ORBEngine] Exit log failed: %s", e)
            self.debug.emit("ERROR", f"Exit log failed: {e}")
        # Notify in its own try (0.8.09) — a log-write failure must never
        # silently eat a trade notification. log_exit currently swallows
        # its own exceptions, so this was benign; the split makes it
        # structurally impossible for a future log failure to drop a push.
        try:
            self.notifier.notify_exit(
                ticker=self.ticker,
                contract_symbol=contract_snapshot,
                exit_reason=reason,
                pnl=pnl,
                qty=qty_closed,
                profile_key=self.profile_key,
                exit_premium=exit_premium,
                paper_mode=self.paper,
                strategy_id=self.strategy_id,
            )
            if closing_all:
                # Trade-closed summary (0.8.09): the trade total + leg
                # count, in addition to this leg's own notification — so
                # one missed leg can never hide what the trade made.
                self.notifier.notify_trade_closed(
                    ticker=self.ticker,
                    contract_symbol=contract_snapshot,
                    total_pnl=_cum_pnl,
                    leg_count=self._active_trade_legs,
                    profile_key=self.profile_key,
                    paper_mode=self.paper,
                    strategy_id=self.strategy_id,
                    trade_id=self.active_trade_id,
                )
            if _after_loss_newly_latched:
                self.notifier.notify_after_loss_done(
                    ticker=self.ticker,
                    strategy_label=self.strategy_name or self.profile_key,
                    net_pnl=_cum_pnl,
                    paper_mode=self.paper,
                )
        except Exception as e:
            logger.error("[ORBEngine] Exit notify failed: %s", e)
            self.debug.emit("ERROR", f"Exit notify failed: {e}")

    # ── Runner structure-hold at TP2 (0.8.18) ─────────────────────────────

    @staticmethod
    def _ema_last(values: list, span: int) -> float | None:
        """Last EMA(span) of closes, seeded with the first value (same
        adjust=False convention as composite_technicals.ema). None when
        fewer than `span` values — not enough session to judge a stack."""
        if len(values) < span:
            return None
        k = 2 / (span + 1)
        ema = float(values[0])
        for v in values[1:]:
            ema = float(v) * k + ema * (1 - k)
        return ema

    def _maybe_structure_hold_at_tp2(self, direction: str, current_price: float):
        """Gather TP2-fill inputs and let ExitManager judge the automatic
        structure-hold. Inputs are only what the engine genuinely has:
        live session VWAP (hub status), composite re-scored through the
        existing gate machinery (quiet, confirmation_mode=False so the
        plain STRONG >= +6 bar applies even if the account is in
        confirmation mode), and the 9/21 EMA stack from today's hub 1-min
        closes. Anything unavailable is passed as None and judged
        honestly by decide_structure_hold. The full decision is debug-
        logged and persisted into exit_overrides so a restart restores
        an active hold and the rule can be judged after ~20 TP2 hits."""
        em = self.exit_manager
        if (em is None or not em._structure_hold_enabled
                or em.qty_remaining < 1
                or em._structure_hold_decision is not None):
            return
        # Bind the decision to the trade that produced it (PR #141 review):
        # this worker runs outside _tick_lock and waits on the technicals
        # gate, so a manual close + new entry can change active_trade_id
        # before we persist below.
        trade_id = self.active_trade_id
        # Fill-time snapshot (PR #141 review): `current_price` is the tick
        # that REQUESTED the priced exit, possibly seconds before the fill;
        # the live underlying is fresher, and the VWAP below is read now.
        # Prefer the latest observation, fall back to the request price,
        # and with neither the decision fails closed (VWAP/composite
        # conditions can't be verified -> normal runner handling).
        underlying = self._last_underlying_price or current_price
        vwap = self._live_session_vwap()

        composite_total = composite_tier = None
        if underlying:
            _ok, _needs_confirm, gate = self._check_technicals_gate(
                direction, underlying, [], mode="composite",
                notify=False, quiet=True, confirmation_mode=False)
            if gate:
                composite_total = composite_total_from_gate(gate, direction)
                composite_tier = (gate.get("composite") or {}).get("tier")

        ema9 = ema21 = None
        try:
            today = datetime.now(ET).date()
            closes = [b.close for b in self._hub.get_recent_bars(self.ticker)
                      if getattr(b, "close", None) is not None
                      and getattr(b, "ts", None) is not None
                      and b.ts.date() == today]
            ema9 = self._ema_last(closes, 9)
            ema21 = self._ema_last(closes, 21)
        except Exception:
            ema9 = ema21 = None  # unavailable — decision logs it as skipped

        # A manual hold-to-EOD already chosen by the user wins: still
        # evaluate + log the confluence, but never activate over it.
        decision = em.decide_structure_hold(
            now_et=datetime.now(ET),
            underlying=underlying, vwap=vwap,
            composite_total=composite_total, composite_tier=composite_tier,
            ema9=ema9, ema21=ema21,
            activate=not em._runner_hold_eod,
        )
        failed = [k for k, v in decision["conditions"].items() if v is False]
        self.debug.emit(
            "SUCCESS" if decision["activated"] else "INFO",
            f"Runner structure-hold at TP2: "
            f"{'ACTIVE — TP1 clock ref $' + format(decision['floor'], '.2f') + ', invalidation live (final runner exempt)' if decision['activated'] else 'not taken' + (' (manual hold-to-EOD on)' if decision['passed'] else ' — failed: ' + ', '.join(failed))} "
            f"[composite {composite_total} {composite_tier}, "
            f"VWAP dist {decision['vwap_distance_pct']}%, "
            f"EMA9/21 {decision['ema9']}/{decision['ema21']}, "
            f"qty_remaining {em.qty_remaining}]",
            {"structure_hold_decision": decision},
        )
        # Persist only if this is still the same trade and ExitManager
        # (a manual close + new manual entry during the gate wait must not
        # inherit this trade's hold flags on restart).
        if (trade_id is not None and self.active_trade_id == trade_id
                and self.exit_manager is em):
            try:
                self.logger.update_exit_levels(
                    trade_id,
                    exit_overrides_patch={
                        "runner_structure_hold_active": em._structure_hold_active,
                        "runner_structure_hold_floor": em._structure_hold_floor,
                        "runner_structure_hold_decision": decision,
                    },
                )
            except Exception as e:
                logger.warning("[ORBEngine] structure-hold persist failed "
                               "(non-fatal, in-memory hold stands): %s", e)

    # ── Limit sell ladder (resting DAY limit sells — limit_order_tracker.py) ──

    def _ladder_reserved(self) -> int:
        lo = getattr(self, "limit_orders", None)
        return lo.reserved_qty() if lo else 0

    def qty_available(self) -> int:
        """Held contracts not already committed to a working limit sell."""
        em = self.exit_manager
        if not self.trade_taken or not em:
            return 0
        return max(0, em.qty_remaining - self.limit_orders.reserved_qty())

    def list_limit_orders(self) -> dict:
        em = self.exit_manager
        held = em.qty_remaining if (self.trade_taken and em) else 0
        working = self.limit_orders.reserved_qty() if held else 0
        return {
            "orders":        self.limit_orders.snapshot(),
            "qty_held":      held,
            "qty_working":   working,
            "qty_available": max(0, held - working),
            "contract":      self.contract_symbol if held else None,
        }

    def place_limit_orders(self, orders: list) -> dict:
        """
        Place one resting DAY limit SELL per rung [{qty, limit_price}].
        Validates and reserves the total under _tick_lock (so a concurrent
        manual sell / TP can't take the same contracts), then submits each
        rung outside the lock. A rung Alpaca rejects releases its reservation.
        Returns {"status": "accepted"|"error", "orders": [...], "errors": [...]}.
        """
        from alpaca.trading.requests import LimitOrderRequest

        if not isinstance(orders, list) or not orders:
            return {"status": "error", "message": "At least one order is required"}
        if len(orders) > LADDER_MAX_RUNGS:
            return {"status": "error", "message": f"At most {LADDER_MAX_RUNGS} orders at once"}
        rungs = []
        for o in orders:
            try:
                qty = int(o.get("qty"))
                price = round(float(o.get("limit_price")), 2)
            except (TypeError, ValueError, AttributeError):
                return {"status": "error", "message": "Each order needs an integer qty and a numeric limit_price"}
            if qty < 1 or price <= 0:
                return {"status": "error", "message": "qty must be ≥ 1 and limit_price > 0"}
            rungs.append((qty, price))
        total = sum(q for q, _ in rungs)

        with self._tick_lock:
            if not self.trade_taken or not self.contract_symbol or not self.exit_manager:
                return {"status": "error", "message": "No active position"}
            available = self.qty_available()
            if total > available:
                return {"status": "error",
                        "message": f"Only {available} contract(s) available — {total} requested"}
            self.limit_orders.reserve_pending(total)
            contract, trade_id = self.contract_symbol, self.active_trade_id

        placed, errors = [], []
        for qty, price in rungs:
            try:
                submitted = self.trading_client.submit_order(LimitOrderRequest(
                    symbol=contract, qty=qty, side=OrderSide.SELL,
                    time_in_force=TimeInForce.DAY, limit_price=price,
                ))
                placed.append(self.limit_orders.add_submitted(
                    str(submitted.id), qty, price, contract, trade_id, self.paper))
            except Exception as e:
                self.limit_orders.release_pending(qty)
                errors.append({"qty": qty, "limit_price": price, "error": str(e)})
                logger.error("[ORBEngine] limit sell %d @ %.2f failed: %s", qty, price, e)
        if placed:
            self.debug.emit("INFO", "Limit sells placed — " + ", ".join(
                f"{r['qty']} @ ${r['limit_price']:.2f}" for r in placed))
            # Fast fills (limit at/below the bid) show up without waiting for the poll.
            threading.Thread(target=self.limit_orders.refresh, daemon=True).start()
        return {"status": "accepted" if placed else "error", "orders": placed, "errors": errors,
                **({} if placed else {"message": errors[0]["error"] if errors else "No orders placed"})}

    def cancel_limit_order(self, order_id: str) -> dict:
        rec = self.limit_orders.cancel(order_id, self._on_ladder_fill)
        if rec is None:
            return {"status": "error", "message": "Unknown order"}
        if rec["status"] in ("working", "partially_filled"):
            return {"status": "error", "message": "Cancel not confirmed yet — try again", "order": rec}
        self.debug.emit("INFO", f"Limit sell {rec['qty']} @ ${rec['limit_price']:.2f} → {rec['status']}"
                                f" ({rec['filled_qty']} filled)")
        return {"status": "ok", "order": rec}

    def cancel_all_limit_orders(self) -> list:
        """Cancel the whole ladder (Force Close / EOD). Takes _tick_lock.
        Returns ids whose cancel isn't confirmed yet."""
        with self._tick_lock:
            return self.limit_orders.cancel_all(self._apply_ladder_fill_locked)

    def refresh_limit_orders(self) -> int:
        return self.limit_orders.refresh()

    def _on_ladder_fill(self, qty: int, price: float, rec: dict) -> None:
        with self._tick_lock:
            self._apply_ladder_fill_locked(qty, price, rec)

    def _apply_ladder_fill_locked(self, qty: int, price: float, rec: dict) -> None:
        """A resting limit sell filled `qty` more contracts at `price` — book it
        like every other exit. Caller holds _tick_lock."""
        em = self.exit_manager
        if not self.trade_taken or not em or em.qty_remaining <= 0:
            logger.error("[ORBEngine] limit sell fill %s (%d @ %.2f) with no open position — "
                         "check the broker", rec and rec.get("order_id"), qty, price)
            self.debug.emit("ERROR", f"Limit sell filled {qty} @ ${price:.2f} but no open position "
                                      f"is tracked — check the broker")
            return
        qty = min(qty, em.qty_remaining)
        closing_all = qty >= em.qty_remaining
        contract, direction, entry_p = self.contract_symbol, self.position, em.entry_premium
        self._reserve_exit_qty(closing_all, contract, qty)
        action = {"type": "LIMIT_SELL", "reason": "LIMIT_SELL", "qty": qty}
        self._finalize_exit(action, contract, direction, qty, closing_all,
                            self._last_underlying_price or 0.0, price, entry_p)

    def _stop_follow_through(self, order_ids: list, action: dict, current_price: float) -> None:
        """A protective exit couldn't confirm every ladder cancel in time, so it
        sold what it could. Wait for the rest to settle, then market-sell
        whatever is still held — the stop must end with the position flat."""
        deadline = time.monotonic() + 15
        pending = list(order_ids)
        while pending and time.monotonic() < deadline:
            time.sleep(0.5)
            pending = self.limit_orders._cancel_and_confirm(pending, self._on_ladder_fill)
        with self._tick_lock:
            em = self.exit_manager
            if not self.trade_taken or not em or em.qty_remaining <= 0:
                return
            if pending:
                self.debug.emit("ERROR", f"Stop follow-through: {len(pending)} limit order cancel(s) "
                                          f"still unconfirmed — attempting to sell anyway")
            preserve = int(action.get("preserve") or 0)
            qty = em.qty_remaining - preserve
            if qty <= 0:
                return
            closing_all = preserve == 0
            contract, direction, entry_p = self.contract_symbol, self.position, em.entry_premium
            try:
                fill_order = self.trading_client.submit_order(MarketOrderRequest(
                    symbol=contract, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.DAY))
            except Exception as e:
                logger.error("[ORBEngine] stop follow-through sell failed: %s", e)
                self.debug.emit("ERROR", f"Stop follow-through sell failed: {e} — CHECK THE BROKER")
                return
            self._reserve_exit_qty(closing_all, contract, qty)
            mid = self._current_option_price or current_price
            exit_premium = self._resolve_exit_premium(fill_order, mid) if fill_order else mid
            self._finalize_exit({**action, "qty": qty}, contract, direction, qty, closing_all,
                                current_price, exit_premium, entry_p)

    def submit_manual_exit(self, qty: int | None = None, limit_price: float | None = None) -> dict:
        """
        Manually sell `qty` contracts of the open position (default: all
        remaining). Seeks a good price the same way an automated TP1/TP2 exit
        does — samples the bid and tries a limit order first, falling back to
        market for whatever's unfilled after a ~10s budget (see
        _execute_priced_exit) — unless the caller supplies their own
        `limit_price`, in which case that's used directly with no sampling.

        The price-seeking/waiting step runs OUTSIDE self._tick_lock — only
        the qty reservation before it and the state finalization after it are
        lock-protected — so this call can take its full ~10s without blocking
        the engine's ability to react to a hard stop on any remaining
        contracts (e.g. a partial sell here while the runner blows through
        its stop moments later).

        Called by POST /strategy/positions/<id>/sell. Returns
        {"status": "ok"|"error", "message", "qty_sold"?, "qty_remaining"?,
        "avg_fill_price"?, "pnl"?}.
        """
        reserved = self._reserve_manual_exit(qty, limit_price)
        if "error" in reserved:
            return reserved["error"]
        return self._complete_manual_exit(**reserved["ctx"])

    def start_manual_exit(self, qty: int | None = None, limit_price: float | None = None) -> dict:
        """
        Async variant of submit_manual_exit (polling audit B2): validates and
        reserves the contracts NOW (same locked step), then runs the same
        price-seeking + finalize code on a background thread, so the HTTP
        request returns at once instead of holding a server thread ~10s.

        Returns {"status": "accepted", "sell_id", "qty", "contract"} or the
        same {"status": "error", ...} the sync path would. Poll the outcome
        with get_manual_exit_result(sell_id) — the final dict is identical
        to submit_manual_exit's.
        """
        reserved = self._reserve_manual_exit(qty, limit_price)
        if "error" in reserved:
            return reserved["error"]
        ctx = reserved["ctx"]
        sell_id = str(_uuid.uuid4())
        with self._manual_exits_lock:
            self._manual_exits[sell_id] = {"status": "pending"}
            # Bounded: keep the newest 50 outcomes.
            while len(self._manual_exits) > 50:
                self._manual_exits.pop(next(iter(self._manual_exits)))

        def run():
            try:
                outcome = self._complete_manual_exit(**ctx)
            except Exception as ex:
                logger.error("[ORBEngine] async manual exit %s failed: %s", sell_id, ex, exc_info=True)
                self.debug.emit("ERROR", f"Manual exit failed: {ex}")
                outcome = {"status": "error", "message": "Sell order failed — check server logs"}
            with self._manual_exits_lock:
                self._manual_exits[sell_id] = outcome

        threading.Thread(target=run, daemon=True, name=f"ManualExit-{self.ticker}").start()
        return {"status": "accepted", "sell_id": sell_id, "qty": ctx["want"], "contract": ctx["contract"]}

    def get_manual_exit_result(self, sell_id: str) -> dict | None:
        """{"status": "pending"} while running, then submit_manual_exit's
        result dict; None for an unknown id."""
        with self._manual_exits_lock:
            res = self._manual_exits.get(sell_id)
            return dict(res) if res is not None else None

    def _reserve_manual_exit(self, qty: int | None, limit_price: float | None) -> dict:
        """The locked validate + reserve step shared by both sell paths.
        Returns {"error": result} or {"ctx": kwargs for _complete_manual_exit}."""
        with self._tick_lock:
            if not self.trade_taken or not self.contract_symbol or not self.exit_manager:
                return {"error": {"status": "error", "message": "No active position to sell"}}

            remaining_before = self.exit_manager.qty_remaining
            if remaining_before <= 0:
                return {"error": {"status": "error", "message": "Position is already closed"}}

            # Contracts resting in limit sells are spoken for (and held at
            # the broker) — a manual sell only takes the rest.
            available = remaining_before - self._ladder_reserved()
            if available <= 0:
                return {"error": {"status": "error", "message":
                        "All contracts have resting limit sells — cancel one to sell now"}}
            want = available if qty is None else int(qty)
            want = max(1, min(want, available))
            contract           = self.contract_symbol
            direction_snapshot = self.position
            entry_p            = self.exit_manager.entry_premium
            closing_all        = want >= remaining_before

            price_note = f" @ limit ${limit_price:.2f}" if limit_price is not None else " (seeking best price)"
            self.debug.emit("INFO", f"Manual exit requested — sell {want}/{remaining_before} "
                                    f"of {contract}{price_note}")

            self._reserve_exit_qty(closing_all, contract, want)

        return {"ctx": {
            "want": want, "contract": contract, "limit_price": limit_price,
            "closing_all": closing_all, "direction_snapshot": direction_snapshot,
            "entry_p": entry_p,
        }}

    def _complete_manual_exit(self, want: int, contract: str, limit_price: float | None,
                              closing_all: bool, direction_snapshot, entry_p: float) -> dict:
        """Price-seek, reconcile and finalize — everything after the
        reservation. Runs outside _tick_lock (see submit_manual_exit)."""
        # Outside the lock — up to ~10s. See submit_manual_exit's docstring.
        result = self._execute_priced_exit(want, contract, limit_price)

        shortfall = want - result["filled_qty"]
        if shortfall > 0:
            with self._tick_lock:
                self._reconcile_exit_shortfall(shortfall, closing_all, contract, direction_snapshot)

        if result["filled_qty"] <= 0:
            return {"status": "error", "message": "Sell order failed — check server logs"}

        fully_closed = closing_all and shortfall == 0
        action = {"type": "MANUAL_SELL", "reason": "MANUAL_EXIT", "qty": result["filled_qty"]}
        self._finalize_exit(action, contract, direction_snapshot, result["filled_qty"],
                             fully_closed, self._last_underlying_price or 0.0,
                             result["avg_fill_price"], entry_p)

        if fully_closed:
            self.reset_session()
        else:
            # A manual partial sell banks profit (or cuts size) same as TP1
            # does — the remainder should be protected at breakeven with no
            # grace/timer, not left sitting on the original pre-sale stop.
            self.exit_manager.mark_breakeven(
                self.exit_manager.breakeven_level(cap=result.get("avg_fill_price")))
            # mark_breakeven() clears any in-flight grace countdown — clear
            # the persisted start too so a restart can't resurrect it.
            if self.active_trade_id:
                try:
                    self.logger.update_exit_levels(
                        trade_id=self.active_trade_id,
                        exit_overrides_patch={"be_grace_start": None},
                    )
                except Exception:
                    logger.error(
                        "[ORBEngine] Failed to clear persisted be_grace_start "
                        "after manual partial sell", exc_info=True)

        # Same (exit - entry) * qty * 100 convention as TradeLogger.log_exit's
        # stage_pnl — options premium is quoted per-share, contracts are
        # 100 shares each. entry_p was captured before _finalize_exit above,
        # so this reflects this trade's actual cost basis regardless of any
        # add_to_position blending that happened earlier in its life.
        pnl = (result["avg_fill_price"] - entry_p) * result["filled_qty"] * 100

        return {
            "status":         "ok",
            "message":        f"Sold {result['filled_qty']} contract(s) of {contract} "
                              f"@ ${result['avg_fill_price']:.2f}",
            "qty_sold":       result["filled_qty"],
            "avg_fill_price": round(result["avg_fill_price"], 4),
            "qty_remaining":  0 if fully_closed else self.exit_manager.qty_remaining,
            "pnl":            round(pnl, 2),
        }

    def add_to_position(self, qty: int) -> dict:
        """
        Buy `qty` more of the currently-open contract to average down/up, and
        re-anchor entry_premium to the blended (qty-weighted) fill price.

        hard_stop/tp1/tp2 are recomputed from the new blended entry via the same
        compute_exit_levels() a fresh entry uses, so a NO_STOP_LOSS add stays at
        hard_stop=0 while a normal profile's SL/TP move with the new cost basis.
        tp1_hit/tp2_hit/be_stop_active are left untouched — those already-banked
        partial closes happened on the contracts held before this add and can't
        be un-fired; only the confirm-tick counter and trail anchor reset, so a
        fresh TP1 confirmation is required at the new (moved) tp1 level.

        Called by POST /strategy/positions/<id>/add. Returns
        {"status": "ok"|"error", "message", "qty_added"?, "new_entry_premium"?,
        "qty_remaining"?}.
        """
        with self._tick_lock:
            if not self.trade_taken or not self.contract_symbol or not self.exit_manager:
                return {"status": "error", "message": "No active position to add to"}
            qty = int(qty)
            if qty < 1:
                return {"status": "error", "message": "qty must be at least 1"}

            em = self.exit_manager
            contract = self.contract_symbol

            acct = self.get_account_info()
            if acct:
                quote = self._resolve_contract(contract, self.position)
                ask = quote["ask"] if quote else None
                if ask:
                    required = qty * ask * 100
                    buying_power = acct["options_buying_power"]
                    if required > buying_power:
                        msg = f"Insufficient capital — need ${required:.0f}, have ${buying_power:.0f}"
                        self.debug.emit("ERROR", f"Add-to-position blocked — {msg}")
                        return {"status": "error", "message": msg}

            self.debug.emit("INFO", f"Add-to-position requested — buy {qty} more of {contract}")
            try:
                order_req = MarketOrderRequest(
                    symbol=contract, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.DAY,
                )
                submitted = self.trading_client.submit_order(order_req)
            except Exception as e:
                self.debug.emit("ERROR", f"Add-to-position order failed: {e}")
                return {"status": "error", "message": f"Order submission failed: {e}"}

            fallback_ask = quote["ask"] if acct and quote else em.entry_premium
            fill_price = self._resolve_entry_premium(submitted, fallback_ask)

            old_qty_held = em.qty_remaining
            old_entry    = em.entry_premium
            new_qty_held = old_qty_held + qty
            blended_entry = ((old_entry * old_qty_held) + (fill_price * qty)) / new_qty_held

            em.entry_premium = blended_entry
            em.qty          += qty
            em.qty_remaining = new_qty_held
            em.hard_stop, em.tp1, em.tp2 = compute_exit_levels(blended_entry, em.profile)
            em.runner_trail  = blended_entry
            em._tp1_ticks    = 0
            # A position that started at qty=1 has use_tp2 hard-forced False
            # (see ExitManager.__init__) — now that qty_remaining just grew,
            # re-derive it from the new count so TP2 becomes editable/shown
            # again when there's actually enough quantity for a runner.
            em.recompute_use_tp2()

            # Persist the blend to orb_trades too, not just the in-memory
            # ExitManager — otherwise log_exit() later recomputes realized P&L
            # from the row's stale pre-add entry_premium/qty_entered, corrupting
            # the Trade Log for this trade once it closes. This write is also
            # what a restart's recover_position() reads back — if it silently
            # fails, the order still filled at the broker and this response
            # still reports success, but a restart before the next successful
            # DB write will show the OLD qty. See docs/incidents/
            # 2026-07-17-add-to-position-lost-on-restart.md.
            db_persisted = False
            if self.active_trade_id:
                db_persisted = self.logger.log_add_to_position(
                    trade_id=self.active_trade_id,
                    entry_premium=blended_entry,
                    qty_entered=em.qty,
                    hard_stop_price=em.hard_stop,
                    tp1_price=em.tp1,
                    tp2_price=em.tp2,
                )

            if not db_persisted:
                msg = (
                    f"Add-to-position filled at the broker (qty {old_qty_held}→{new_qty_held} "
                    f"of {contract}) but the DB row did NOT persist the new qty/entry — a "
                    f"restart before the next successful write will show qty={old_qty_held} "
                    f"again. Check Railway logs / Supabase connectivity."
                )
                logger.error("[ORBEngine] %s", msg)
                self.debug.emit("ERROR", msg)

            self.debug.emit(
                "INFO",
                f"Added {qty} of {contract} @ ${fill_price:.2f} — entry ${old_entry:.2f}→"
                f"${blended_entry:.2f}, qty {old_qty_held}→{new_qty_held}, "
                f"new SL=${em.hard_stop:.2f} TP1=${em.tp1:.2f} TP2=${em.tp2:.2f}",
            )
            return {
                "status":            "ok",
                "message":           f"Added {qty} contract(s) of {contract} @ ${fill_price:.2f}",
                "qty_added":         qty,
                "fill_price":        round(fill_price, 4),
                "new_entry_premium": round(blended_entry, 4),
                "qty_remaining":     new_qty_held,
                "db_persisted":      db_persisted,
                "exit_state":        em.to_dict(),
            }

    def _on_stream_quote(self, mid: float):
        """
        Callback invoked by OptionStreamManager on every bid/ask update.

        Drives exit logic with the real-time option price and fans out to
        any connected /ws/strategy/<id>/live WebSocket clients.

        NOTE: Called from the OptionDataStream background thread — must be
        thread-safe and non-blocking.
        """
        self._current_option_price = mid
        self._last_stream_tick_ts = time.monotonic()
        self._last_stream_tick_wall = time.time()

        # Drive exit logic — pass None for underlying if not yet polled.
        # ExitManager skips the consolidation buffer on None, preventing false
        # consolidation exits caused by stable option prices right after entry.
        self.on_price_tick(current_price=self._last_underlying_price, current_option_price=mid)

        # Push live P&L to connected /live WebSocket clients — throttled
        # (see _publish_live); exit logic above still ran on this tick.
        if not self.trade_taken or not self.exit_manager:
            return
        self._publish_live("price_update", self._build_price_payload)

    def _stream_is_live(self) -> bool:
        """True if the option stream delivered a tick within STREAM_DEAD_AFTER_S."""
        ts = getattr(self, "_last_stream_tick_ts", None)
        return ts is not None and (time.monotonic() - ts) < STREAM_DEAD_AFTER_S

    def _stream_dead_poll_loop(self) -> None:
        """Exit-evaluation fast path for a dead option stream.

        Runs forever as a daemon; each round is cheap (one sleep + a few
        attribute checks) and it only hits the network while a position is
        open with armed exits AND no stream tick for STREAM_DEAD_AFTER_S.
        The polled price goes through on_price_tick → _tick_lock, exactly
        like a bar or a stream tick, so evaluation semantics (confirm ticks,
        grace windows) are unchanged — only the cadence improves.
        Transition-only debug lines: no per-poll spam.
        """
        while True:
            try:
                time.sleep(STREAM_DEAD_POLL_S)
                if not (self.trade_taken and self.exit_manager and self.contract_symbol):
                    self._stream_dead_poll_active = False
                    continue
                if self._stream_is_live():
                    if self._stream_dead_poll_active:
                        self._stream_dead_poll_active = False
                        self.debug.emit("INFO",
                            f"Option stream recovered for {self.contract_symbol} — "
                            f"back to tick-driven exit evaluation")
                    continue
                price = self._get_option_price()
                if price is None:
                    continue
                if not self._stream_dead_poll_active:
                    self._stream_dead_poll_active = True
                    self.debug.emit("WARN",
                        f"Option stream dead for {self.contract_symbol} "
                        f"(no tick in {STREAM_DEAD_AFTER_S}s) — evaluating exits "
                        f"via REST poll every {STREAM_DEAD_POLL_S}s until it recovers")
                self.on_price_tick(
                    current_price=self._last_underlying_price,
                    current_option_price=price,
                )
            except Exception as ex:
                logger.debug("[ORBEngine] stream-dead poll failed: %s", ex)

    def _v2_exit_technicals(self, underlying: float | None) -> tuple:
        """VWAP + ORB position strings at exit time, from live engine
        inputs only. Returns (vwap_txt, orb_txt), either possibly None.
        No composite is computed here — see build_log_v2_exit_event."""
        if not underlying:
            return None, None
        vwap_txt = None
        vwap = None
        try:
            vwap = self._live_session_vwap() or self.session_vwap
        except Exception:
            vwap = self.session_vwap
        if vwap:
            pos = "above" if underlying > vwap else "below" if underlying < vwap else "at"
            vwap_txt = f"{pos.capitalize()} VWAP ${vwap:.2f}"
        orb_txt = None
        if self.orh is not None and self.orl is not None:
            if underlying > self.orh:
                orb_txt = f"Above high ${self.orh:.2f}"
            elif underlying < self.orl:
                orb_txt = f"Below low ${self.orl:.2f}"
            else:
                orb_txt = f"Inside ${self.orl:.2f}–${self.orh:.2f}"
        return vwap_txt, orb_txt

    def _log_v2_cascade_event(self, ev: dict) -> None:
        """ExitManager v2_sink: translate a cascade decision into a v2
        event and persist it. Logging only — never raises."""
        if not self.active_trade_id or not ev:
            return
        try:
            from services.strategy.trade_logger import build_log_v2_cascade_event, utcnow_iso, _iso_or_none
            code = str(ev.get("code") or "")
            qty_before = int(ev.get("qty_before") or 0)
            qty_closed = int(ev.get("qty_closed") or 0)
            # CASCADE_FIRE's trim is sold by the normal exit path right
            # after evaluate(); this event records the decision, and the
            # CASCADE_EXIT leg records the fill. Blocked/candidate events
            # close nothing.
            qty_after = qty_before - qty_closed if code == "CASCADE_FIRE" else qty_before
            # Full evidence comes from ExitManager's candidate dict,
            # captured at candidate-open / close time (bars are ISO
            # strings with ET offsets; trigger_at/deadline are ET
            # datetimes, converted to ISO here).
            evidence = ev.get("evidence") or {}
            bars = evidence.get("bars") or None
            if bars:
                bars = [{
                    "t": _iso_or_none(b.get("t")),
                    "o": b.get("o"), "h": b.get("h"), "l": b.get("l"), "c": b.get("c"),
                    "against": b.get("against"), "recovering": b.get("recovering"),
                } for b in bars if isinstance(b, dict)]
            self.logger.log_v2_event(self.active_trade_id, build_log_v2_cascade_event(
                code=code,
                qty_before=qty_before,
                qty_closed=qty_closed,
                qty_after=qty_after,
                price=ev.get("price"),
                underlying=self._last_underlying_price,
                peak=evidence.get("peak"),
                trigger=evidence.get("trigger"),
                deadline_iso=_iso_or_none(evidence.get("deadline")),
                bars=bars,
                blocked_reason=ev.get("blocked_reason"),
                time_iso=utcnow_iso(),
            ))
        except Exception as e:
            logger.warning("[ORBEngine] v2 cascade event failed (non-fatal): %s", e)

    def _armed_levels_snapshot(self) -> dict | None:
        """Snapshot of the currently armed exit levels, persisted with every
        exit (see TradeLogger.log_exit) so a future "why didn't the stop
        fire / what was the stop" investigation has the levels as they were
        at exit time — not just at entry. Returns None when no exit manager
        is active (e.g. reconcile paths)."""
        em = self.exit_manager
        if not em:
            return None
        def _r(v):
            return round(v, 4) if v is not None else None
        return {
            "entry_premium": _r(em.entry_premium),
            "hard_stop":     _r(em.hard_stop),
            "tp1":           _r(em.tp1),
            "tp2":           _r(em.tp2),
        }

    def _build_price_payload(self) -> "str | None":
        """price_update JSON from the CURRENT position state — built at send
        time so a trailing (throttled) send carries the newest price."""
        import json as _json
        mid = self._current_option_price
        if not self.trade_taken or not self.exit_manager or mid is None:
            return None
        if not self._stream_is_live():
            # The stream died after this tick — don't fan out a frozen price
            # as if it were live. Exit evaluation has its own fallback path.
            return None
        em = self.exit_manager
        entry_p = em.entry_premium or 0
        _bbo = (self.stream_manager.get_last_bbo(self.contract_symbol)
                if self.stream_manager and hasattr(self.stream_manager, "get_last_bbo") else (None, None))
        _bbo = tuple(round(v, 4) if v is not None else None for v in _bbo)
        _working = min(self._ladder_reserved(), em.qty_remaining)
        pnl          = (mid - entry_p) * em.qty_remaining * 100
        pnl_pct      = ((mid - entry_p) / entry_p * 100) if entry_p > 0 else 0
        market_value = mid * em.qty_remaining * 100
        em_state     = em.to_dict()
        # Effective DISPLAY delta for this push: fresh real greeks if we
        # have them, else a per-call estimate anchored to the live premium
        # (source "estimated") so the chart lines draw instead of
        # vanishing (2026-12-14). The estimate is passed explicitly to the
        # ladder projection; it is never written into the real-greeks
        # cache. delta_conversion_eligible tells the client whether this
        # delta may convert a stock price into a saved premium (real
        # greeks only — estimated lines stay visible, conversion blocks).
        _delta, _delta_source, _delta_age = self._overlay_delta_for_display(mid)
        payload = _json.dumps({
            "type":          "price_update",
            "contract":      self.contract_symbol,
            "mid_price":     round(mid, 4),
            "entry_premium": round(entry_p, 4),
            "pnl":           round(pnl, 2),
            "pnl_pct":       round(pnl_pct, 2),
            "qty_remaining": em.qty_remaining,
            "market_value":  round(market_value, 2),
            "tp1_hit":       em.tp1_hit,
            "tp2_hit":       em.tp2_hit,
            "hard_stop":     round(em.hard_stop, 4),
            "tp1":           round(em.tp1, 4),
            "tp2":           round(em.tp2, 4),
            # Live ratcheting trail floor (runner_mode="trail" only — see
            # ExitManager.evaluate()). to_dict() already computed this; this
            # payload just never picked it up (same class of gap as the
            # 2026-08-04 runner_mode/cascade_enabled fix above) — the mobile
            # card had no live number to show for the "Runner: Trailing"
            # stage, only the mode label (2026-08-07).
            "runner_trail":  round(em_state.get("runner_trail", em.runner_trail) or 0, 4),
            "sl_grace_active":      em_state.get("sl_grace_active", False),
            "sl_grace_deadline":    em_state.get("sl_grace_deadline"),
            "sl_recovery_deadline": em_state.get("sl_recovery_deadline"),
            # Whether TP2 is even reachable for this trade — see
            # routes/strategy_routes.py's _engine_position_response for the
            # same field on the REST side.
            "use_tp2":              em_state.get("use_tp2", False),
            # Whether SL/TP are actually live for this trade — see
            # ExitManager.to_dict()'s doc comment (2026-08-30 toggle feature).
            "sl_enabled":           em_state.get("sl_enabled", True),
            "tp_enabled":           em_state.get("tp_enabled", True),
            # Current stop-type CONFIGURATION (Hard Stop vs SL timer, and
            # which duration) — distinct from sl_grace_active above, which is
            # only true while a grace window is actively counting down. Lets
            # EditExitsModal know which tab to pre-select.
            "sl_grace_enabled":     em_state.get("sl_grace_enabled", False),
            "sl_grace_minutes":     em_state.get("sl_grace_minutes"),
            # Absolute worst-case floor price + on/off state — see
            # ExitManager.to_dict()'s doc comment (2026-09-15 floor-toggle
            # feature). Lets the card show "floor $X.XX" during a grace
            # countdown and the Advanced sheet pre-select the toggle.
            "sl_outer_floor":       em_state.get("sl_outer_floor"),
            "sl_floor_enabled":     em_state.get("sl_floor_enabled", True),
            # Post-TP1 breakeven grace (config + live countdown) and whether the
            # floor is a custom price — see ExitManager.to_dict().
            "be_grace_seconds":    em_state.get("be_grace_seconds"),
            "be_grace_active":     em_state.get("be_grace_active", False),
            "be_grace_deadline":   em_state.get("be_grace_deadline"),
            "sl_floor_custom":     em_state.get("sl_floor_custom", False),
            # Current runner/cascade CONFIGURATION for this trade (see
            # ExitManager.to_dict()) — 2026-08-04 fix: this payload used to
            # omit these entirely even though to_dict() included them, so
            # the very next tick after a runner_mode edit silently reverted
            # the mobile client's optimistic patch (setData() on the client
            # is a full replace, not a merge) back to undefined, making an
            # edit look like it never took effect the moment you reopened
            # the Edit sheet.
            "runner_mode":          em_state.get("runner_mode", "trail"),
            "cascade_enabled":      em_state.get("cascade_enabled", True),
            "runner_hold_eod":      em_state.get("runner_hold_eod", False),
            # Limit sell ladder: the sheet's live Bid / Mid / Ask row, and how
            # many contracts are resting in limit sells vs still free.
            "bid":                  _bbo[0],
            "ask":                  _bbo[1],
            "qty_working":          _working,
            "qty_available":        max(0, em.qty_remaining - _working),
            # Chart trade overlay (display only). realized_pnl + pnl is the
            # trade's total; pnl above stays unrealized-on-remaining as before.
            "realized_pnl":         round(self._overlay_realized_pnl, 2),
            "underlying_price":     self._last_underlying_price,
            "entry_underlying":     self._overlay_entry_underlying,
            "delta":                _delta,
            "delta_source":         _delta_source,
            "delta_age_s":          _delta_age,
            "delta_conversion_eligible": overlay_delta_conversion_eligible(_delta_source, _delta_age),
            "quote_age_s":          round(time.time() - getattr(self, "_last_stream_tick_wall", time.time()), 1),
            "be_stop_active":       em.be_stop_active,
            "be_level":             round(em.breakeven_level(), 4),
            # Chart stop set by stock price (None: the stop is a premium).
            "sl_stock_price":       em_state.get("sl_stock_price"),
            "qty_entered":          em.qty,
            "strategy_name":        self.strategy_name,
            # The one TP ladder (engine TP1/TP2 + chart/Edit lines, premium
            # order) with each level's stock price from the snapshot delta
            # (spec 2026-11-10 §7). stock_price is None — never guessed —
            # when delta/underlying/mid is missing; the client labels that.
            "tp_ladder":            self._ladder_with_stock(em, mid, display_delta=_delta),
        })
        self._maybe_refresh_overlay_delta()
        return payload

    def _ladder_with_stock(self, em, mid: float, display_delta=None) -> list:
        """em.ladder() + stock_price = underlying + (premium − mid) / delta.
        A user line keeps the stock price it was drawn at only as its label
        source; the live projection here is what the chart plots. A
        stock-only line (no premium — set by stock price, no delta) has
        nothing to project from: its stored stock price IS its position,
        so it is kept as-is.

        ``display_delta`` is the per-call display delta (real or estimated)
        from _overlay_delta_for_display. It is passed in rather than read
        from the cache because estimates are never stored in the
        real-greeks cache. When omitted, only the cached real delta is
        used."""
        try:
            ladder = em.ladder() if hasattr(em, "ladder") else []
        except Exception:
            return []
        if display_delta is not None:
            delta = display_delta
        elif getattr(self, "_overlay_delta_source", None) in OVERLAY_DELTA_REAL_SOURCES:
            delta = self._overlay_delta
        else:
            delta = None
        u = self._last_underlying_price
        for x in ladder:
            if x.get("premium") is None:
                continue                                  # stock line: keep its trigger
            x["stock_price"] = (round(u + (x["premium"] - mid) / delta, 2)
                                if delta and u is not None and mid is not None else None)
        return ladder

    @staticmethod
    def _snapshot_delta(snap):
        """Delta out of an Alpaca option snapshot, whatever shape it arrives
        in (object with .greeks, or a plain dict). None when greeks are
        absent — the INDICATIVE feed omits them, which is a normal case,
        not an error."""
        if snap is None:
            return None
        greeks = snap.get("greeks") if isinstance(snap, dict) else getattr(snap, "greeks", None)
        if greeks is None:
            return None
        delta = greeks.get("delta") if isinstance(greeks, dict) else getattr(greeks, "delta", None)
        return float(delta) if delta is not None else None

    def _overlay_real_delta_fresh(self, now: float | None = None) -> bool:
        """A real (greeks-sourced) delta young enough to draw from."""
        if self._overlay_delta is None:
            return False
        if getattr(self, "_overlay_delta_source", None) not in OVERLAY_DELTA_REAL_SOURCES:
            return False
        now = time.monotonic() if now is None else now
        return now - self._overlay_delta_at <= OVERLAY_DELTA_STALE_S

    def _overlay_delta_for_display(self, mid: float | None):
        """(delta, source, age_s) the chart should draw from right now.

        Fresh real greeks win. Otherwise — no greeks ever landed
        (2026-12-14), or the real delta went stale while refreshes keep
        missing — estimate delta from the live premium (Black-Scholes
        with IV implied from mid; see black_scholes.estimated_delta) and
        report age 0: it is recomputed from the current spot/premium on
        every push, so it is an estimate of NOW, not a seed.

        The estimate is returned per call and NEVER stored in
        _overlay_delta/_overlay_delta_source/_overlay_delta_at. Those
        fields are the real-greeks cache only. That separation is the
        race fix from the 2026-12-14 review: a greeks refresh landing
        while an estimate is being computed can no longer interleave
        value/source/timestamp writes and label the estimate as fresh
        snapshot greeks. Display only — exits never read this, and
        conversion requires real greeks (see
        overlay_delta_conversion_eligible).
        """
        now = time.monotonic()
        if self._overlay_real_delta_fresh(now):
            return (self._overlay_delta, self._overlay_delta_source,
                    round(now - self._overlay_delta_at, 1))
        est = None
        try:
            symbol = self.contract_symbol or ""
            strike, expiry_str = self._parse_occ_symbol(symbol)
            option_type = "PUT" if symbol[-9:-8] == "P" else "CALL"
            expiry = datetime.strptime(expiry_str, "%Y-%m-%d")
            close_et = ET.localize(expiry.replace(hour=16, minute=0))
            years = (close_et - datetime.now(ET)).total_seconds() / (365.0 * 86400.0)
            est = _bs_estimated_delta(
                spot=self._last_underlying_price or 0.0,
                strike=strike,
                premium=mid or 0.0,
                years_to_expiry=years,
                option_type=option_type,
            )
        except Exception:
            est = None
        if est is not None:
            return round(float(est), 4), "estimated", 0.0
        # No estimate can be anchored. Pass through only a real cached
        # delta with its true source/age (stale is labelled stale by the
        # client); never resurrect a non-real cached value.
        if (self._overlay_delta is not None
                and getattr(self, "_overlay_delta_source", None) in OVERLAY_DELTA_REAL_SOURCES):
            return (self._overlay_delta, self._overlay_delta_source,
                    round(now - self._overlay_delta_at, 1))
        return None, None, None

    def _maybe_refresh_overlay_delta(self, force: bool = False) -> None:
        """Refresh the chart overlay's cached delta off-thread: at most every
        OVERLAY_DELTA_REFRESH_S (300s, Kareem 2026-11-02 — delta changes
        minimally, 5 minutes is enough for an idea of TP) once a fresh
        real delta has landed, every OVERLAY_DELTA_RETRY_S (30s) while
        none has, or immediately when force=True (a state change: entry,
        TP hit, trade closed). Never per tick, never on the exit path.
        Display only — exits never read this value.

        2026-11-02 fix (revised): the old code took delta from the
        snapshot alone and swallowed every failure at debug level, so
        when snapshot greeks were absent the delta stayed None forever
        and the client silently drew no TP1/TP2/SL/BE lines at all.
        The first fix fell back to an INDICATIVE chain — which omits
        Greeks by design. The watchlist contract detail screen DOES
        return Greeks, from get_contract_snapshot: an OptionChainRequest
        with NO feed and NO expiration filter. This refresh now uses
        that exact call: snapshot first (its own try block, so a throw
        cannot skip the chain), then a no-feed chain for the trade's
        expiry, then a no-feed full chain as a last resort.

        2026-12-14: that fallback returned no greeks for a whole trade
        and the 300s cadence never escalated, so the lines vanished
        again. Now a miss retries in 30s, the chart draws from an
        estimated delta meanwhile (_overlay_delta_for_display), and
        every miss logs WHY each source came back empty (absent
        contract vs greeks absent vs threw) at warning/info level —
        diagnosable from logs, not a screenshot."""
        if not self.trade_taken or not self.contract_symbol or self._overlay_delta_inflight:
            return
        cadence = (OVERLAY_DELTA_REFRESH_S if self._overlay_real_delta_fresh()
                   else OVERLAY_DELTA_RETRY_S)
        since_try = time.monotonic() - getattr(self, "_overlay_delta_try_at", 0.0)
        if not force and since_try < cadence:
            return
        if force and since_try < 5:
            return
        self._overlay_delta_inflight = True
        symbol = self.contract_symbol

        def _fetch():
            delta = None
            source = None
            reasons = []
            # Snapshot first, in its OWN try block — a snapshot throw must
            # never skip the chain fallback (the 2026-11-02 bug).
            try:
                from alpaca.data.requests import OptionSnapshotRequest
                snaps = self.option_client.get_option_snapshot(OptionSnapshotRequest(symbol_or_symbols=symbol))
                if isinstance(snaps, dict):
                    snap = snaps.get(symbol)
                else:
                    snap = getattr(getattr(snaps, "snapshots", None), "get", lambda _s: None)(symbol)
                delta = self._snapshot_delta(snap)
                source = "snapshot" if delta is not None else None
                if delta is None:
                    reasons.append("snapshot: contract absent" if snap is None
                                   else "snapshot: no greeks")
            except Exception as snap_exc:
                reasons.append(f"snapshot: {type(snap_exc).__name__}: {snap_exc}")
            if delta is None:
                # Watchlist call, exactly as get_contract_snapshot does it:
                # OptionChainRequest with NO feed and NO expiration filter.
                # The INDICATIVE feed omits Greeks; the no-feed chain
                # returns them (verified on the watchlist detail screen,
                # 2026-11-02: SPY $800 Nov 13 CALL, delta 0.0180).
                # Try the trade's own expiry first (cheaper), then the
                # full no-filter chain as a last resort.
                try:
                    from alpaca.data.requests import OptionChainRequest
                    from datetime import date as _date
                    _, expiry_str = self._parse_occ_symbol(symbol)
                    expiry = _date.fromisoformat(expiry_str)
                    for chain_source, req in (
                        ("chain", OptionChainRequest(
                            underlying_symbol=self.ticker,
                            expiration_date=expiry)),
                        ("chain-full", OptionChainRequest(
                            underlying_symbol=self.ticker)),
                    ):
                        try:
                            chain = self.option_client.get_option_chain(req)
                            chain_snap = chain.get(symbol) if isinstance(chain, dict) else None
                            # Alpaca chain is a dict-like mapping, not a
                            # plain dict — fall back to .get on any mapping.
                            if chain_snap is None and hasattr(chain, "get"):
                                chain_snap = chain.get(symbol)
                            delta = self._snapshot_delta(chain_snap)
                            if delta is not None:
                                source = chain_source
                                break
                            reasons.append(f"{chain_source}: contract absent"
                                           if chain_snap is None
                                           else f"{chain_source}: no greeks")
                        except Exception as chain_exc:
                            reasons.append(f"{chain_source}: "
                                           f"{type(chain_exc).__name__}: {chain_exc}")
                except Exception as chain_exc:
                    reasons.append(f"chain setup: "
                                   f"{type(chain_exc).__name__}: {chain_exc}")
            try:
                if delta is not None and symbol == self.contract_symbol:
                    self._overlay_delta = round(float(delta), 4)
                    self._overlay_delta_source = source
                    self._overlay_delta_at = time.monotonic()
                elif symbol == self.contract_symbol:
                    # One line per miss, with the reason each source came
                    # back empty. Warning while the chart is running on
                    # an estimate (or nothing); info when a fresh real
                    # delta is already in hand and this was just a
                    # scheduled refresh missing.
                    state = ("no real delta yet (estimated display)"
                             if self._overlay_delta is None
                             else f"real delta {time.monotonic() - self._overlay_delta_at:.0f}s old")
                    log = (logger.info if self._overlay_real_delta_fresh()
                           else logger.warning)
                    log("[ORBEngine] overlay delta refresh missed for %s (%s) — %s; "
                        "retrying greeks in %ss",
                        symbol, "; ".join(reasons) or "no sources tried", state,
                        OVERLAY_DELTA_REFRESH_S if self._overlay_real_delta_fresh()
                        else OVERLAY_DELTA_RETRY_S)
            except Exception as e:
                logger.warning("[ORBEngine] overlay delta refresh failed for %s: %s", symbol, e)
            finally:
                # Stamp the ATTEMPT even on failure so a dead endpoint is
                # retried on cadence (30s while no fresh real delta, 300s
                # once one lands), not hammered. _overlay_delta_at is
                # only stamped when a REAL delta actually lands — it is
                # the cached greeks' age. Estimates never touch it.
                if symbol == self.contract_symbol:
                    self._overlay_delta_try_at = time.monotonic()
                self._overlay_delta_inflight = False

        threading.Thread(target=_fetch, daemon=True, name=f"overlay-delta-{self.ticker}").start()

    def _seed_restored_cascade_peak(self, row, stages, entry_premium):
        """Seed cascade peak (and runner trail floor) on position recovery.

        Before 2026-11-02, a restart left _cascade_peak = None even for a
        trade already past TP1, so cascade could never re-arm — on
        2026-11-02 the SPY RIDER trade sat with 2 contracts after TP2,
        fell from a $2.68 peak through its $1.87 cascade trigger, and
        trimmed nothing, because both test-eng deploys that morning had
        wiped the peak. The true peak is not persisted anywhere, so
        seed from the highest level the trade is KNOWN to have reached
        (TP2 fill/level if TP2 hit, else TP1 fill/level, else entry) —
        an INFERRED floor, logged as such. A floored peak gives a lower
        trigger than the true peak, so cascade fires later (on a larger
        give-back) rather than earlier — the safe direction, and the
        trigger still sits above entry, so a trim still banks profit by
        construction. Per-tick peak tracking resumes from here, so the
        peak only ever rises after restore.
        """
        em = self.exit_manager
        if not (em.tp1_hit and em.qty_remaining > 1
                and em._cascade_enabled and em._cascade_peak is None):
            return None
        peak_candidates = [entry_premium]
        if row.get("tp1_price") is not None:
            peak_candidates.append(float(row["tp1_price"]))
        if row.get("tp1_premium") is not None:
            peak_candidates.append(float(row["tp1_premium"]))
        if em.tp2_hit:
            if row.get("tp2_price") is not None:
                peak_candidates.append(float(row["tp2_price"]))
            if row.get("tp2_premium") is not None:
                peak_candidates.append(float(row["tp2_premium"]))
        # Fired chart / Edit TP lines are known-reached levels too (a line
        # that replaced TP1 leaves no tp1_premium on the row).
        if hasattr(em, "rung_hit_premiums"):
            peak_candidates.extend(em.rung_hit_premiums())
        for _stage in (stages or []):
            if isinstance(_stage, dict) and _stage.get("price") is not None:
                try:
                    peak_candidates.append(float(_stage["price"]))
                except (TypeError, ValueError):
                    pass
        restored_peak = max(peak_candidates)
        em._cascade_peak = restored_peak
        if em._runner_mode == "trail":
            trail_pct = em.profile.get("runner_trail_pct", 0.18)
            trail_floor = max(
                float(row["tp1_price"]) if row.get("tp1_price") is not None else entry_premium,
                entry_premium) * (1 - trail_pct)
            em.runner_trail = max(em.runner_trail, trail_floor)
        try:
            em._log_decision(
                "CASCADE_PEAK_RESTORED", peak=round(restored_peak, 4),
                trigger=round(em.cascade_trigger_level(), 4),
                provenance="INFERRED",
                note="true pre-restart peak not persisted; floor from hit levels")
        except Exception:
            pass
        return restored_peak

    def _skip(self, reason: str):
        """
        Mark the session as skipped with a reason code and persist to Supabase.

        NOTE: Called by calculate_orb and on_price_tick whenever a filter or
        time-limit condition prevents trading for the rest of the session.
        No push notification fires here — a skip is visible on demand via the
        Trade Log's "no-trade sessions" list and the Debug tab, which is
        enough; a push per skipped session/profile/ticker was repetitive.
        """
        self.session_skipped = True
        self.skip_reason = reason
        self._end_gate_watch("expired", f"session skipped ({reason})")
        self.logger.log_skip(self.ticker, reason, self.session_date, self.profile_key,
                             strategy_id=self.strategy_id)
        logger.info("[ORBEngine] Session skipped: %s", reason)
        self.debug.emit("WARN", f"Session skipped: {reason}")

    # ── Data helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _compute_vwap(bars) -> float | None:
        """
        VWAP = Σ(close × volume) / Σ(volume) over the provided bars.
        Returns None when bars are empty or total volume is zero.
        """
        try:
            total_pv = sum(b.close * b.volume for b in bars if b.volume)
            total_v  = sum(b.volume           for b in bars if b.volume)
            return round(total_pv / total_v, 4) if total_v > 0 else None
        except Exception:
            return None

    # ── Runner technical invalidation exit ─────────────────────────────────────

    _RUNNER_ZONES_MAX_AGE_SEC = 60

    # ── MUSE_REVERSAL (spec §10) ────────────────────────────────────────────
    def _muse_intraday_score(self, direction: str, price: float) -> tuple:
        """Intraday-only composite subtotal for MUSE_REVERSAL, 0..6.

        Uses compute_composite on 5-minute closes spanning several
        sessions — prior sessions from entry_check_service's per-day cache
        (prewarmed at ORB calc, so no mid-session download waits) + today
        rebuilt from the hub's live 1-minute bars. This is the same series
        the entry-check composite already uses.
        Daily closes are passed as None — daily rows become missing and
        are NOT counted, by design (spec §10.2). Returns (score, detail)
        where detail is the three intraday direction-adjusted scores.
        Fail closed: any error or too few bars returns (0, "insufficient").

        2026-11-10: the previous version resampled ONLY the hub's recent
        1-minute bars (240-bar cap = 48 five-minute buckets max) while
        compute_composite needs 15/35/50 bars for RSI/MACD/trend — trend
        could never score and the max was 4 < 5 required, so MUSE could
        never enter (zero trades Nov 2–10 despite scorer fires, e.g. the
        10:41 ET PUT @ $748.86 that armed and held but never entered).
        Do not revert to hub-only bars.
        """
        try:
            from services.composite_technicals import MIN_BARS_TREND, compute_composite
            from services.entry_check_service import closes_5m
            recent = self._hub.get_recent_bars(self.ticker) or []
            if len(recent) < 30:
                return 0, "insufficient bars"
            closes_1m = [(getattr(b, "ts", None), getattr(b, "close", None))
                         for b in recent]
            closes = closes_5m(self.ticker, closes_1m)
            if closes is None or len(closes) < MIN_BARS_TREND:
                return 0, "insufficient 5m bars"
            comp = compute_composite(direction, price, daily_closes=None,
                                     closes_5m=closes,
                                     vwap=self._live_session_vwap(),
                                     orh=self.orh, orl=self.orl)
            rows = {r["key"]: r["score"] for r in comp.get("indicators", [])}
            fav = 0
            detail = {}
            for k in ("rsi_intraday", "macd", "trend_intraday"):
                s = rows.get(k)
                fav += max(0, s) if s is not None else 0
                detail[k] = s
            return fav, str(detail)
        except Exception:
            logger.error("[ORBEngine] MUSE intraday score failed for %s", self.ticker, exc_info=True)
            return 0, "error"

    def _muse_on_bar(self, bar) -> None:
        """Pre-entry MUSE_REVERSAL check, called from on_bar per 1m close.

        Only runs when armed by a scorer fire and no trade is open.
        Feeds the VWAP hold tracker; when the hold completes, checks
        the intraday subtotal (>= 5 of 6, >= 6 in account confirmation
        mode) and, if it passes, enters
        with gate_result=False — the muse gate already passed, so the
        composite gate must NOT re-run (that is the 2026-11-02 block).
        _enter_trade still enforces active (paused => no entry),
        the cross-engine same-direction conflict pause, and the
        contract/capital guards. Window: ORB close + profile
        breakout_time_limit_min (240 for MUSE_REVERSAL); a hold that
        completes after the deadline disarms without entering.
        """
        if not getattr(self, "_muse_armed", False) or self.trade_taken:
            return
        tracker = getattr(self, "_muse_hold_tracker", None)
        direction = getattr(self, "_muse_direction", None)
        if tracker is None or not direction:
            return
        vwap = self._live_session_vwap()
        if vwap is None or bar.close is None:
            return
        if not tracker.feed(bar.close, vwap):
            return
        # Hold complete — check the window, then the technicals.
        from datetime import datetime as _dt
        orb_close = _dt.now(ET).replace(hour=9, minute=45, second=0, microsecond=0)
        limit = int(self.profile.get("breakout_time_limit_min", 240))
        if _dt.now(ET) > orb_close + timedelta(minutes=limit):
            self._muse_armed = False
            self.debug.emit("INFO", "MUSE_REVERSAL hold completed after window — disarmed")
            return
        # CodeRabbit PR #118: the VWAP-side check must run before
        # the score check, on every bar after the hold completes
        # - not only when the score is below 5. A close back
        # across VWAP resets the hold and must never enter,
        # whatever the score on that bar is.
        if ((direction == "PUT" and bar.close > vwap) or
                (direction == "CALL" and bar.close < vwap)):
            tracker.reset()
            self.debug.emit("INFO",
                            "MUSE_REVERSAL hold lost on VWAP cross - timer reset")
            return
        score, detail = self._muse_intraday_score(direction, bar.close)
        # Confirmation mode (0.8.05): the technicals bar rises 5 -> 6 once
        # the account is past the soft cap. 6 is the scorer's max (three
        # terms of at most +2), so confirmation requires a perfect
        # intraday score — stricter than the normal 5, but reachable
        # (CodeRabbit PR #126: 7 was unreachable, so no MUSE entry could
        # pass after the soft cap).
        need = (account_risk.MUSE_CONFIRM_TECHNICALS_MIN
                if account_risk.mode(self.paper) == account_risk.CONFIRMATION else 5)
        if score >= need:
            self._muse_armed = False
            # Fresh reclaim state for the new trade (never reuse a
            # stale pending flag from a previous trade this session).
            if getattr(self, "_muse_reclaim_tracker", None) is not None:
                self._muse_reclaim_tracker.reset()
            self._muse_reclaim_pending = False
            logger.info("[ORBEngine] MUSE_REVERSAL hold + technicals passed "
                        "%s %s score=%d detail=%s — entering",
                        direction, self.ticker, score, detail)
            self._enter_trade(direction, bar.close, gate_result=False)
        else:
            # Hold completed but technicals not there yet: keep the
            # tracker complete and re-check each following bar. The
            # VWAP-side check above already reset the hold on any
            # close back across VWAP, so nothing is needed here.
            # Emit the failing score (once per distinct value) so a
            # starved gate is visible in /strategy/debug-logs instead
            # of failing silently every bar — 2026-11-10, the gate
            # failed for 8 days with no row at all.
            last = getattr(self, "_muse_last_score_log", None)
            if detail != last:
                self._muse_last_score_log = detail
                self.debug.emit("INFO",
                                f"MUSE_REVERSAL hold complete — technicals {score}/{need} "
                                f"({detail}) — waiting")

    def _persist_runner_state(self) -> None:
        """0.8.21: write the TP1-clock start, wrong-side VWAP closes and
        original-stop grace start into exit_overrides when they change, so
        a restart resumes the clock instead of granting a fresh one (or
        losing the streak). Transition-only; best-effort like the other
        runner/grace persists."""
        em = self.exit_manager
        if em is None or not self.active_trade_id or not em._structure_hold_active:
            return
        state = em.runner_persist_state()
        key = (self.active_trade_id, repr(state))
        if getattr(self, "_runner_state_persisted", None) == key:
            return
        try:
            ok = self.logger.update_exit_levels(
                trade_id=self.active_trade_id, exit_overrides_patch=state)
            # Advance the key only on a successful write — a False return
            # (or exception) retries on the next tick.
            if ok:
                self._runner_state_persisted = key
        except Exception:
            logger.error("[ORBEngine] Failed to persist runner clock state", exc_info=True)

    def _feed_runner_exit(self, bar: OrbBar) -> None:
        """Bar-cadence feed for ExitManager's runner exit (runner_exit_enabled).
        Seeds swings/RSI from the hub's session bars on first use (the
        current bar is already the hub buffer's last entry), then hands each
        closed bar over with the nearest zones (cached, refreshed off-thread —
        zone_engine can block on a fetch) and the live session VWAP. The sell
        itself happens on the next evaluate() tick, through the protective
        close path (RUNNER_INVALIDATION is not a price-seeking reason)."""
        em = self.exit_manager
        if getattr(em, "_runner_exit", None) is None:
            # No invalidation tracker, but a structure-hold's TP1 clock
            # still needs the 5m-vs-VWAP closes.
            if getattr(em, "_structure_hold_active", False) and em.tp1_hit:
                em.on_runner_bar(bar, None, self._live_session_vwap(),
                                 clock_vwap=lambda: self._clock_session_vwap(bar))
                self._persist_runner_state()
            return
        try:
            if em.runner_exit_needs_seed:
                if self.profile_key == "REVERSAL":
                    em._runner_exit.orb_override = False   # reversal levels are phase 2
                recent = self._hub.get_recent_bars(self.ticker)
                today = datetime.now(ET).date()
                em.seed_runner_bars([b for b in recent[:-1]
                                     if b is not bar and getattr(b, "ts", None) and b.ts.date() == today])
            if not em.tp1_hit:
                em.on_runner_bar(bar)   # keeps history warm; inert pre-TP1
                return
            fired = em.on_runner_bar(bar, self._runner_zones(), self._live_session_vwap(),
                                    clock_vwap=lambda: self._clock_session_vwap(bar))
            self._persist_runner_state()
            if fired:
                n = em.runner_exit_sell_qty()
                self.debug.emit("WARN", f"Runner invalidation ({fired['trigger']}) on {em._runner_exit.bar} "
                                        f"close ${fired['close']:.2f} — "
                                        + (f"selling {n} of {em.qty_remaining} contract(s)"
                                           + (", final runner kept" if n < em.qty_remaining else "")
                                           if n > 0 else
                                           f"final runner exempt, holding {em.qty_remaining}"),
                                {"runner_exit": fired})
        except Exception:
            logger.error("[ORBEngine] runner exit feed failed for %s", self.ticker, exc_info=True)

    def _runner_zones(self) -> list:
        """Last fetched zone bands (support + resistance) for this ticker;
        kicks off a background refresh when older than a minute."""
        cache = getattr(self, "_runner_zone_cache", None)
        age = time.time() - cache[0] if cache else None
        if (age is None or age > self._RUNNER_ZONES_MAX_AGE_SEC) and not getattr(self, "_runner_zone_inflight", False):
            self._runner_zone_inflight = True

            def _refresh():
                try:
                    from services.strategy.zone_engine import zones as _zones
                    z = _zones(self.ticker)
                    if not z.get("error"):
                        self._runner_zone_cache = (time.time(), list(z.get("support") or []) +
                                                   list(z.get("resistance") or []))
                except Exception:
                    logger.warning("[ORBEngine] runner zones refresh failed for %s", self.ticker, exc_info=True)
                finally:
                    self._runner_zone_inflight = False

            threading.Thread(target=_refresh, daemon=True, name=f"RunnerZones-{self.ticker}").start()
        return cache[1] if cache else []

    def on_bar(self, bar: OrbBar):
        """
        Hub callback: a new underlying bar arrived for this ticker.

        Caches the latest underlying price and, once the opening range is set,
        drives the per-bar decision loop. The option price comes from the live
        stream (_current_option_price) or a REST fallback so exits can evaluate
        even without an active option stream.

        NOTE: Invoked on the OrbService asyncio-loop thread. on_price_tick is
        thread-safe (self._tick_lock).
        """
        if bar.close is None:
            return
        self._last_underlying_price = bar.close

        # Feed the cascade tracker at bar cadence (not quote cadence — inter-bar
        # quotes repeat the same underlying price and would reset the counter).
        # Cascade now judges candle color (open vs. close) rather than a
        # cross-bar close comparison — see ExitManager.on_underlying_bar. If a
        # provider ever omits open on a bar, fall back to close (a "doji" with
        # no information) rather than crashing or guessing a direction.
        if self.trade_taken and self.exit_manager:
            bar_open = bar.open if bar.open is not None else bar.close
            self.exit_manager.on_underlying_bar(bar_open, bar.close, ts=bar.ts,
                                                high=bar.high, low=bar.low)
            self._feed_runner_exit(bar)
            self._maybe_refresh_overlay_delta()
            if self.profile_key == "MUSE_REVERSAL" and getattr(self, "_muse_reclaim_tracker", None) is not None:
                vwap = self._live_session_vwap()
                if vwap is not None and self._muse_reclaim_tracker.feed(bar.close, vwap):
                    self._muse_reclaim_pending = True

        # Only act once the ORB is established and the session isn't skipped.
        # getattr guards the brief __init__ window before _reset_session_state runs.
        if not getattr(self, "orh", None) or getattr(self, "session_skipped", False):
            return

        self._on_bar_gate_watch(bar.close)
        self._on_bar_pending_confirmation(bar.close)

        if self.profile_key == "MUSE_REVERSAL":
            self._muse_on_bar(bar)

        # Bar-close confirmation: after the 3-minute OrbService signal the engine
        # waits for a 1-minute bar to CLOSE on the correct side of the ORH/ORL
        # before entering. A wick or momentary tick above the level is not enough.
        # A failed bar re-arms (up to max_retest_attempts) rather than giving up
        # after a single fakeout bar — mirrors the ORH/ORL retest cap upstream.
        if getattr(self, "_bar_confirm_pending", False) and not self.trade_taken:
            direction = self._bar_confirm_direction or ""
            orh = self.orh or 0.0
            orl = self.orl or 0.0
            level = orh if direction == "CALL" else orl
            level_str = f"{level:.2f}"
            side_str  = "above ORH" if direction == "CALL" else "below ORL"
            confirmed = bar.close > level if direction == "CALL" else bar.close < level

            # Track the best price reached (correct side) even on a bar that
            # ultimately closes back inside the range — purely informational,
            # but useful in the debug log to see how close a retry came.
            touched_correct_side = (
                (direction == "CALL" and bar.high is not None and bar.high > level) or
                (direction == "PUT" and bar.low is not None and bar.low < level)
            )
            if touched_correct_side:
                touch_price = bar.high if direction == "CALL" else bar.low
                if self._bar_confirm_extension is None:
                    self._bar_confirm_extension = touch_price
                elif direction == "CALL":
                    self._bar_confirm_extension = max(self._bar_confirm_extension, touch_price)
                else:
                    self._bar_confirm_extension = min(self._bar_confirm_extension, touch_price)

            if confirmed:
                self.debug.emit("SUCCESS",
                    f"Bar-close confirmed {direction} breakout — "
                    f"bar closed at {bar.close:.2f} ({side_str} {level_str}) — entering")
                self._bar_confirm_pending   = False
                self._bar_confirm_direction = None
                self._enter_trade(direction, bar.close)
                return

            max_attempts = self.profile.get("max_retest_attempts", 1)
            if self._bar_confirm_attempt >= max_attempts:
                self.debug.emit("WARN",
                    f"Bar-close fakeout — {direction} pending but bar closed at "
                    f"{bar.close:.2f}, did not clear {level_str} — exhausted after "
                    f"{self._bar_confirm_attempt} retry(ies), entry cancelled")
                self._bar_confirm_pending   = False
                self._bar_confirm_direction = None
                self._bar_confirm_price     = None
                self._bar_confirm_extension = None
            else:
                self._bar_confirm_attempt += 1
                self.debug.emit("WARN",
                    f"Bar-close fakeout — {direction} pending but bar closed at "
                    f"{bar.close:.2f}, did not clear {level_str} — re-armed "
                    f"(attempt {self._bar_confirm_attempt}/{max_attempts}), "
                    f"best reach so far {self._bar_confirm_extension:.2f}")
            return

        self.on_price_tick(
            current_price=bar.close,
            current_volume=bar.volume,
            current_option_price=self._get_option_price(),
        )

    def _fetch_opening_range_bar(self) -> "OrbBar | None":
        """
        Fetch the 09:30–09:45 ET opening range directly from Alpaca REST as a
        SINGLE 15-minute bar, rather than assembling it from up to fifteen
        separately-monitored 1-minute bars. Alpaca's own aggregation already
        gives the exact high/low/close/volume for the window in one bar —
        there's nothing to gain from also buffering per-minute ticks (via the
        hub or a 1-min REST loop) just to compute max/min across them
        ourselves, and this removes calculate_orb()'s dependency on
        OrbService/the hub having been running since 09:30 (the reason the
        old two-path hub-buffer-primary / REST-fallback design existed).
        """
        now_et = datetime.now(ET)
        start  = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        end    = start + timedelta(minutes=ORB_WINDOW_MINUTES)

        if now_et < end:
            logger.warning("[ORBEngine] Opening-range window still open for %s (%s < %s)",
                           self.ticker, now_et.time(), end.time())
            return None

        # Retry a transient REST failure a couple of times before giving up.
        # 2026-07-30 incident: right after a process restart mid-session (the
        # "late start" catch-up in scheduler.py), a single failed REST call
        # used to fall straight through to _skip("NO_DATA"), which is STICKY
        # for the rest of the day — one transient blip right after a cold
        # restart permanently killed every strategy's trading for the
        # remaining session. A restart is exactly when this call is most
        # likely to hit a brief hiccup, so it's exactly when a retry matters.
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                req = StockBarsRequest(
                    symbol_or_symbols=self.ticker,
                    timeframe=TimeFrame(ORB_WINDOW_MINUTES, TimeFrameUnit.Minute),
                    start=start,
                    end=end,
                    feed="iex",
                )
                resp = self.stock_client.get_stock_bars(req)
                # resp is a BarSet — a pydantic BaseModel, NOT a dict. It has
                # no .get() (that raised AttributeError on every attempt,
                # confirmed against the installed alpaca-py locally); index
                # into its underlying .data dict instead, which is a real
                # dict and supports .get() properly.
                raw_bars = resp.data.get(self.ticker, [])
                if raw_bars:
                    rb = raw_bars[0]
                    if rb.high is not None and rb.low is not None:
                        ts = rb.timestamp
                        ts = ET.localize(ts) if ts.tzinfo is None else ts.astimezone(ET)
                        bar = OrbBar(ticker=self.ticker, ts=ts, open=rb.open, high=rb.high,
                                    low=rb.low, close=rb.close, volume=rb.volume or 0)
                        logger.info("[ORBEngine] Opening-range bar fetched for %s "
                                    "(attempt %d/%d) — O=%.2f H=%.2f L=%.2f C=%.2f V=%d",
                                    self.ticker, attempt, max_attempts,
                                    bar.open, bar.high, bar.low, bar.close, bar.volume)
                        return bar
                logger.warning("[ORBEngine] No opening-range bar for %s (%s–%s) from Alpaca REST "
                               "(attempt %d/%d)", self.ticker, start.time(), end.time(),
                               attempt, max_attempts)
            except Exception as e:
                logger.error("[ORBEngine] Opening-range bar fetch failed for %s (attempt %d/%d): %s",
                             self.ticker, attempt, max_attempts, e)
                # Also surfaced to the mobile Debug tab (logger.error above
                # only reaches Railway's own logs) — an exception here was
                # previously invisible short of pulling raw server logs,
                # which is exactly how the resp.get() AttributeError bug
                # (2026-08-26) went undetected for two full trading days.
                self.debug.emit("WARN", f"Opening-range bar fetch attempt {attempt}/{max_attempts} "
                                        f"raised {type(e).__name__}: {e}")

            if attempt < max_attempts:
                time.sleep(2)

        return None

    def _get_option_price(self) -> float | None:
        """
        Return the current option mid-price, three rungs deep:
          1. The live stream's last tick (_current_option_price) — fastest
             and most accurate whenever the stream is actually delivering.
          2. A REST NBBO quote (OptionLatestQuoteRequest) — the same call
             _resolve_contract uses at entry.
          3. Alpaca's own broker position mark (get_open_position) — the
             SAME call _engine_position_response already uses for the
             mobile position card's "Current" price, so it's a known-good,
             independently-verified source whenever both of the above come
             up empty. Last resort: it's the broker's own rendered mark,
             not a raw NBBO, so rungs 1-2 are preferred when available.

        Rung 2's ask/bid check is `is not None`, NOT truthiness — a real
        $0.00 bid is completely routine on a cheap, deep-OTM 0DTE contract
        and is a valid quote, not a missing one. This used to be a plain
        `and quote.bid_price` truthy check, which silently treated that
        $0.00 as "no quote at all" and returned None — and because the
        stream was ALSO dead for the same symbol (0 ticks for its entire
        life), that made this function return None on every single tick
        once the bid hit zero, which in turn made _process_tick skip exit
        evaluation entirely (see its own comment) for the rest of the
        trade. That's the 2026-10-01 incident this three-rung version
        fixes: a SPY put's stop-loss never fired because of exactly this.

        None only once all three have genuinely failed.

        Rung 1 additionally requires the stream to be *live* (a tick within
        STREAM_DEAD_AFTER_S): without this, a stream that dies mid-trade
        would keep serving its last tick forever and exits would evaluate
        against a frozen price.
        """
        if self._current_option_price is not None and self._stream_is_live():
            return self._current_option_price
        if not self.contract_symbol:
            return None
        try:
            from alpaca.data.requests import OptionLatestQuoteRequest
            oreq   = OptionLatestQuoteRequest(symbol_or_symbols=self.contract_symbol)
            quotes = self.option_client.get_option_latest_quote(oreq)
            quote  = quotes.get(self.contract_symbol)
            if quote and quote.ask_price is not None and quote.bid_price is not None:
                return (quote.ask_price + quote.bid_price) / 2
        except Exception as oe:
            logger.debug("[ORBEngine] option quote REST fallback failed: %s", oe)
        try:
            pos = self.trading_client.get_open_position(self.contract_symbol)
            if pos is not None and pos.current_price is not None:
                return float(pos.current_price)
        except Exception as oe:
            logger.debug("[ORBEngine] option position-mark fallback failed: %s", oe)
        return None

    def unsubscribe_data(self):
        """
        Detach this engine from the hub bar feed. Called when the strategy is
        deleted so the hub doesn't retain a stale callback (and the engine can
        be garbage-collected).
        """
        if self._subscribed_ticker is not None:
            self._hub.unsubscribe(self._subscribed_ticker, self.on_bar)
            self._hub.unsubscribe(self._subscribed_ticker, self._on_retest_event)
            if self._subscription_type == "reversal":
                self._hub.unsubscribe(self._subscribed_ticker, self.on_reversal_confirmed)
            else:
                self._hub.unsubscribe(self._subscribed_ticker, self.on_breakout_confirmed)
            self._subscribed_ticker = None
            self._subscription_type = None

    def _calculate_fib_levels(self) -> dict:
        """
        Compute Fibonacci extension targets from the ORB high/low.

        NOTE: Called once by calculate_orb after ORH and ORL are established.
        Levels are stored on the engine and passed to ExitManager and the trade log.
        """
        r = self.orb_range
        return {
            "up_1.0":   self.orh + r * 1.0,
            "up_1.618": self.orh + r * 1.618,
            "up_2.618": self.orh + r * 2.618,
            "dn_1.0":   self.orl - r * 1.0,
            "dn_1.618": self.orl - r * 1.618,
            "dn_2.618": self.orl - r * 2.618,
            "mid":      (self.orh + self.orl) / 2,
            "orh":      self.orh,
            "orl":      self.orl,
        }

    def get_account_info(self) -> dict | None:
        """
        Return a snapshot of the active Alpaca account (equity, cash, buying
        power, day-trade count, today's P&L).

        NOTE: Called by strategy_routes.py /account endpoint (which wants the
        general buying_power figure for account overview display) and by
        _enter_trade to validate buying power before order submission (which
        must use options_buying_power instead — see below).
        """
        try:
            acct = self.trading_client.get_account()
            buying_power = float(acct.buying_power)
            # Options orders are gated by a separate, stricter figure than
            # general margin buying_power — confirmed by Alpaca's own order
            # rejections, which report the constraint under this exact field
            # name. _enter_trade's pre-flight capital check used to compare
            # against plain buying_power, which reported enough headroom and
            # let doomed orders through to the broker every time (2026-07-08).
            # Falls back to buying_power if the attribute is absent (e.g. some
            # paper/cash accounts don't expose it) rather than blocking entirely.
            options_bp_raw = getattr(acct, "options_buying_power", None)
            options_buying_power = float(options_bp_raw) if options_bp_raw is not None else buying_power
            return {
                "equity":               float(acct.equity),
                "cash":                 float(acct.cash),
                "buying_power":         buying_power,
                "options_buying_power": options_buying_power,
                "day_trade_count":      acct.daytrade_count or 0,
                "pnl_today":            float(acct.equity) - float(acct.last_equity),
                "pnl_today_pct":        ((float(acct.equity) - float(acct.last_equity))
                                         / float(acct.last_equity) * 100)
                                        if float(acct.last_equity) > 0 else 0,
                "paper_mode":           self.paper,
            }
        except Exception as e:
            logger.error("[ORBEngine] get_account_info failed: %s", e)
            return None

    def session_state(self) -> dict:
        """
        Serialise the full in-memory session state for the /session API endpoint.

        NOTE: Called by strategy_routes.py GET /strategy/session on demand.
        """
        em = self.exit_manager
        return {
            "date":                       str(self.session_date),
            "ticker":                     self.ticker,
            "profile":                    self.profile_key,
            "trade_days":                 list(self.trade_days),
            "paper_mode":                 self.paper,
            "debug_mode":                 self.debug_enabled,
            "orh":                        self.orh,
            "orl":                        self.orl,
            "orb_range":                  self.orb_range,
            "fib_levels":                 self.fib_levels,
            "trade_taken":                self.trade_taken,
            "session_skipped":            self.session_skipped,
            "skip_reason":                self.skip_reason,
            "position":                   self.position,
            "contract":                   self.contract_symbol,
            "exit_state":                 em.to_dict() if em else None,
            "session_pnl":                round(self._session_realized_pnl, 2),
            "session_halted":             self._session_halted,
            "account_day_pnl":            round(account_risk.realized_pnl(self.paper), 2),
            "account_mode":                account_risk.mode(self.paper),
            "after_loss_done":             account_risk.after_loss_latched(self.paper),
            "daily_loss_limit":           self.profile.get("daily_loss_limit", 0),
            "re_entry_cooldown_min":      self.profile.get("re_entry_cooldown_min", 45),
            "gate_watch":                 self.gate_watch_public(),
            "last_loss_by_direction":     {
                k: {"pnl": round(v["pnl"], 2), "time": v["time"].isoformat()}
                for k, v in self._last_loss_by_direction.items()
            },
        }
