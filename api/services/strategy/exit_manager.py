"""
Profile-aware exit manager. All thresholds come from the profile dict.

Exit sequence:
  1. TP1 (confirmed over N ticks) — partial close, SL moves to entry.
  2. Cascade exit (v2) — after TP1, tracks the peak premium. When premium
     gives back cascade_retrace_pct (50%) of the peak gain, 2 consecutive
     1-min underlying bars against the trade by the close of the next full
     5-min bar sell cascade_close_pct of non-runner contracts. Never below
     breakeven; always preserves 1 runner contract.
  3. Runner — the final 1 contract exits at: TP2 (if reached), BE stop (entry price),
     EOD (15:58 ET), or manual.

TPs follow the strategy's percentages exactly: TP = entry x mult.
  (The old min_tp*_dollars floors were removed 2026-11-10 — they silently
  overrode the percentages on cheap entries. The keys stay in the profiles
  as inert legacy so stored overrides still validate.)

BULL DOG    — 10 contracts, TP1 +20% / $0.35 floor, cascade(50%)
THUNDER CAT — 6 contracts,  TP1 +20% / $0.25 floor, cascade(50%)
WOLF        — 3 contracts,  TP1 +15% / $0.20 floor, cascade(50%)
TREND RIDER — 6 contracts,  TP1 +15% / $0.30 floor, cascade(50%), be_hold runner
RETESTER    — 4 contracts,  TP1 +20% / $0.20 floor, cascade(50%), trail runner
REVERSAL    — 3 contracts,  TP1 +15% / $0.18 floor, cascade(50%), be_hold runner
"""

import json
import logging
import math
import pytz
from datetime import datetime, time, timedelta
from collections import deque

from services.strategy.profiles import grace_fields_for_minutes
from services.strategy.runner_exit import RunnerInvalidation

ET = pytz.timezone("America/New_York")
logger = logging.getLogger(__name__)

# Post-TP1 breakeven grace (2026-10-02 NVTS debrief: a 9:38 BE stop fired the
# instant price touched entry, costing ~$100 of the move that followed). A
# breach of the breakeven stop starts a fixed window — about one 1-minute
# candle — and at the END of it the stop is checked once: still at/below
# breakeven → sell; back above → hold. A bounce mid-window does NOT cancel
# it early; only the trader can (cancel_be_grace, from the edit sheet).
# Bypassed — sells immediately — by the worst-case floor and by the BE guard
# (the pre-TP1 stop price): grace can never let a trade that already banked
# TP1 fall past where its original stop sat. Per trade via the profile /
# exit_overrides key `be_grace_seconds` (0 disables, max 120).
BE_GRACE_DEFAULT_SECONDS = 60
BE_GRACE_MAX_SECONDS = 120

# ─── KILL-SWITCH (added 2026-08-04, re-enabled 2026-08-07) ─────────────────
# Originally hard-disabled both RUNNER_TRAIL_STOP and CASCADE_EXIT after
# runner_mode overrides weren't reliably persisting/taking effect (see
# docs/TODO.md — user reported "None" reverting to "trail" even after the
# runner_cascade migration) — a stale/reverted setting was force-selling
# contracts out from under the user. That persistence bug was NEVER
# root-caused; re-enabling this does not by itself fix it.
#
# Re-enabled 2026-08-07 as a deliberate choice, after a separate problem —
# trail closing the whole runner on a single unconfirmed tick, and cascade/
# trail firing too eagerly to let a real trend develop — was fixed
# independently (see the trail-confirm/incremental-sell/TP2-midpoint-gate
# logic below). That fix addresses "fires too fast," not "runner_mode
# silently reverts" — if the 08-04 persistence bug resurfaces, this is the
# switch to flip back to True, and the underlying override-persistence path
# (ORBEngine / TradeLogger.update_exit_levels) still needs its own look.
_RUNNER_TRAIL_HARD_DISABLED = False

# TP2-midpoint gate scaling (0.8.04, Nov 17 SPY 736P: peak ~4x entry, trail
# disarmed until premium fell to the TP1/TP2 midpoint, giving back 84% of the
# gain before arming). The midpoint gate only applies while the peak premium is
# at or below this multiple of TP2; past it the trail arms at its ratcheted floor.
TRAIL_MIDPOINT_GATE_MAX_MULT = 2.0
_CASCADE_EXIT_HARD_DISABLED = False

# Cascade v2 (trade-logging-cascade-v2 brief, 2026-11-01): replaces the v1
# "N consecutive against-bars after TP1" rule, which fired on 1m noise (Oct 30
# SPY 10:16 — a 3-bar bounce while every trend input still agreed). Arms at
# TP1; trigger = peak − retrace_pct × (peak − entry); then needs this many
# consecutive 1m bars against the trade, all closing by the next full 5m bar.
CASCADE_CONFIRM_BARS = 2
CASCADE_RETRACE_PCT_DEFAULT = 0.50

# Automatic runner structure-hold at TP2 (0.8.18, Kareem Dec 23 2026).
# Both TPs hitting is backward-looking — it says the move happened, not
# that anything is left. The hold therefore needs forward-looking
# confluence AT the TP2 fill (see decide_structure_hold): early enough
# that 0DTE theta isn't dominant, price on the trade's side of VWAP but
# not extended from it, composite re-scored STRONG, 9/21 EMA stack
# aligned. Passing swaps trail/cascade/BE for structure invalidation +
# a floor at the TP1 price; failing changes nothing.
STRUCTURE_HOLD_CUTOFF = time(11, 30)          # TP2 fill must be <= 11:30 ET
STRUCTURE_HOLD_VWAP_MAX_DIST_PCT = 0.35       # |price - VWAP| / VWAP, %
STRUCTURE_HOLD_COMPOSITE_MIN = 6              # composite STRONG threshold

# Runner TP1-clock exit (0.8.21, Kareem Dec 30 2026) — replaces the
# instant TP1 structure floor. Premium returning to the TP1 price starts
# a clock (it does NOT sell); the clock cancels if premium re-asserts
# >15% above TP1. After RUNNER_CLOCK_MINUTES at/below TP1 the runner sells
# ONLY IF RUNNER_VWAP_CLOSES_NEEDED consecutive 5-minute underlying closes
# sit on the wrong side of session VWAP — premium alone never closes it
# (0DTE theta decays an intact structure's premium on its own).
RUNNER_CLOCK_MINUTES = 25
RUNNER_CLOCK_CANCEL_PCT = 0.15
RUNNER_VWAP_CLOSES_NEEDED = 5
# Original pre-TP1 stop as a runner backstop under structure-hold: a
# breach starts this grace; recovery cancels; expiry sells.
RUNNER_SL_GRACE_SECONDS = 900


def _parse_iso_et(value):
    """ISO string -> aware ET datetime; None for missing/garbage (state
    restored from exit_overrides must never crash construction)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=ET) if dt.tzinfo is None else dt.astimezone(ET)

# Sentinel distinguishing "sl_grace_minutes not provided" (leave the current
# stop-type alone) from "sl_grace_minutes explicitly set to None" (switch to
# Hard Stop) in ExitManager.apply_overrides — None itself is a meaningful
# value here, so it can't double as the "not provided" default.
_UNSET = object()


def compute_exit_levels(entry_premium: float, profile: dict) -> tuple[float, float, float]:
    """
    Shared SL/TP1/TP2 calc — used by ExitManager.__init__ for a real position
    and by ORBEngine's pending-confirmation preview (before any order is
    placed), so the two numbers never drift apart.

    TPs follow the strategy's percentages exactly: TP = entry × mult.
    (2026-11-10: the old max(entry × mult, entry + min_dollars) floors
    silently overrode the strategy's percentages on cheap entries — a $0.90
    entry armed TP2 at $1.80 (+100%) against a +60% strategy, and the
    strategy screen (which shows only the percentages) looked wrong.
    min_tp1_dollars/min_tp2_dollars are no longer read; the keys stay in
    the profiles as legacy so stored strategy overrides still validate.)
    """
    hard_stop = entry_premium * (1 - profile["max_loss_pct"])
    tp1 = entry_premium * profile["tp1_mult"]
    tp2 = entry_premium * profile["tp2_mult"]
    return hard_stop, tp1, tp2


class ExitManager:
    def __init__(self, entry_premium: float, qty: int, fib_levels: dict,
                 direction: str, eod_close_time: str, profile: dict,
                 is_zero_dte: bool = True, v2_sink=None):
        # v2_sink: optional callable(event_dict) invoked for cascade
        # candidate/fire/blocked decisions so TradeLogger can persist them
        # as v2 events. Logging only — it never influences a decision, and
        # any exception inside it is swallowed here, never in evaluate().
        self.entry_premium  = entry_premium
        self.qty            = qty
        self.qty_remaining  = qty
        self.fib_levels     = fib_levels
        self.direction      = direction
        self.eod_close_time = self._parse_time(eod_close_time)
        self.profile        = profile

        self.v2_sink      = v2_sink

        self.entry_time   = self._now()

        self.hard_stop, self.tp1, self.tp2 = compute_exit_levels(entry_premium, profile)

        self.runner_trail = entry_premium

        self.tp1_hit        = False
        self.tp2_hit        = False
        self.be_stop_active = False

        # Disable TP2 when the profile explicitly opts out OR when starting with
        # ≤ 2 contracts (TP1 closes one, the other becomes a runner — no TP2 needed).
        # A 1-contract entry is a hard override, not just a default: TP1 hitting
        # always closes the entire position (see qty_tp1's max(1, ...) floor
        # below — floor(1 * any_pct) rounds to 0, then max(1, 0) closes the
        # sole contract), so there is never a runner left for TP2 or cascade to
        # apply to, regardless of what the profile says (SL_5/SL_10/OTM_RUNNER/
        # OTM_CONVICTION all explicitly set use_tp2=True, which would otherwise
        # win over the qty-based default below). 2026-07-29: manage your own
        # runner, or let the stop handle it, for a single-contract trade.
        self._use_tp2 = self._compute_use_tp2(qty)

        self.orh = fib_levels["orh"]
        self.orl = fib_levels["orl"]

        self._runner_mode  = profile.get("runner_mode", "trail")

        # Runner hold-to-EOD (0.8.17, Kareem Dec 15 2026): explicit
        # per-position user override — "hold the runner regardless of
        # price... ride out until the EOD." When ON and TP1 has hit
        # (runner phase), the trail stop, cascade, runner invalidation,
        # and the post-TP1 breakeven stop do not sell the runner. Still
        # live: EOD close, the -50% outer floor if enabled (separate
        # sl_floor_enabled toggle owns that), a user stock stop, TP2 /
        # user rungs, manual sell. Pre-TP1 the hard stop still protects
        # — this is a runner feature, not a no-stop entry. Persisted in
        # exit_overrides so a restart can't silently re-arm the trail
        # (the 2026-08-04 class of bug).
        self._runner_hold_eod = bool(profile.get("runner_hold_eod", False))

        # Runner structure-hold (0.8.18): automatic, decided once at the
        # TP2 fill by decide_structure_hold() with inputs the engine
        # gathers (VWAP, composite re-score, EMA stack). Enabled per
        # profile (TREND_RIDER only); _active/_floor/_decision may be
        # restored from the exit_overrides snapshot after a restart, in
        # which case the hold resumes without re-deciding. While active:
        # trail/cascade/BE stop don't sell, runner technical invalidation
        # STAYS LIVE (unlike manual hold-to-EOD), and the runner floor is
        # the TP1 price instead of breakeven / the -50% outer floor. EOD
        # close and a user stock stop still apply.
        self._structure_hold_enabled = bool(profile.get("runner_structure_hold", False))
        # Manual hold-to-EOD supersedes the automatic hold, including on
        # restore: a snapshot saved before the override persisted (or by
        # an older build) must not resurrect a TP1 floor under a manual
        # hold (PR #141 review).
        self._structure_hold_active = bool(
            profile.get("runner_structure_hold_active", False)
            and self._structure_hold_enabled
            and not self._runner_hold_eod)
        _sh_floor = profile.get("runner_structure_hold_floor")
        self._structure_hold_floor = (
            float(_sh_floor) if _sh_floor else (self.tp1 if self._structure_hold_active else None))
        self._structure_hold_decision = profile.get("runner_structure_hold_decision")
        # 0.8.21: the TP1 price is no longer a sell floor — a legacy
        # snapshot's runner_structure_hold_floor must not resurrect the
        # instant floor. _structure_hold_floor is now only the reference
        # level for the TP1 clock below.
        self._structure_floor_ticks = 0          # clock-fire confirm ticks
        self._tp1_clock_start = _parse_iso_et(profile.get("runner_tp1_clock_start"))
        # Current consecutive wrong-side-of-VWAP 5m closes (last 5 kept),
        # [{"close":..,"vwap":..,"ts":..}]; restored across restarts.
        _wc = profile.get("runner_vwap_wrong_closes")
        self._vwap_wrong_closes: list = (
            [dict(c) for c in _wc if isinstance(c, dict)][-RUNNER_VWAP_CLOSES_NEEDED:]
            if isinstance(_wc, list) else [])
        self._clock_minutes = float(profile.get("runner_clock_minutes") or RUNNER_CLOCK_MINUTES)
        # Original pre-TP1 stop, persisted at entry (runner_orig_stop) so
        # the post-TP1 breakeven move can never overwrite it.
        _os = profile.get("runner_orig_stop")
        self._orig_stop = (float(_os) if _os
                           else (self.hard_stop if self.hard_stop and self.hard_stop < entry_premium
                                 else None))
        self._runner_sl_grace_seconds = int(profile.get("runner_sl_grace_seconds")
                                            or RUNNER_SL_GRACE_SECONDS)
        self._runner_sl_grace_start = _parse_iso_et(profile.get("runner_sl_grace_start"))
        self._runner_sl_expiry_logged = False
        self._runner_sl_recovery_start = None
        self._runner_sl_ticks = 0

        # Consolidation-exit was removed entirely (2026-07-29 — closed winning
        # positions too early on a normal post-TP1 pause; SL/TP1/TP2/cascade
        # now govern exits exclusively). volume_buffer remains for the
        # separate (also currently disabled) low-volume exit.
        self.volume_buffer = deque(maxlen=6)

        # TP1 confirmation: require N consecutive ticks at/above TP1 before firing.
        # Prevents a single ask-side spike from triggering a premature partial close.
        self._tp1_ticks        = 0
        self._tp1_ticks_needed = profile.get("tp1_confirm_ticks", 2)

        # Cascade v2 (see CASCADE_CONFIRM_BARS): _cascade_peak is the highest
        # premium since TP1 (None until TP1 arms it). A candidate opens when
        # premium falls to the 50% retrace trigger; its 1m confirmation bars
        # are judged by each bar's own open vs. close (red for a CALL, green
        # for a PUT — 2026-07-29 candle-colour fix, unchanged). Profile
        # `cascade_ticks` is no longer read. Trim size (cascade_close_pct of
        # non-runner contracts) and the preserve-1-runner floor are unchanged.
        # retrace_pct is the share of the peak gain given back before the
        # trigger; clamped inside (0, 1) so the trigger always sits above
        # entry (a cascade trim must bank profit by construction).
        self._cascade_retrace_pct  = min(0.95, max(0.05, float(
            profile.get("cascade_retrace_pct", CASCADE_RETRACE_PCT_DEFAULT))))
        self._cascade_close_pct    = profile.get("cascade_close_pct", 0.50)
        self._cascade_peak         = None
        self._cascade_candidate    = None   # see _cascade_open_candidate
        self._cascade_fire_pending = False
        self._last_option_price    = None
        # Mid-trade on/off switch for cascade (see apply_overrides) — separate
        # from the qty_remaining > 1 exemption in evaluate(), which is always
        # in force regardless of this flag. Defaults on for any profile that
        # actually configures cascade.
        self._cascade_enabled      = True

        # SL confirmation: require N consecutive ticks at/below hard_stop before
        # firing — same idea as TP1's confirm-ticks, applied symmetrically so a
        # single noisy quote (wide bid/ask on a cheap OTM contract) can't force
        # an exit on its own. Applies to both the pre-TP1 hard stop and the
        # post-TP1 breakeven stop (same check, same variable — see evaluate()).
        self._sl_ticks        = 0
        self._sl_ticks_needed = profile.get("sl_confirm_ticks", 1)

        # Runner trail confirmation (2026-08-07, revised same day): the trail
        # stop originally had NO confirmation at all — one quote touching the
        # ratcheted floor closed the whole runner instantly. A first pass
        # used a raw tick counter (mirroring sl_confirm_ticks), but "ticks"
        # here means option bid/ask updates — those can arrive several times
        # a SECOND on a liquid 0DTE contract, so a small tick count gives
        # almost no real confirmation window, not meaningfully different from
        # the original bug. Bar-based (mirroring cascade's on_underlying_bar,
        # 1-min candles) would be the other conventional option, but that
        # would need new engine wiring to track option-premium OHLC per bar —
        # nothing in this system aggregates option price into bars today,
        # only the underlying. Elapsed-time is the smallest correct fix:
        # reuses the same "give it real wall-clock time, not N quotes"
        # pattern this codebase already trusts for sl_grace_seconds. Price
        # must sit at/below the ratcheted floor for runner_trail_confirm_
        # seconds of continuous wall-clock time before it fires; any tick
        # back above the floor cancels the timer immediately (see evaluate()).
        self._trail_breach_start    = None
        self._trail_confirm_seconds = profile.get("runner_trail_confirm_seconds", 60)

        # Advanced per-trade qty overrides (set via PATCH .../exits — see
        # apply_overrides) — user-chosen contract counts to sell at the
        # PRE-TP1 hard stop / TP1 / TP2, replacing the profile's fixed
        # percentages. None means "use the profile default" for that level.
        # sl_qty is deliberately partial-only: firing it once sells exactly
        # that many contracts and then _sl_override_consumed permanently
        # disables the pre-TP1 hard stop for whatever's left — the user chose
        # to let the remainder run unprotected (manage it manually, or via
        # TP1/TP2) rather than get a stop that silently keeps re-firing on
        # the same breach every subsequent tick. Never applies to the
        # post-TP1 breakeven stop, which always protects the full remaining
        # runner — see evaluate().
        self._sl_qty_override    = None
        self._tp1_qty_override   = None
        self._tp2_qty_override   = None
        self._sl_override_consumed = False

        # User TP rungs (chart long-press / Edit card — spec 2026-11-10 §4.5).
        # ONE ordered ladder: engine TP1 + TP2 stay the initial rungs and user
        # lines join them; no line ever owns contracts another level owns.
        #   • The FIRST user line takes its qty out of TP1's allocation
        #     (engine TP1 then sells only what's left — nothing if the line
        #     took it all, in which case that line IS TP1: it arms BE/cascade
        #     when it fires).
        #   • Further lines reserve qty from the unreserved pool; engine TP2,
        #     cascade and trail only ever sell unreserved contracts, and the
        #     last contract always stays the runner.
        # Empty for every trade nobody edits from the chart → evaluate() takes
        # exactly today's path (no rung branch runs).
        self._rungs: list[dict] = []
        self._tp1_replaced = False          # first line took ALL of TP1's qty
        self._tp1_base_qty = None           # TP1's qty when the first line carved from it
        self._tp1_override_before = _UNSET  # tp1_qty override to restore if the lines go
        # Stop set by STOCK price from the chart (spec 2026-11-10 inline exit
        # lines §4): confirmed on 1m underlying closes beyond the line, then
        # the normal SL grace flow. While set it replaces the premium stop
        # (one stop per trade) until breakeven arms; the floor still
        # backstops on the premium. None for every untouched trade.
        self._sl_stock: float | None = None
        self._sl_stock_bars = 0
        # Fill premiums of the engine TP1/TP2 — display only (realized %).
        self.tp1_hit_premium: float | None = None
        self.tp2_hit_premium: float | None = None
        # Engine levels the premium had already passed when a TP line turned
        # TP back on (redesign spec §4.3): skipped for this trade WITHOUT the
        # post-TP1 side effects (no BE move, no TP1 exit, no cascade arm).
        self._tp1_skipped = False
        self._tp2_skipped = False

        # Pre-TP1 SL grace window (REVERSAL only, via profile flags — see
        # profiles.py for the full rationale). Once SL is confirmed hit and
        # grace is enabled, the exit doesn't fire immediately: it waits for
        # either sl_grace_bars consecutive adverse 1-min bars (real move) or
        # sl_grace_seconds of no recovery (stuck at the stop), whichever comes
        # first. sl_outer_floor_pct is an absolute worst-case stop that bypasses
        # grace (and confirm-ticks) entirely, so this can never turn into an
        # unbounded hold. Never applies once be_stop_active — that's protecting
        # already-banked TP1 profit, not giving a fresh entry room to develop.
        self._sl_grace_enabled     = profile.get("sl_grace_enabled", False)
        self._sl_grace_bars_needed = profile.get("sl_grace_bars", 0)
        self._sl_grace_seconds     = profile.get("sl_grace_seconds", 0)
        self._sl_grace_active      = False
        self._sl_grace_start       = None
        self._sl_grace_down_bars   = 0
        self._sl_grace_last_price  = None

        # Recovery-confirmation window (SL_5/SL_10 — see profiles.py): once
        # price ticks back above the hard stop mid-grace, the grace clock
        # does NOT cancel immediately — it only cancels once price has held
        # continuously above the stop for sl_grace_recovery_seconds. A single
        # tick back above the line no longer resets a 5/10-minute wait; the
        # overall grace deadline (_sl_grace_start-based) keeps counting the
        # whole time this recovery is "pending", so a bounce that never holds
        # still gets force-closed on schedule. Defaults to 0 (instant cancel
        # on any recovery tick) so REVERSAL's existing behavior is unchanged.
        self._sl_grace_recovery_seconds = profile.get("sl_grace_recovery_seconds", 0)
        self._sl_recovery_start          = None
        outer_floor_pct = profile.get("sl_outer_floor_pct")
        self._sl_outer_floor = (
            entry_premium * (1 - outer_floor_pct) if outer_floor_pct is not None else None
        )
        # Per-trade on/off for the floor above — defaults on whenever the
        # profile defines one, but a trader can turn it off mid-trade (e.g. a
        # swing they want held through a drop this deep no matter what) via
        # PATCH /configs/<id>/exits' sl_floor_enabled. Persisted into this
        # trade's exit_overrides row on change (see apply_overrides) so a
        # restart can't silently re-arm a floor the trader deliberately
        # disabled.
        self._sl_floor_enabled = profile.get("sl_floor_enabled", True)
        # True once the floor PRICE was set explicitly (at entry or via
        # sl_outer_floor) rather than derived from the stop type — a later
        # stop-type switch keeps an explicit floor instead of recomputing it.
        self._sl_floor_custom = bool(profile.get("sl_floor_custom", False))

        # Post-TP1 breakeven grace — see BE_GRACE_DEFAULT_SECONDS.
        self._be_grace_seconds = int(profile.get("be_grace_seconds", BE_GRACE_DEFAULT_SECONDS))
        self._be_grace_start   = None
        self._be_guard         = None   # pre-TP1 stop price, set by mark_breakeven()

        # Context for structured [EXIT_DECISION] log lines (ticker, contract,
        # strategy id) — set by the owning ORBEngine.
        self.log_context: dict = {}

        # NO_STOP_LOSS: fully manual, hold until sold — even past EOD. The
        # separate scheduler._eod_reset() cron backstop also checks this flag
        # (see scheduler.py); both must agree or "hold until I sell" would
        # still get silently force-closed at 15:58 ET.
        self._disable_eod_close = profile.get("disable_eod_close", False)

        # NO_STOP_LOSS: skip the TP1 auto-close branch entirely (see evaluate()),
        # rather than relying on tp1 being numerically unreachable. Decouples
        # "this profile has zero automatic exits" from "the TP1 number happens
        # to be huge" — tp1/tp2 can now be a normal, sane-looking display value
        # without ever risking an unwanted auto-sell.
        self._disable_tp1_exit = profile.get("disable_tp1_exit", False)

        # Time stop (TODO bfdeabc2): a pre-TP1 trade whose PEAK premium never
        # came time_stop_progress of the way from entry to TP1 within
        # time_stop_minutes is closed — 0DTE theta bleed on a dead trade
        # (2026-10-26 paper review: stops fire on ~0.05% adverse moves, the
        # losses are decay, not direction). Peak, not current: a trade that
        # made the progress and pulled back isn't cut. Off when 0/None.
        # time_stop_progress_met is persisted by the engine (exit_overrides)
        # so a restart can't re-arm the stop for a trade that already earned
        # its keep.
        # Runner profit floor (runner_floor_pct, spec 2026-10-27): when set,
        # TP1 moves the stop to entry × (1 + pct) instead of entry — same
        # grace, BE guard and CLOSE_ALL as breakeven (see mark_breakeven).
        floor_pct = profile.get("runner_floor_pct")
        self._runner_floor_pct = float(floor_pct) if floor_pct else None

        # Runner technical invalidation exit (runner_exit_enabled): post-TP1,
        # sells ALL remaining contracts — including the last one trail and
        # cascade preserve — once structure + a second signal break, or the
        # breakout fails back into the range. See runner_exit.py.
        self._runner_exit = None
        self._runner_exit_enabled = bool(profile.get("runner_exit_enabled"))
        # Structure-hold (0.8.18) needs the invalidation tracker even
        # though TREND_RIDER normally runs with it off — create it when a
        # restored hold is already active; decide_structure_hold creates
        # it on activation otherwise. Creating it does not arm it: arming
        # still happens on the first post-TP1 bar (on_runner_bar), and
        # _runner_exit_fired only sells while tp1_hit — but note a
        # structure-hold-enabled trade whose TP2 decision FAILS now has a
        # live invalidation exit it didn't have before. That is deliberate
        # only while the hold is active, so _runner_exit_fired gates on
        # runner_exit_enabled OR structure-hold-active (see there).
        if profile.get("runner_exit_enabled") or self._structure_hold_active:
            self._runner_exit = RunnerInvalidation(
                direction, fib_levels.get("orh"), fib_levels.get("orl"),
                buffer_pct=profile.get("runner_exit_buffer_pct", 0.05),
                bar=profile.get("runner_exit_bar", "1m"),
            )   # orb_override is cleared by the engine for REVERSAL trades

        self._time_stop_minutes  = int(profile.get("time_stop_minutes") or 0)
        self._time_stop_progress = float(profile.get("time_stop_progress") or 0.5)
        self._peak_premium       = entry_premium
        self.time_stop_progress_met = False

        # EOD_CLOSE below only makes sense for a 0DTE contract — flattening a
        # swing/LEAPS hold every single day at eod_close_time just because the
        # clock crossed that time-of-day would silently sell a multi-week
        # position out from under the user (2026-07-17 incident: an IBM Aug 21
        # and NFLX Sep 18 swing position both force-closed same-day). Defaults
        # True so any caller that doesn't pass this explicitly keeps the
        # original, safer 0DTE behavior. scheduler._eod_reset() has the same
        # gate for its own daily-cron backstop — both must agree.
        self._is_zero_dte = is_zero_dte

        # User-defined "notify me when THIS CONTRACT's price hits $X" alerts
        # (contract_price_alerts table — see contract_alert_routes.py). Keyed
        # by alert id so add/remove are idempotent. Deliberately separate from
        # watched_price_levels/KeyLevelWatcher, which watches the UNDERLYING
        # ticker's bars, not the option's own price — checked against the
        # same live current_option_price this class already evaluates exits
        # against every tick, so it's no less fresh than the SL/TP checks.
        self._price_alerts: dict[str, dict] = {}

    def add_price_alert(self, alert: dict) -> None:
        """Register a contract-price alert row (from contract_alert_routes.py)
        for live checking on every tick. Idempotent — keyed by alert['id']."""
        self._price_alerts[alert["id"]] = alert

    def remove_price_alert(self, alert_id: str) -> None:
        """Stop watching an alert (user deleted it, or it already fired)."""
        self._price_alerts.pop(alert_id, None)

    def check_price_alerts(self, current_option_price: float) -> list[dict]:
        """
        Returns the alerts that just crossed their target price this tick,
        removing them from the watch set (one-shot, same as KeyLevelWatcher's
        "pop before doing anything slow" pattern — so a rapid run of ticks
        can't fire the same alert twice while the caller is still off
        notifying/writing to Supabase). Pure/no I/O — the caller (ORBEngine)
        owns notifying and persisting the trigger, same division of
        responsibility as evaluate()'s return action vs ORBEngine actually
        executing it.
        """
        triggered = []
        for alert_id, alert in list(self._price_alerts.items()):
            target = float(alert["target_price"])
            hit = (current_option_price >= target if alert["direction"] == "above"
                   else current_option_price <= target)
            if hit:
                del self._price_alerts[alert_id]
                triggered.append(alert)
        return triggered

    def breakeven_level(self, cap: float | None = None) -> float:
        """Where the post-TP1 stop sits: entry, or entry × (1 + runner_floor_pct).
        `cap` is the premium that armed it (the TP1 / partial-sell price): a
        floor above it would sit over the current price and sell the runner
        on the next tick, so it's held at the cap — never below entry."""
        if not self._runner_floor_pct:
            return self.entry_premium
        level = self.entry_premium * (1 + self._runner_floor_pct)
        if cap is not None:
            level = min(level, cap)
        return round(max(self.entry_premium, level), 4)

    def mark_breakeven(self, level: float | None = None) -> None:
        """
        Move the stop to breakeven (entry premium — or `level`, default
        breakeven_level(), which honors runner_floor_pct) and force hard-stop-only
        treatment for whatever's left of this position — same event whether
        it's triggered by TP1 auto-firing (see the TP1 branch in evaluate())
        or a manual partial sell (see ORBEngine.submit_manual_exit()): once
        some of the position has been banked, the remainder is protected at
        breakeven — a dip below it starts the be_grace_seconds countdown
        (BE_GRACE) instead of selling on first touch, while the pre-TP1 stop
        price is kept as the BE guard that still sells immediately.
        Clears any grace window already in progress rather than letting it
        run out against a stop that no longer applies — evaluate()'s grace
        branch is gated on `not self.be_stop_active` regardless, but this
        also stops SlGraceBadge-style stale countdowns from lingering.
        """
        # The stop being replaced becomes the BE guard (see
        # BE_GRACE_DEFAULT_SECONDS) — unless SL was disabled (hard_stop 0).
        self._be_guard = self.hard_stop if self.hard_stop and self.hard_stop < self.entry_premium else None
        self._be_grace_start = None
        self.be_stop_active = True
        self.hard_stop      = level if level is not None else self.breakeven_level()
        self._log_decision("BREAKEVEN_ARMED", stop=self.hard_stop, be_guard=self._be_guard,
                           be_grace_seconds=self._be_grace_seconds)
        self._sl_grace_active    = False
        self._sl_grace_start     = None
        self._sl_grace_down_bars = 0
        self._sl_recovery_start  = None

    def decide_structure_hold(self, *, now_et: datetime,
                              underlying: float | None,
                              vwap: float | None,
                              composite_total: int | None,
                              composite_tier: str | None,
                              ema9: float | None,
                              ema21: float | None,
                              activate: bool = True) -> dict:
        """Judge the automatic runner structure-hold at the TP2 fill
        (0.8.18). Called once per trade by the engine, which gathers the
        inputs it genuinely has at that moment; anything unavailable is
        passed as None and judged honestly — missing VWAP/composite FAILS
        (cannot verify confluence), missing EMA stack is skipped (logged
        as null) since the engine may not have 21 session bars yet.

        ALL of: TP2 fill <= 11:30 ET; underlying on the trade's side of
        VWAP; |distance from VWAP| <= 0.35% (not extended); composite
        re-scored at TP2 >= +6 (STRONG); 9/21 EMA stack aligned when
        available. Pass + activate -> structure-hold: trail/cascade/BE
        off, invalidation live, floor at TP1. Fail -> nothing changes.

        Every decision is logged with all inputs and per-condition
        results ([EXIT_DECISION] RUNNER_STRUCTURE_HOLD_DECISION) so the
        rule can be judged after ~20 TP2 hits. Returns the decision dict
        (also stored for to_dict / exit_overrides persistence)."""
        call = self.direction == "CALL"
        fill_time = now_et.time()
        time_ok = fill_time <= STRUCTURE_HOLD_CUTOFF
        if underlying is not None and vwap:
            vwap_side_ok = underlying > vwap if call else underlying < vwap
            vwap_dist_pct = abs(underlying - vwap) / vwap * 100
            vwap_dist_ok = vwap_dist_pct <= STRUCTURE_HOLD_VWAP_MAX_DIST_PCT
        else:
            vwap_side_ok, vwap_dist_pct, vwap_dist_ok = False, None, False
        composite_ok = (composite_total is not None
                        and composite_total >= STRUCTURE_HOLD_COMPOSITE_MIN)
        if ema9 is not None and ema21 is not None:
            ema_ok = ema9 > ema21 if call else ema9 < ema21
        else:
            ema_ok = None  # unavailable — skipped, not faked
        conditions = {
            "time_le_1130": time_ok,
            "vwap_side": vwap_side_ok,
            "vwap_distance_le_035pct": vwap_dist_ok,
            "composite_strong": composite_ok,
            "ema_stack": ema_ok,
        }
        passed = bool(self._structure_hold_enabled and self.qty_remaining >= 1
                      and time_ok and vwap_side_ok and vwap_dist_ok
                      and composite_ok and ema_ok is not False)
        decision = {
            "decided_at": now_et.isoformat(timespec="seconds"),
            "direction": self.direction,
            "enabled": self._structure_hold_enabled,
            "qty_remaining": self.qty_remaining,
            "underlying": round(underlying, 4) if underlying is not None else None,
            "vwap": round(vwap, 4) if vwap else None,
            "vwap_distance_pct": (round(vwap_dist_pct, 4)
                                  if vwap_dist_pct is not None else None),
            "composite_total": composite_total,
            "composite_tier": composite_tier,
            "ema9": round(ema9, 4) if ema9 is not None else None,
            "ema21": round(ema21, 4) if ema21 is not None else None,
            "conditions": conditions,
            "passed": passed,
            "activated": bool(passed and activate),
            "floor": round(self.tp1, 4) if passed else None,
            "tp1": round(self.tp1, 4),
            "tp2": round(self.tp2, 4),
            "entry_premium": round(self.entry_premium, 4),
        }
        self._structure_hold_decision = decision
        self._log_decision("RUNNER_STRUCTURE_HOLD_DECISION", **decision)
        if decision["activated"]:
            self._activate_structure_hold()
        return decision

    def _activate_structure_hold(self) -> None:
        """Enter structure-hold: floor at TP1, invalidation armed, and any
        in-flight trail/BE/cascade countdown cancelled so a pending timer
        can't sell into the hold."""
        self._structure_hold_active = True
        self._structure_hold_floor = self.tp1     # TP1-clock reference level
        self._structure_floor_ticks = 0
        self._tp1_clock_start = None
        self._vwap_wrong_closes = []
        self._trail_breach_start = None
        self._be_grace_start = None
        self._cascade_candidate = None
        self._cascade_fire_pending = False
        if self._runner_exit is None:
            self._runner_exit = RunnerInvalidation(
                self.direction, self.orh, self.orl,
                buffer_pct=self.profile.get("runner_exit_buffer_pct", 0.05),
                bar=self.profile.get("runner_exit_bar", "1m"),
            )
        # Arm now (TP1 already hit); the engine seeds swing/RSI history
        # from hub bars on the next bar feed (runner_exit_needs_seed).
        self._runner_exit.arm()
        self._log_decision("RUNNER_STRUCTURE_HOLD_ACTIVE",
                           floor=self._structure_hold_floor,
                           qty_remaining=self.qty_remaining)

    def evaluate(self, current_option_price: float,
                 current_underlying_price: float = None,
                 current_volume: float = None) -> dict:
        now_et = self._now().time()

        if current_option_price is not None and current_option_price > self._peak_premium:
            self._peak_premium = current_option_price
        if current_option_price is not None:
            self._last_option_price = current_option_price
            self._cascade_on_tick(current_option_price)

        if self._is_zero_dte and not self._disable_eod_close and now_et >= self.eod_close_time:
            return self._action("CLOSE_ALL", self.qty_remaining, "EOD_CLOSE")

        # Absolute worst-case floor — bypasses SL confirm-ticks and the grace
        # window entirely. A breach this deep is a real breakdown, not noise;
        # this exists so the grace window below can never turn into an
        # unbounded hold while "waiting for the move."
        if (self._sl_floor_enabled and self._sl_outer_floor is not None
                and current_option_price <= self._sl_outer_floor):
            return self._action("CLOSE_ALL", self.qty_remaining, "HARD_STOP_FLOOR",
                                current_option_price)

        # Structure-hold exits (0.8.21). The 0.8.18 instant TP1 floor is
        # gone: the runner no longer sells on first touch of the TP1
        # price. Instead (1) the TP1 clock — premium back at TP1 starts
        # a 25-min clock that closes only with 5 consecutive 5m closes
        # on the wrong side of VWAP — and (2) the ORIGINAL pre-TP1 stop
        # as a 15-min-grace backstop. The -50% outer floor and EOD above
        # still bypass both.
        if self._structure_hold_active:
            _hold_action = (self._runner_clock_step(current_option_price)
                            or self._runner_original_sl_step(current_option_price))
            # A pending grace HOLD must not mask an actionable invalidation
            # (orb_failed is a clear reversal; confluence still sells the
            # managed contracts). The grace itself stays pending.
            if _hold_action is not None and not (
                    _hold_action["type"] == "HOLD" and self.runner_exit_sell_qty() > 0):
                return _hold_action

        # Premium-based stop. Before TP1: hard stop at entry × (1 - max_loss_pct).
        # After TP1: hard_stop is moved to entry_premium (breakeven), so the same
        # check doubles as the BE stop — labeled correctly for analytics.
        #
        # `and not (self._sl_override_consumed and not self.be_stop_active)`:
        # once a partial sl_qty override has fired pre-TP1, this whole branch
        # goes inert for whatever's left of the ORIGINAL stop — the trader
        # explicitly chose to let that remainder run unprotected (manage it
        # manually, or via TP1/TP2) rather than get stopped out again on the
        # very next tick at the same breach. Falls through to the `else`
        # below exactly as if price were back above the stop. This never
        # applies to the post-TP1 breakeven stop, which always protects the
        # full remaining runner regardless of any earlier SL-override history.
        # Stop precedence (redesign spec §3.2): floor (above), then the stock
        # stop if one is set — confirmed by 1m closes in on_underlying_bar —
        # then the premium stop ONLY if no stock stop is set. The BE-after-TP1
        # move updates hard_stop but never makes it live over a user's stock
        # stop. With no stock stop this is exactly the old test.
        stock_breach = self._sl_stock is not None and self._sl_stock_bars >= max(1, self._sl_ticks_needed)
        # Runner hold-to-EOD / structure-hold: the post-TP1 breakeven stop
        # does not sell the runner while either hold is on (pre-TP1 hard
        # stop unaffected — be_stop_active is False then; structure-hold
        # has its own TP1 floor above). A user stock stop stays live: it
        # is an explicit level the user set, separate from runner mgmt.
        premium_breach = (self._sl_stock is None
                          and current_option_price <= self.hard_stop
                          and not ((self._runner_hold_eod
                                    or self._structure_hold_active)
                                   and self.be_stop_active))
        if (stock_breach or premium_breach) and not (self._sl_override_consumed and not self.be_stop_active):
            if not stock_breach:
                self._sl_ticks += 1
                if self._sl_ticks < self._sl_ticks_needed:
                    return self._action("HOLD", 0, "SL_CONFIRMING")

            reason = ("HARD_STOP_STOCK" if stock_breach
                      else "HARD_STOP" if not self.be_stop_active
                      else "RUNNER_FLOOR_STOP" if self.hard_stop > self.entry_premium + 1e-9
                      else "BREAKEVEN_STOP")

            # Post-TP1 breakeven grace — a fixed window from the first breach;
            # at its end, still at/below breakeven → sell. The BE guard (old
            # stop) and the worst-case floor (checked above) bypass it.
            if not stock_breach and self.be_stop_active and self._be_grace_seconds > 0:
                if self._be_guard is not None and current_option_price <= self._be_guard:
                    self._log_decision("BE_GRACE_BYPASSED", price=current_option_price, be_guard=self._be_guard)
                    self._be_grace_start = None
                    return self._action("CLOSE_ALL", self.qty_remaining, reason, current_option_price)
                if self._be_grace_start is None:
                    self._be_grace_start = self._now()
                    self._log_decision("BE_GRACE_STARTED", price=current_option_price,
                                       stop=self.hard_stop, seconds=self._be_grace_seconds)
                if (self._now() - self._be_grace_start).total_seconds() >= self._be_grace_seconds:
                    self._be_grace_start = None
                    return self._action("CLOSE_ALL", self.qty_remaining, reason, current_option_price)
                return self._action("HOLD", 0, "BE_GRACE")

            # Grace window only applies to the pre-TP1 hard stop — post-TP1 this
            # is protecting already-banked TP1 profit (breakeven), not giving a
            # fresh entry room to develop, so it exits on confirmation like normal.
            if self._sl_grace_enabled and (stock_breach or not self.be_stop_active):
                if not self._sl_grace_active:
                    self._sl_grace_active    = True
                    self._sl_grace_start     = self._now()
                    self._sl_grace_down_bars = 0
                    self._log_decision("SL_GRACE_STARTED", price=current_option_price, stop=self.hard_stop,
                                       seconds=self._sl_grace_seconds, floor=self._sl_outer_floor)
                # Back below the stop — any pending recovery confirmation is
                # moot, since the price didn't actually hold above the line.
                self._sl_recovery_start = None
                elapsed = (self._now() - self._sl_grace_start).total_seconds()
                if (self._sl_grace_bars_needed > 0
                        and self._sl_grace_down_bars >= self._sl_grace_bars_needed):
                    action_type, qty = self._resolve_sl_close(reason)
                    return self._action(action_type, qty, reason, current_option_price)
                if self._sl_grace_seconds > 0 and elapsed >= self._sl_grace_seconds:
                    action_type, qty = self._resolve_sl_close(reason)
                    return self._action(action_type, qty, reason, current_option_price)
                return self._action("HOLD", 0, "SL_GRACE")

            action_type, qty = self._resolve_sl_close(reason)
            return self._action(action_type, qty, reason, current_option_price)
        else:
            self._sl_ticks = 0
            # Breakeven grace keeps running through a bounce (no early
            # cancel); when the window ends with price back above the stop,
            # the breach is over — hold and clear the timer.
            if (self._be_grace_start is not None
                    and (self._now() - self._be_grace_start).total_seconds() >= self._be_grace_seconds):
                self._log_decision("BE_GRACE_HELD", price=current_option_price, stop=self.hard_stop)
                self._be_grace_start = None
            if self._sl_grace_active:
                if self._sl_grace_recovery_seconds <= 0:
                    # No recovery-confirmation window configured (e.g.
                    # REVERSAL) — a single recovery tick cancels immediately,
                    # same as always.
                    self._sl_grace_active    = False
                    self._sl_grace_down_bars = 0
                    self._sl_recovery_start  = None
                    self._log_decision("SL_GRACE_CANCELLED", price=current_option_price, stop=self.hard_stop)
                else:
                    if self._sl_recovery_start is None:
                        self._sl_recovery_start = self._now()
                    recovery_elapsed = (self._now() - self._sl_recovery_start).total_seconds()
                    if recovery_elapsed >= self._sl_grace_recovery_seconds:
                        # Held above the stop continuously for the full
                        # recovery window — the bounce is real, cancel the
                        # pending stop-out and resume holding normally.
                        self._sl_grace_active    = False
                        self._sl_grace_down_bars = 0
                        self._sl_recovery_start  = None
                        self._log_decision("SL_GRACE_RECOVERED", price=current_option_price, stop=self.hard_stop)
                    # else: recovery still pending — grace stays active and
                    # its own deadline (checked above, on the next tick that's
                    # back at/below the stop) keeps counting uninterrupted.

        if current_volume is not None:
            self.volume_buffer.append(current_volume)

        secs_held = (self._now() - self.entry_time).total_seconds()

        if self._time_stop_armed():
            # Deadline FIRST: progress that first arrives at/after the deadline
            # is late, not earned — it must stop, not disarm. (Progress made
            # in time would already have set time_stop_progress_met on an
            # earlier tick and disarmed, so reaching here means it never did.)
            if secs_held >= self._time_stop_minutes * 60:
                self._log_decision("TIME_STOP", peak=self._peak_premium,
                                   target=self._time_stop_target(), secs_held=int(secs_held))
                return self._action("CLOSE_ALL", self.qty_remaining, "TIME_STOP", current_option_price)
            if self._peak_premium >= self._time_stop_target():
                self.time_stop_progress_met = True
                self._log_decision("TIME_STOP_DISARMED", peak=self._peak_premium,
                                   target=self._time_stop_target(), secs_held=int(secs_held))

        # Minimum 3-minute hold before volume exit
        if secs_held >= 180 and self.profile.get("volume_exit", False) and self._is_low_volume() and not self.tp1_hit:
            qty_lv = max(1, self.qty_remaining // 2)
            return self._action("CLOSE_PARTIAL", qty_lv, "LOW_VOLUME_EXIT",
                                current_option_price)

        # User TP rungs — only when the trade has any (never for an untouched
        # trade). Fires the lowest reached rung first; an engine level below
        # it that's also reached goes first via its own branch below.
        if self._rungs and not self._disable_tp1_exit:
            rung_action = self._evaluate_rungs(current_option_price, current_underlying_price)
            if rung_action is not None:
                return rung_action

        # TP1 — requires tp1_confirm_ticks consecutive ticks at/above the level.
        # Price falling back below TP1 mid-count resets the counter.
        # disable_tp1_exit (NO_STOP_LOSS) skips this branch entirely — tp1 is
        # a display-only relative number for that profile, not a real target.
        # A TP1 whose whole qty went to the first user line is skipped too:
        # that line fires as TP1 (see _evaluate_rungs).
        if not self._disable_tp1_exit and not self.tp1_hit and not self._tp1_replaced and not self._tp1_skipped:
            if current_option_price >= self.tp1:
                self._tp1_ticks += 1
                if self._tp1_ticks < self._tp1_ticks_needed:
                    return self._action("HOLD", 0, "TP1_CONFIRMING")
                self.tp1_hit        = True
                self.tp1_hit_premium = round(current_option_price, 4)
                self._cascade_peak  = current_option_price   # arms cascade v2
                # "none" leaves the runner on its original pre-TP1 hard stop —
                # no BE floor, no trail. It only exits via TP2/cascade/EOD/manual.
                if self._runner_mode != "none":
                    self.mark_breakeven(self.breakeven_level(cap=current_option_price))
                if self._runner_mode == "trail":
                    self.runner_trail = current_option_price * (1 - self.profile["runner_trail_pct"])
                # tp1_qty override (see apply_overrides) replaces the
                # profile's fixed tp1_close_pct when set — clamped to what's
                # actually remaining as a defensive floor, though TP1 is
                # always the first exit event so qty_remaining is still the
                # full entry qty in practice.
                if self._tp1_qty_override is not None:
                    qty_tp1 = min(self._tp1_qty_override, self.qty_remaining)
                else:
                    qty_tp1 = max(1, math.floor(self.qty_remaining * self.profile["tp1_close_pct"]))
                if self._rungs:
                    # Never sell contracts reserved by a user line, or the runner.
                    qty_tp1 = min(qty_tp1, self._free_qty())
                    if qty_tp1 <= 0:
                        self._log_decision("TP1_NOTHING_FREE", price=current_option_price)
                        return self._action("HOLD", 0, "TP1_RESERVED")
                return self._action("CLOSE_PARTIAL", qty_tp1, "TP1", current_option_price)
            else:
                self._tp1_ticks = 0

        # TP2 — runner bonus target; only fires if the full move materialises.
        if (self._use_tp2 and (self.tp1_hit or self._tp1_skipped) and not self.tp2_hit and not self._tp2_skipped
                and current_option_price >= self.tp2):
            self.tp2_hit = True
            self.tp2_hit_premium = round(current_option_price, 4)
            if self._rungs:
                # Laddered trade: TP2 is one rung among several — it sells only
                # unreserved contracts and always leaves the runner (spec §7:
                # on a laddered trade only the stop sells the last contract).
                free = self._free_qty()
                if self._tp2_qty_override is not None:
                    want = self._tp2_qty_override
                elif self.profile["tp2_close_pct"] >= 1.0:
                    want = free
                else:
                    want = max(1, math.floor(self.qty_remaining * self.profile["tp2_close_pct"]))
                qty_tp2 = min(want, free)
                if qty_tp2 <= 0:
                    self._log_decision("TP2_NOTHING_FREE", price=current_option_price)
                    return self._action("HOLD", 0, "TP2_RESERVED")
                return self._action("CLOSE_PARTIAL", qty_tp2, "TP2", current_option_price)
            # tp2_qty override replaces BOTH the profile's tp2_close_pct AND
            # its tp2_close_pct >= 1.0 full-close behavior when set.
            if self._tp2_qty_override is not None:
                qty_tp2 = min(self._tp2_qty_override, self.qty_remaining)
                if qty_tp2 >= self.qty_remaining:
                    return self._action("CLOSE_ALL", self.qty_remaining, "TP2_FULL_CLOSE",
                                        current_option_price)
                return self._action("CLOSE_PARTIAL", qty_tp2, "TP2", current_option_price)
            if self.profile["tp2_close_pct"] >= 1.0:
                return self._action("CLOSE_ALL", self.qty_remaining, "TP2_FULL_CLOSE",
                                    current_option_price)
            qty_tp2 = max(1, math.floor(self.qty_remaining * self.profile["tp2_close_pct"]))
            return self._action("CLOSE_PARTIAL", qty_tp2, "TP2", current_option_price)

        # Trail stop (trail mode only) — be_hold skips this; BE stop is the floor.
        # Sells exactly ONE contract per confirmed dip, then resets its own
        # confirm timer and keeps trailing whatever's left, same cascade-like
        # shape as the block below — it never dumps the whole runner at once
        # (2026-08-07: the old CLOSE_ALL-on-first-touch behavior cut real
        # continuations short as hard as an unconfirmed single tick did).
        # Last contract (0.8.04): the trail now manages the runner at
        # qty_remaining == 1 too — _free_qty() always reserves the last
        # contract, so it must not gate it, and the ratchet keeps updating
        # from the peak. (The cascade still never sells the last contract.)
        if (not _RUNNER_TRAIL_HARD_DISABLED and self._runner_mode == "trail"
                and not self._runner_hold_eod and not self._structure_hold_active
                and self.tp1_hit and self.qty_remaining >= 1
                and (not self._rungs or self.qty_remaining == 1 or self._free_qty() > 0)):
            new_trail = current_option_price * (1 - self.profile["runner_trail_pct"])
            if new_trail > self.runner_trail:
                self.runner_trail = new_trail

            # TP2 hitting is real conviction the move is working — don't let
            # trail nip at the very next tick down off that high. Stay fully
            # inactive (still ratcheting the floor above, just not acting on
            # it) until price gives back enough to reach the TP1/TP2
            # midpoint — a genuine pullback signal, not the first breath —
            # then resume normal trail behavior against the floor already
            # built up. The gate lifts once the peak exceeds
            # TRAIL_MIDPOINT_GATE_MAX_MULT x TP2: on a big run the ratcheted
            # floor alone arms the trail.
            trail_armed = True
            if self.tp2_hit and self._peak_premium <= self.tp2 * TRAIL_MIDPOINT_GATE_MAX_MULT:
                midpoint = (self.tp1 + self.tp2) / 2
                trail_armed = current_option_price <= midpoint

            # The breakeven stop owns everything at/below entry.
            if (trail_armed and current_option_price <= self.runner_trail
                    and current_option_price > self.breakeven_level()):
                if self._trail_breach_start is None:
                    self._trail_breach_start = self._now()
                elapsed = (self._now() - self._trail_breach_start).total_seconds()
                if elapsed < self._trail_confirm_seconds:
                    # A fired runner exit sells everything now rather than
                    # waiting out a confirm window that would sell only 1.
                    if self.runner_exit_sell_qty() <= 0:
                        return self._action("HOLD", 0, "RUNNER_TRAIL_CONFIRMING")
                else:
                    self._trail_breach_start = None
                    self._log_decision("RUNNER_TRAIL_FIRE", peak=self._peak_premium,
                                       floor=self.runner_trail, price=current_option_price,
                                       qty_remaining=self.qty_remaining)
                    self._emit_v2({"code": "RUNNER_TRAIL_FIRE", "price": current_option_price,
                                   "qty_before": self.qty_remaining, "qty_closed": 0,
                                   "evidence": {"peak": self._peak_premium,
                                                "trigger": self.runner_trail}})
                    return self._action("CLOSE_PARTIAL", 1, "RUNNER_TRAIL_STOP",
                                        current_option_price)
            else:
                self._trail_breach_start = None

        # Cascade exit (v2) — fires once on_underlying_bar() has confirmed an
        # open candidate (trigger + 2×1m against, inside the 5m window). Sells
        # at the first tick after the second bar closes, never at/below
        # breakeven (_cascade_on_tick already blocked that case above).
        # Always preserves 1 runner contract; that runner exits only via TP2/BE/EOD/manual —
        # never cascade. This qty_remaining > 1 gate is also what makes a
        # 1-contract entry cascade-exempt entirely: it never has more than 1 to
        # begin with (in practice it never even reaches here, since TP1 already
        # closes it in full — see _use_tp2 above), so "manage your own runner,
        # or let the stop handle it" already holds for both the single-contract
        # case and the runner of any multi-contract trade.
        # A hold blocks the trim — and must also discard a confirmation made
        # under it (PR #141 review): left pending, turning a manual hold off
        # would sell on the next tick off a confirmation from before the
        # hold, not the first tick after a fresh second-bar close. Not
        # _cascade_close(): that resets _cascade_peak and would move the
        # trigger for later candidates.
        if self._cascade_fire_pending and (self._runner_hold_eod
                                           or self._structure_hold_active):
            self._cascade_candidate = None
            self._cascade_fire_pending = False
            self._log_decision("CASCADE_BLOCKED", price=current_option_price,
                               blocked_reason="runner hold active")
        if (not self._runner_hold_eod and not self._structure_hold_active
                and self._cascade_fire_pending
                and self._cascade_active() and (not self._rungs or self._free_qty() > 0)):
            sellable    = self._free_qty() if self._rungs else self.qty_remaining - 1
            qty_cascade = min(max(1, math.floor(sellable * self._cascade_close_pct)),
                              sellable)
            self._cascade_close("CASCADE_FIRE", price=current_option_price, qty=qty_cascade)
            return self._action("CLOSE_PARTIAL", qty_cascade, "CASCADE_EXIT",
                                current_option_price)

        # Runner technical invalidation — any qty, runner phase only. Last in
        # priority: every exit above still wins when it triggers the same tick.
        # 0.8.21: the FINAL runner is exempt from confluence invalidation
        # (it sells the managed contracts, qty_remaining - 1); only the
        # opening-range failure — a clear reversal — sells everything.
        sell_qty = self.runner_exit_sell_qty()
        if sell_qty > 0:
            if sell_qty >= self.qty_remaining:
                return self._action("CLOSE_ALL", self.qty_remaining, "RUNNER_INVALIDATION",
                                    current_option_price)
            # Confluence is acknowledged only once the broker accepts the
            # sale (on_exit_submitted) — a rejected order must retry. The
            # action carries a preserve-one floor so the executor can never
            # sell the final runner, even if a ladder cancel books a fill.
            self._log_decision("RUNNER_INVALIDATION_PARTIAL", qty=sell_qty,
                               kept=self.qty_remaining - sell_qty, price=current_option_price)
            return self._action("CLOSE_PARTIAL", sell_qty, "RUNNER_INVALIDATION",
                                current_option_price, preserve=1)

        return self._action("HOLD", 0, "")

    # ── 0.8.21 runner exits ─────────────────────────────────────────────────

    def runner_exit_sell_qty(self) -> int:
        """Contracts the invalidation exit would sell now: all of them for a
        clear reversal (orb_failed), qty_remaining - 1 for confluence, and
        nothing for confluence when only the final runner is left."""
        if self.qty_remaining <= 0 or not self._runner_exit_fired():
            return 0
        if (self._runner_exit.fired or {}).get("trigger") == "orb_failed":
            return self.qty_remaining
        return max(0, self.qty_remaining - 1)

    def _runner_sl_level(self) -> float | None:
        """The original pre-TP1 stop: the BE guard captured when TP1 moved
        the stop (honors a pre-TP1 user edit), else the value persisted at
        entry."""
        lvl = self._be_guard if self._be_guard else self._orig_stop
        return float(lvl) if lvl and lvl > 0 else None

    def _vwap_closes_view(self) -> list:
        return [{"close": c.get("close"), "vwap": c.get("vwap")}
                for c in self._vwap_wrong_closes]

    def _runner_clock_step(self, price: float) -> dict | None:
        """TP1-clock exit under structure-hold. Starts when premium is at/
        below the TP1 price, cancels on a >15% recovery above it, fires
        only after the clock AND 5 wrong-side 5m closes."""
        tp1 = self.tp1
        if price is None or not tp1:
            return None
        if price <= tp1 and self._tp1_clock_start is None:
            self._tp1_clock_start = self._now()
            self._log_decision("RUNNER_TP1_CLOCK_STARTED", price=price, tp1=tp1,
                               clock_minutes=self._clock_minutes,
                               vwap_wrong_closes=self._vwap_closes_view(),
                               qty_remaining=self.qty_remaining)
        elif (self._tp1_clock_start is not None
              and price > tp1 * (1 + RUNNER_CLOCK_CANCEL_PCT)):
            self._log_decision("RUNNER_TP1_CLOCK_CANCELLED", price=price, tp1=tp1,
                               cancel_above=round(tp1 * (1 + RUNNER_CLOCK_CANCEL_PCT), 4),
                               vwap_wrong_closes=self._vwap_closes_view())
            self._tp1_clock_start = None
            self._structure_floor_ticks = 0
        if self._tp1_clock_start is None:
            return None
        elapsed = (self._now() - self._tp1_clock_start).total_seconds()
        if (price <= tp1 and elapsed >= self._clock_minutes * 60
                and len(self._vwap_wrong_closes) >= RUNNER_VWAP_CLOSES_NEEDED):
            self._structure_floor_ticks += 1
            if self._structure_floor_ticks >= self._sl_ticks_needed:
                self._log_decision("RUNNER_TP1_CLOCK_FIRE", price=price, tp1=tp1,
                                   elapsed_sec=int(elapsed),
                                   vwap_side="wrong",
                                   vwap_wrong_closes=self._vwap_closes_view(),
                                   qty_remaining=self.qty_remaining)
                return self._action("CLOSE_ALL", self.qty_remaining,
                                    "RUNNER_TP1_CLOCK", price)
        else:
            self._structure_floor_ticks = 0
        return None

    def _runner_original_sl_step(self, price: float) -> dict | None:
        """Original pre-TP1 stop as the runner's backstop while the
        breakeven stop is suspended by structure-hold: breach -> 15-min
        grace, recovery cancels, expiry sells. (-50% floor is checked
        before this and sells immediately.) A user stock stop owns the
        premium-stop slot when set, as everywhere else."""
        lvl = self._runner_sl_level()
        if (price is None or lvl is None or not self.tp1_hit or not self.be_stop_active
                or self._sl_stock is not None):
            return None
        if price <= lvl:
            self._runner_sl_recovery_start = None
            if self._runner_sl_grace_start is None:
                self._runner_sl_ticks += 1
                if self._runner_sl_ticks < self._sl_ticks_needed:
                    return None
                self._runner_sl_grace_start = self._now()
                self._log_decision("RUNNER_SL_GRACE_STARTED", price=price, stop=lvl,
                                   seconds=self._runner_sl_grace_seconds,
                                   qty_remaining=self.qty_remaining)
            elapsed = (self._now() - self._runner_sl_grace_start).total_seconds()
            if elapsed >= self._runner_sl_grace_seconds:
                # The expired deadline is KEPT until the broker accepts the
                # sale (on_exit_submitted) or a recovery cancels the breach,
                # so a rejected order retries the exit instead of granting
                # a fresh grace.
                if not self._runner_sl_expiry_logged:
                    self._runner_sl_expiry_logged = True
                    self._log_decision("RUNNER_SL_GRACE_EXPIRED", price=price, stop=lvl,
                                       elapsed_sec=int(elapsed))
                return self._action("CLOSE_ALL", self.qty_remaining,
                                    "RUNNER_ORIGINAL_STOP", price)
            return self._action("HOLD", 0, "RUNNER_SL_GRACE")
        # Back above the original stop.
        self._runner_sl_ticks = 0
        if self._runner_sl_grace_start is not None:
            rec = self._sl_grace_recovery_seconds
            if rec <= 0:
                self._cancel_runner_sl_grace(price, lvl)
            else:
                if self._runner_sl_recovery_start is None:
                    self._runner_sl_recovery_start = self._now()
                if (self._now() - self._runner_sl_recovery_start).total_seconds() >= rec:
                    self._cancel_runner_sl_grace(price, lvl)
        return None

    def _cancel_runner_sl_grace(self, price: float, lvl: float) -> None:
        self._log_decision("RUNNER_SL_GRACE_CANCELLED", price=price, stop=lvl)
        self._runner_sl_grace_start = None
        self._runner_sl_recovery_start = None
        self._runner_sl_expiry_logged = False

    def on_exit_submitted(self, action: dict) -> None:
        """Engine ack: the broker accepted this exit. Only now is the
        confluence signal spent and an expired SL grace finished — a
        rejected order leaves both pending so the next tick retries."""
        if not action:
            return
        if (action.get("reason") == "RUNNER_INVALIDATION" and action.get("preserve")
                and self._runner_exit is not None):
            self._runner_exit.consume_confluence()
        if action.get("type") == "CLOSE_ALL":
            self._runner_sl_grace_start = None
            self._runner_sl_recovery_start = None
            self._runner_sl_expiry_logged = False

    def runner_persist_state(self) -> dict:
        """exit_overrides patch for restart survival (engine writes it on
        change): TP1-clock start, wrong-side VWAP closes, original-SL grace."""
        return {
            "runner_tp1_clock_start": (self._tp1_clock_start.isoformat()
                                       if self._tp1_clock_start else None),
            "runner_vwap_wrong_closes": [dict(c) for c in self._vwap_wrong_closes],
            "runner_sl_grace_start": (self._runner_sl_grace_start.isoformat()
                                      if self._runner_sl_grace_start else None),
        }

    def _on_5m_vwap_close(self, bar, vwap) -> None:
        """Track consecutive 5m closes on the wrong side of session VWAP
        (above for PUT, below for CALL). Counted only under structure-hold;
        a right-side close resets the streak; unknown VWAP changes nothing."""
        if not self._structure_hold_active or vwap is None:
            return
        get = (lambda k: bar.get(k)) if isinstance(bar, dict) else (lambda k: getattr(bar, k, None))
        close, ts = get("close"), get("ts")
        if close is None or ts is None:
            return
        ts = (ts if ts.tzinfo else ET.localize(ts)).astimezone(ET)
        # A 1m bar (start time ts) closes a 5m bar when its end lands on a
        # 5-minute boundary of the session (09:30 ET anchored).
        session_open = ts.replace(hour=9, minute=30, second=0, microsecond=0)
        if ts < session_open or (int((ts - session_open).total_seconds() // 60) + 1) % 5 != 0:
            return
        # `vwap` is a float or a zero-arg callable (resolved only here, on
        # the 5m close, so the engine can compute the full-session VWAP at
        # that bar without doing it every minute). Unknown -> no change.
        if callable(vwap):
            try:
                vwap = vwap()
            except Exception:
                vwap = None
        if not vwap:
            return
        wrong = close > vwap if self.direction == "PUT" else close < vwap
        if wrong:
            self._vwap_wrong_closes.append({"close": round(float(close), 4),
                                            "vwap": round(float(vwap), 4),
                                            "ts": ts.isoformat(timespec="minutes")})
            del self._vwap_wrong_closes[:-RUNNER_VWAP_CLOSES_NEEDED]
        else:
            self._vwap_wrong_closes = []

    def _runner_exit_fired(self) -> bool:
        # Manual hold-to-EOD overrides invalidation too — the user
        # explicitly chose to ride regardless of structure. (Also gates
        # the trail confirm-wait shortcut that reads this.) Structure-
        # hold is the opposite: invalidation is its whole point, so it
        # stays live — but only while the hold is active or the profile
        # enabled invalidation outright; a tracker created for a hold
        # that was later overridden must not keep selling on its own.
        return bool(not self._runner_hold_eod and self.tp1_hit
                    and (self._runner_exit_enabled or self._structure_hold_active)
                    and self._runner_exit is not None and self._runner_exit.fired)

    @property
    def runner_exit_needs_seed(self) -> bool:
        return self._runner_exit is not None and not self._runner_exit.seeded

    def seed_runner_bars(self, bars_1m: list) -> None:
        """Warm the runner exit's swings/RSI with the session's bars so far."""
        if self._runner_exit is not None and not self._runner_exit.seeded:
            self._runner_exit.seed(bars_1m)

    def on_runner_bar(self, bar, zones: list | None = None, vwap: float | None = None,
                      clock_vwap=None) -> dict | None:
        """Feed one closed 1m underlying bar to the runner exit. Arms on the
        first bar after TP1; returns the fire detail once, else None."""
        # 5m closes vs the per-bar SESSION VWAP for the TP1 clock
        # (`clock_vwap`: float or callable). Deliberately NOT the hub-status
        # `vwap` the invalidation tracker uses — that one is stale between
        # ORB events and omits the opening bars.
        self._on_5m_vwap_close(bar, clock_vwap)
        rx = self._runner_exit
        if rx is None:
            return None
        if self.tp1_hit:
            rx.arm()
        # Final runner: confluence can't sell it, so stop evaluating it —
        # a latched confluence fire would otherwise mask a later orb_failed.
        if self.qty_remaining <= 1 and not rx.confluence_spent:
            rx.consume_confluence()
        fired = rx.on_bar(bar, zones, vwap)
        if fired:
            self._log_decision("RUNNER_INVALIDATION_FIRED", **{k: v for k, v in fired.items() if k != "signals"},
                               **fired["signals"])
        return fired

    def _time_stop_armed(self) -> bool:
        return (self._time_stop_minutes > 0 and not self.tp1_hit and not self.time_stop_progress_met
                and self.tp1 > self.entry_premium)

    def _time_stop_target(self) -> float:
        return self.entry_premium + self._time_stop_progress * (self.tp1 - self.entry_premium)

    def _resolve_sl_close(self, reason: str) -> tuple[str, int]:
        """
        Qty to actually close when the pre-TP1 hard stop fires, honoring an
        sl_qty override (see apply_overrides). Only ever partial for
        reason=="HARD_STOP" — BREAKEVEN_STOP always closes in full, since
        that's protecting the whole remaining runner's already-banked TP1
        profit, not a fresh entry the trader chose to partially self-insure.
        Marks the override consumed the moment it fires a genuine partial —
        see the guard in evaluate() that goes inert afterward.
        """
        if reason == "HARD_STOP" and self._sl_qty_override is not None:
            qty = min(self._sl_qty_override, self.qty_remaining)
            if qty < self.qty_remaining:
                self._sl_override_consumed = True
                return "CLOSE_PARTIAL", qty
        return "CLOSE_ALL", self.qty_remaining

    def _is_low_volume(self) -> bool:
        if len(self.volume_buffer) < 3:
            return False
        avg = sum(list(self.volume_buffer)[:-1]) / (len(self.volume_buffer) - 1)
        current = self.volume_buffer[-1]
        return avg > 0 and current < avg * self.profile["volume_exit_threshold"]

    def _parse_time(self, time_str: str) -> time:
        h, m = map(int, time_str.split(":"))
        return time(h, m)

    def _action(self, action_type: str, qty: int, reason: str,
                current_premium: float = None, preserve: int = 0) -> dict:
        if action_type != "HOLD":
            self._log_decision("EXIT", action=action_type, qty=qty, reason=reason, price=current_premium,
                               stop=self.hard_stop, floor=self._sl_outer_floor if self._sl_floor_enabled else None,
                               tp1=self.tp1, tp1_hit=self.tp1_hit, be_stop_active=self.be_stop_active,
                               qty_remaining=self.qty_remaining)
        out = {"type": action_type, "qty": qty, "reason": reason,
               "current_premium": current_premium}
        if preserve:
            out["preserve"] = preserve   # contracts the executor must leave open
        return out

    def _log_decision(self, event: str, **fields) -> None:
        """One structured `[EXIT_DECISION] {json}` line per exit decision or
        grace-state transition (never per HOLD tick) — grep a trade's whole
        exit story by contract in the logs. Never raises."""
        try:
            payload = {"event": event, **self.log_context,
                       **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in fields.items()}}
            logger.info("[EXIT_DECISION] %s", json.dumps(payload, default=str))
        except Exception:
            pass

    def on_underlying_bar(self, open_: float, close: float, ts: datetime | None = None,
                          high: float | None = None, low: float | None = None) -> None:
        """
        Feed one 1-minute bar into the cascade tracker (post-TP1) or the SL
        grace-window tracker (pre-TP1). Must be called from on_bar (bar
        cadence), NOT from quote-tick handlers — inter-bar quotes repeat the
        same underlying price and would reset the counter.

        Pre-TP1 (SL grace) still compares this bar's close to the PREVIOUS
        bar's close — that tracker cares about a sustained adverse drift
        while sitting at the stop, not candle shape.

        Post-TP1 (cascade v2) only counts bars while a candidate is open —
        see _cascade_on_bar. `ts` is the bar's START time (ET, OrbBar.ts);
        without it the bar is assumed to have just closed. Each bar is judged
        by its OWN open vs. close
        — a genuinely red (bearish) candle for a CALL, green (bullish) for a
        PUT — not by comparing to the previous bar's close. The two diverge
        exactly in the noisy post-TP1 window: a bar can gap up and still
        close red while remaining above the prior bar's close (old logic
        called that "recovering"), or be green yet close a cent under the
        prior bar's close (old logic called that "against"). Neither matches
        "3 red candles in a row," which is what cascade is meant to detect
        (2026-07-29 fix — see the cascade-exit-too-eager incident). A doji
        (close == open) is no information either way, same as an equal close
        was under the old comparison — counter unchanged.
        """
        if self._sl_stock is not None:
            # Stock stop: count consecutive 1m closes at/beyond the line
            # (CALL: at/below, PUT: at/above); a close back on the safe side
            # resets it — the same confirm-ticks shape, on bars.
            beyond = close <= self._sl_stock if self.direction == "CALL" else close >= self._sl_stock
            if beyond:
                self._sl_stock_bars += 1
                if self._sl_stock_bars == max(1, self._sl_ticks_needed):
                    self._log_decision("SL_STOCK_CONFIRMED", stock=self._sl_stock, close=close)
            else:
                self._sl_stock_bars = 0
        if not self.tp1_hit:
            # Pre-TP1: feed the SL grace window's consecutive-adverse-bar
            # counter (only meaningful while sl_grace_active — see evaluate()
            # — but tracked unconditionally so the count is already warm the
            # moment grace kicks in, not starting from zero on that first bar).
            if self._sl_grace_last_price is not None:
                against = (
                    close < self._sl_grace_last_price if self.direction == "CALL"
                    else close > self._sl_grace_last_price
                )
                recovering = (
                    close > self._sl_grace_last_price if self.direction == "CALL"
                    else close < self._sl_grace_last_price
                )
                if against:
                    self._sl_grace_down_bars += 1
                elif recovering:
                    self._sl_grace_down_bars = 0
            self._sl_grace_last_price = close
            return  # cascade is only relevant after TP1

        self._cascade_on_bar(open_, close, ts, high, low)

    # ── Cascade v2 ───────────────────────────────────────────────────────────

    def _cascade_active(self) -> bool:
        return (not _CASCADE_EXIT_HARD_DISABLED and self._cascade_enabled
                and self.tp1_hit and self._cascade_peak is not None
                and self.qty_remaining > 1)

    def cascade_trigger_level(self) -> float | None:
        """peak − retrace_pct × (peak − entry) — at the default 0.50 this is the
        brief's entry + 0.50 × (peak − entry). Above entry whenever the peak
        is, so a trim triggered here always banks profit by construction."""
        if self._cascade_peak is None:
            return None
        return self._cascade_peak - self._cascade_retrace_pct * (self._cascade_peak - self.entry_premium)

    @staticmethod
    def _now() -> datetime:
        # THE clock for every exit timer (EOD, trail/BE/SL grace, cascade,
        # time stop). Tests replace it on the instance; production reads
        # wall-clock ET. One clock only — a second direct datetime.now(ET)
        # anywhere in this class reintroduces the split-clock bug class
        # (PR #139 review: EOD guard ignored the frozen test clock).
        return datetime.now(ET)

    @staticmethod
    def cascade_deadline(trigger_at: datetime) -> datetime:
        """Close of the next FULL 5m bar after the trigger: 10:22:30 → 10:30,
        10:25:00 → 10:30. A trigger late in a 5m bar still gets a whole bar."""
        base = trigger_at.replace(second=0, microsecond=0)
        base -= timedelta(minutes=base.minute % 5)
        start = base if base == trigger_at else base + timedelta(minutes=5)
        return start + timedelta(minutes=5)

    def _cascade_on_tick(self, price: float) -> None:
        """Per-tick cascade state: peak tracking, opening a candidate at the
        trigger, and the breakeven floor. Never sells — evaluate() does that."""
        if self._cascade_peak is None:
            return
        if not self._cascade_active():
            if self._cascade_candidate is not None:
                self._cascade_close("CASCADE_BLOCKED", price=price,
                                    blocked_reason="cascade disabled or only the runner remains")
            return
        if price > self._cascade_peak:
            self._cascade_peak = price
        if self._cascade_candidate is not None:
            # Bars stopped arriving (feed gap): don't hold a candidate open
            # past its window on ticks alone.
            if (not self._cascade_fire_pending
                    and self._now() > self._cascade_candidate["deadline"] + timedelta(seconds=90)):
                self._cascade_close("CASCADE_BLOCKED", price=price,
                                    blocked_reason="no 1m bars arrived before the 5m deadline")
                return
            # Floor: premium reached breakeven mid-window — the breakeven
            # stop owns the position now, a trim here would not bank profit.
            if price <= self.entry_premium:
                self._cascade_close("CASCADE_BLOCKED", price=price,
                                    blocked_reason="premium reached breakeven during confirmation window")
            return
        trigger = self.cascade_trigger_level()
        if self.entry_premium < price <= trigger:
            self._cascade_open_candidate(price, trigger)

    def _emit_v2(self, event: dict) -> None:
        """Best-effort v2 sink call — never raises into decision logic."""
        sink = getattr(self, "v2_sink", None)
        if sink is None:
            return
        try:
            sink(event)
        except Exception:
            pass

    def _cascade_open_candidate(self, price: float, trigger: float) -> None:
        now = self._now()
        self._cascade_candidate = {
            "trigger_at":   now,
            "deadline":     self.cascade_deadline(now),
            "trigger":      round(trigger, 4),
            "peak":         round(self._cascade_peak, 4),
            "price":        round(price, 4),
            "against":      0,
            "bars":         [],
        }
        self._log_decision("CASCADE_CANDIDATE", **self._cascade_evidence())
        self._emit_v2({"code": "CASCADE_CANDIDATE", "price": price,
                       "qty_before": self.qty_remaining, "qty_closed": 0,
                       "evidence": self._cascade_evidence()})

    def _cascade_on_bar(self, open_, close, ts, high, low) -> None:
        c = self._cascade_candidate
        if c is None or self._cascade_fire_pending:
            return
        start = ts if ts is not None else self._now() - timedelta(minutes=1)
        if start.tzinfo is None:
            start = ET.localize(start)
        end = start + timedelta(minutes=1)
        if start < c["trigger_at"]:
            return   # bar began before the trigger — not post-trigger evidence
        if end > c["deadline"]:
            self._cascade_close("CASCADE_BLOCKED", price=self._last_option_price,
                                blocked_reason="2x1m did not confirm by the next 5m close")
            return
        against = close < open_ if self.direction == "CALL" else close > open_
        recovering = close > open_ if self.direction == "CALL" else close < open_
        c["bars"].append({"t": start.isoformat(), "o": open_, "h": high, "l": low, "c": close,
                          "against": against, "recovering": recovering})
        if against:
            c["against"] += 1
        elif recovering:
            c["against"] = 0
        # doji (close == open) → count unchanged
        if c["against"] >= CASCADE_CONFIRM_BARS:
            c["confirmed_at"] = end
            self._cascade_fire_pending = True
        elif end >= c["deadline"]:
            self._cascade_close("CASCADE_BLOCKED", price=self._last_option_price,
                                blocked_reason="2x1m did not confirm by the next 5m close")

    def _cascade_evidence(self) -> dict:
        c = self._cascade_candidate or {}
        return {"trigger": c.get("trigger"), "peak": c.get("peak"), "trigger_price": c.get("price"),
                "trigger_at": c.get("trigger_at"), "deadline": c.get("deadline"),
                "confirmed_at": c.get("confirmed_at"), "against_count": c.get("against"),
                "bars": c.get("bars"), "entry": self.entry_premium,
                "retrace_pct": self._cascade_retrace_pct}

    def _cascade_close(self, event: str, price: float | None, **fields) -> None:
        """End the open candidate (fired or blocked), log it with its evidence,
        and re-arm: a fresh peak is tracked from the current premium."""
        evidence = self._cascade_evidence()
        self._log_decision(event, **evidence, price=price, **fields)
        self._emit_v2({"code": event, "price": price,
                       "qty_before": self.qty_remaining,
                       "qty_closed": int(fields.get("qty") or 0),
                       "blocked_reason": fields.get("blocked_reason"),
                       "evidence": evidence})
        self._cascade_candidate    = None
        self._cascade_fire_pending = False
        if price is not None and self._cascade_peak is not None:
            self._cascade_peak = max(price, self.entry_premium)

    # ── User TP rungs ───────────────────────────────────────────────────────

    def _reserved_qty(self) -> int:
        """Contracts owned by user rungs that haven't fired yet. Nothing while
        take-profit is off: the lines are kept for a later re-enable but can't
        fire, so they mustn't shrink what TP2 / cascade / trail may sell."""
        if self._disable_tp1_exit:
            return 0
        return sum(r["qty"] for r in self._rungs if not r["hit"])

    def _free_qty(self) -> int:
        """Contracts an engine level may sell: remaining minus user-line
        reservations minus the runner."""
        return max(0, self.qty_remaining - self._reserved_qty() - 1)

    def _tp1_current_qty(self) -> int:
        """What engine TP1 would sell now (0 once hit or fully replaced)."""
        if self.tp1_hit or self._tp1_replaced or self._disable_tp1_exit or self._tp1_skipped:
            return 0
        if self._tp1_qty_override is not None:
            return min(self._tp1_qty_override, self.qty_remaining)
        return max(1, math.floor(self.qty_remaining * self.profile["tp1_close_pct"]))

    def _tp1_side_effects(self, price: float) -> None:
        """Everything the TP1 branch does besides selling — shared with a
        user line that took all of TP1's qty (it fires AS TP1)."""
        self.tp1_hit       = True
        self._cascade_peak = price
        if self._runner_mode != "none":
            self.mark_breakeven(self.breakeven_level(cap=price))
        if self._runner_mode == "trail":
            self.runner_trail = price * (1 - self.profile["runner_trail_pct"])

    def _evaluate_rungs(self, price: float, underlying: float | None = None) -> dict | None:
        """Fire the lowest reached, unfired user rung, with TP1's tick
        confirmation. Premium rungs fire on the option premium (the premium
        rises into profit for a CALL and a PUT alike); stock rungs — lines
        set by stock price with no premium (no delta to convert through) —
        fire when the underlying crosses the line in the trade's favor
        (PUT: at/below, CALL: at/above) and sell at the market premium.
        Returns None to let the engine branches run."""
        pending = [r for r in self._rungs if not r["hit"]]
        prem_rungs = sorted((r for r in pending if r.get("premium") is not None),
                            key=lambda r: r["premium"])
        stock_rungs = [r for r in pending
                       if r.get("premium") is None and r.get("stock_price") is not None]
        # Stock lines are reached in the direction the stock moves: a PUT
        # meets its highest line first as the stock falls, a CALL its
        # lowest line first as it rises.
        stock_rungs.sort(key=lambda r: r["stock_price"], reverse=(self.direction == "PUT"))
        for r in prem_rungs:
            if price < r["premium"]:
                r["_ticks"] = 0
                continue
            # An engine level priced at/below this rung and also reached
            # fires first, in its own branch.
            if (not self.tp1_hit and not self._tp1_replaced and not self._disable_tp1_exit
                    and self.tp1 <= r["premium"] and price >= self.tp1):
                return None
            if (self._use_tp2 and self.tp1_hit and not self.tp2_hit
                    and self.tp2 <= r["premium"] and price >= self.tp2):
                return None
            action = self._fire_rung(r, price)
            if action is not None:
                return action
        for r in stock_rungs:
            if underlying is None:
                r["_ticks"] = 0
                continue
            reached = ((underlying <= r["stock_price"]) if self.direction == "PUT"
                       else (underlying >= r["stock_price"]))
            if not reached:
                r["_ticks"] = 0
                continue
            # An engine premium level also reached this tick fires first.
            if (not self.tp1_hit and not self._tp1_replaced and not self._disable_tp1_exit
                    and price >= self.tp1):
                return None
            if (self._use_tp2 and self.tp1_hit and not self.tp2_hit and price >= self.tp2):
                return None
            action = self._fire_rung(r, price)
            if action is not None:
                return action
        return None

    def _fire_rung(self, r: dict, price: float) -> dict | None:
        """Confirm-tick + sell for one reached rung (premium or stock)."""
        r["_ticks"] = r.get("_ticks", 0) + 1
        if r["_ticks"] < self._tp1_ticks_needed:
            return self._action("HOLD", 0, "TP_RUNG_CONFIRMING")
        # The runner may take a line (inline exit lines §3): a line that owns
        # the last contract closes the trade.
        qty = min(r["qty"], self.qty_remaining)
        r["hit"] = True
        r["hit_premium"] = round(price, 4)
        r["hit_at"] = self._now().isoformat(timespec="seconds")
        self._log_decision("TP_RUNG_HIT", rung=r["id"], premium=r.get("premium"),
                           stock_price=r.get("stock_price"), qty=qty, price=price,
                           source=r.get("source"))
        if r.get("replaces_tp1") and not self.tp1_hit:
            self._tp1_side_effects(price)          # this line IS TP1
        elif not self.be_stop_active and self._runner_mode != "none" and price > self.entry_premium:
            # BE arms after the first TP hit, whichever rung it was.
            self.mark_breakeven(self.breakeven_level(cap=price))
        if qty <= 0:
            return self._action("HOLD", 0, "TP_RUNG_NOTHING_LEFT")
        if qty >= self.qty_remaining:
            return self._action("CLOSE_ALL", qty, "TP_RUNG", price)
        return self._action("CLOSE_PARTIAL", qty, "TP_RUNG", price)

    def set_tp_rungs(self, rungs: list, current_price: float | None = None,
                     allow_immediate: bool = False,
                     current_underlying: float | None = None) -> list:
        """
        Replace this trade's user TP rungs with `rungs` (the full desired
        list — fired rungs are kept as history and can't be edited). Each:
        {id?, premium?, qty, stock_price?, source?}. A rung needs a premium,
        a stock price, or both — a stock-only line fires when the underlying
        crosses the line in the trade's favor (PUT: at/below, CALL: at/above)
        and sells at the market premium then. Enforced here, whatever
        the client sent (§9):
          • saving lines turns take-profit on (apply_overrides flips it
            first — redesign spec §4); lines kept while TP is off reserve
            nothing (see _reserved_qty);
          • a premium, when set, is above entry (a TP never sells at a loss);
          • a new or moved line's premium is above `current_price` — it
            would fire on the next tick — unless `allow_immediate` (the
            app's second confirm, §4.4). Skipped when current_price is None;
          • a new or moved stock line must sit on the profitable side of
            `current_underlying` (PUT: below it, CALL: above it) — a line
            the stock already crossed is already reached, same guard as the
            premium, same `allow_immediate` escape. Skipped when the
            underlying is unknown;
          • qty ≥ 1, no two lines at the same premium (nor on an engine
            TP1/TP2 premium), no two lines at the same stock price;
          • at most one rung per contract, and every rung + TP1's remaining
            qty fits in qty_remaining — the runner may take a line
            (inline exit lines spec §3), so N contracts hold N lines.
        The first user line takes its qty out of TP1's allocation (§4.5).
        Raises ValueError without changing anything on invalid input.
        """
        import uuid
        if not isinstance(rungs, list):
            raise ValueError("tp_rungs must be a list")
        fired = [r for r in self._rungs if r["hit"]]
        fired_ids = {r["id"] for r in fired}
        existing = {r["id"]: r for r in self._rungs}
        now_iso = self._now().isoformat(timespec="seconds")
        new: list[dict] = []
        for raw in rungs:
            if not isinstance(raw, dict):
                raise ValueError("each TP line must be an object")
            rid = str(raw.get("id") or "")
            if rid in fired_ids:
                continue                                  # history, immutable
            # Premium is optional when the line is stock-triggered.
            raw_prem = raw.get("premium")
            premium = None
            if raw_prem is not None:
                try:
                    premium = round(float(raw_prem), 4)
                except (TypeError, ValueError):
                    raise ValueError("each TP line needs a premium or a stock price") from None
                if not math.isfinite(premium) or premium <= 0:
                    raise ValueError("TP premium must be above $0")
            try:
                qty = int(raw["qty"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("each TP line needs a whole-number qty") from None
            if qty < 1:
                raise ValueError("each TP line must sell at least 1 contract")
            sp_raw = raw.get("stock_price")
            sp = None
            if sp_raw is not None:
                # bool is an int subclass — True would silently become $1.00
                # and arm a rung that fires on the next tick. A present but
                # unusable value is a client error, not an absent trigger.
                if (isinstance(sp_raw, bool) or not isinstance(sp_raw, (int, float))
                        or not math.isfinite(sp_raw) or sp_raw <= 0):
                    raise ValueError("TP stock price must be a number above $0")
                sp = round(float(sp_raw), 2)
            if premium is None and sp is None:
                raise ValueError("each TP line needs a premium or a stock price")
            if premium is not None and premium <= self.entry_premium:
                raise ValueError(f"A TP at ${premium:.2f} is at or below entry (${self.entry_premium:.2f}) "
                                 f"— it would sell at a loss; set a stop instead")
            prev = existing.get(rid) or {}
            prev_prem = prev.get("premium")
            prev_sp = prev.get("stock_price")
            moved = (not prev
                     or (premium is not None and (prev_prem is None or abs(prev_prem - premium) >= 0.005))
                     or (sp is not None and (prev_sp is None or abs(prev_sp - sp) >= 0.05)))
            if moved and not allow_immediate:
                if premium is not None and current_price is not None and premium <= current_price:
                    raise ValueError(f"A TP at ${premium:.2f} is already reached (premium now "
                                     f"${current_price:.2f}) — it would fire on the next tick")
                if sp is not None and current_underlying is not None:
                    # Wording the chart toasts verbatim (inline exit lines §10).
                    if self.direction == "PUT" and sp >= current_underlying:
                        raise ValueError(f"A TP sits below the current price (${current_underlying:.2f})")
                    if self.direction == "CALL" and sp <= current_underlying:
                        raise ValueError(f"A TP sits above the current price (${current_underlying:.2f})")
            new.append({
                "id": rid or uuid.uuid4().hex[:10],
                "premium": premium,
                "qty": qty,
                "stock_price": sp,
                "source": raw.get("source") or prev.get("source") or "edit-card",
                "created_at": prev.get("created_at") or now_iso,
                "hit": False,
            })
        prices = ([r["premium"] for r in new if r["premium"] is not None]
                  + [r["premium"] for r in fired if r.get("premium") is not None])
        stocks = ([r["stock_price"] for r in new if r["stock_price"] is not None]
                  + [r["stock_price"] for r in fired if r.get("stock_price") is not None])
        engine_prices = []
        if not self.tp1_hit and not self._tp1_replaced and not self._tp1_skipped:
            engine_prices.append(("TP1", self.tp1))
        if self._use_tp2 and not self.tp2_hit and not self._tp2_skipped:
            engine_prices.append(("TP2", self.tp2))
        for i, p_ in enumerate(prices):
            if any(abs(p_ - q) < 0.005 for q in prices[i + 1:]):
                raise ValueError(f"Already a line at ${p_:.2f}")
            for name, q in engine_prices:
                if abs(p_ - q) < 0.005:
                    raise ValueError(f"Already a line at ${p_:.2f} ({name})")
        for i, s_ in enumerate(stocks):
            if any(abs(s_ - q) < 0.05 for q in stocks[i + 1:]):
                raise ValueError(f"A TP line already sits at ${s_:.2f}")
        max_rungs = max(0, self.qty_remaining)
        line_qty = sum(r["qty"] for r in new)
        if len(new) > max_rungs:
            raise ValueError(f"All {max_rungs} contract{'s' if max_rungs != 1 else ''} already have TP lines — "
                             f"delete one to add another")
        if line_qty > max_rungs:
            raise ValueError(f"Not enough contracts: lines sell {line_qty} — {max_rungs} open")

        # TP1 carve: the earliest-created user line takes from TP1 (only
        # while TP1 hasn't fired).
        base = self._tp1_base_qty
        tp1_live = not self.tp1_hit and not self._disable_tp1_exit and not self._tp1_skipped
        if tp1_live and new and base is None:
            base = self._tp1_current_qty() if not self._tp1_replaced else 0
        first = min(new, key=lambda r: r["created_at"]) if (new and tp1_live) else None
        for r in new:
            r["from_tp1"] = min(r["qty"], base) if (r is first and base) else 0
            r["replaces_tp1"] = bool(r is first and base and r["qty"] >= base)
        tp1_left = (base - first["from_tp1"]) if (first and base) else (self._tp1_current_qty() if tp1_live and not new else 0)
        # Lines are the user's instructions: when they need TP1's remaining
        # contracts, TP1 gives them up (down to nothing — then it's skipped,
        # like a fully replaced TP1). N contracts hold N lines (§3).
        if new and tp1_live:
            tp1_left = max(0, min(tp1_left, self.qty_remaining - line_qty))

        # Apply (validated — nothing above mutated state).
        if tp1_live:
            if new:
                if self._tp1_override_before is _UNSET:
                    self._tp1_override_before = self._tp1_qty_override
                self._tp1_base_qty = base
                if tp1_left > 0:
                    self._tp1_qty_override, self._tp1_replaced = tp1_left, False
                else:
                    self._tp1_qty_override, self._tp1_replaced = None, True
            elif self._tp1_override_before is not _UNSET:
                # Every line removed before TP1 fired: TP1 gets its qty back.
                self._tp1_qty_override = self._tp1_override_before
                self._tp1_override_before = _UNSET
                self._tp1_replaced, self._tp1_base_qty = False, None
        self._rungs = fired + new
        self._log_decision("TP_RUNGS_SET", rungs=[(r["premium"], r["qty"], r["from_tp1"]) for r in new],
                           tp1_qty=self._tp1_qty_override, tp1_replaced=self._tp1_replaced)
        return self.rungs_public()

    def rung_hit_premiums(self) -> list:
        """Fill premiums of fired user lines — known-reached levels for the
        restart cascade-peak seed (orb_engine._seed_restored_cascade_peak)."""
        return [r["hit_premium"] for r in self._rungs if r.get("hit") and isinstance(r.get("hit_premium"), (int, float))]

    def rungs_public(self) -> list:
        return [{k: v for k, v in r.items() if not k.startswith("_")} for r in self._rungs]

    def rungs_state(self) -> dict:
        """Everything set_tp_rungs changed, for exit_overrides (restart)."""
        return {
            "tp_rungs": self.rungs_public(),
            "tp1_qty_override": self._tp1_qty_override,
            "tp1_replaced": self._tp1_replaced,
            "tp1_base_qty": self._tp1_base_qty,
            "tp1_override_before": None if self._tp1_override_before is _UNSET else self._tp1_override_before,
            "tp1_override_before_set": self._tp1_override_before is not _UNSET,
            "tp1_skipped": self._tp1_skipped,
            "tp2_skipped": self._tp2_skipped,
        }

    def restore_rungs(self, state: dict | None) -> None:
        """Inverse of rungs_state() — called by recover_position()."""
        if not state:
            return
        self._tp1_skipped = bool(state.get("tp1_skipped"))
        self._tp2_skipped = bool(state.get("tp2_skipped"))
        if not state.get("tp_rungs") and not state.get("tp1_override_before_set"):
            return
        # Normalise every stored line — a malformed row is dropped, never
        # allowed to crash evaluate() (which reads these keys every tick).
        rungs = []
        for r in state.get("tp_rungs") or []:
            if not isinstance(r, dict):
                continue
            try:
                qty = int(r["qty"])
                premium = (round(float(r["premium"]), 4)
                           if r.get("premium") is not None else None)
            except (KeyError, TypeError, ValueError):
                continue
            if premium is None and r.get("stock_price") is None:
                continue                                  # a rung needs a trigger
            rungs.append({**r, "premium": premium, "qty": qty, "hit": bool(r.get("hit")),
                          "id": str(r.get("id") or f"restored-{len(rungs)}")})
        self._rungs = rungs
        self._tp1_qty_override = state.get("tp1_qty_override")
        self._tp1_replaced = bool(state.get("tp1_replaced"))
        self._tp1_base_qty = state.get("tp1_base_qty")
        self._tp1_override_before = (state.get("tp1_override_before")
                                     if state.get("tp1_override_before_set") else _UNSET)
        # A fired line that had taken all of TP1 was TP1 — restore that
        # progress the way recover_position restores an engine TP1 hit.
        if any(r.get("hit") for r in self._rungs):
            self.be_stop_active = True
            if any(r.get("hit") and r.get("replaces_tp1") for r in self._rungs):
                self.tp1_hit = True

    def ladder(self) -> list:
        """The one rung list (engine + user), premium order, for the Edit
        card / chart / position strip. qty is what each rung sells; the
        runner is whatever is left. The line that took all of TP1's qty
        (replaces_tp1) sorts first — it IS TP1 — and a stock-only line (no
        premium) sorts after the premium rungs."""
        out = []
        reserved = self._reserved_qty()
        tp1_qty = self._tp1_current_qty()
        if not self._tp1_replaced and not self._disable_tp1_exit and not self._tp1_skipped:
            out.append({"key": "tp1", "source": "engine", "premium": round(self.tp1, 4),
                        "qty": tp1_qty, "hit": self.tp1_hit, "hit_premium": self.tp1_hit_premium})
        for r in self._rungs:
            out.append({"key": r["id"], "source": r.get("source") or "edit-card", "premium": r["premium"],
                        "qty": r["qty"], "hit": r["hit"], "stock_price": r.get("stock_price"),
                        "replaces_tp1": r.get("replaces_tp1", False), "hit_premium": r.get("hit_premium"),
                        # How much of this line's qty came out of TP1 (§4.5) —
                        # lets the Edit card show the exact TP1 qty while editing.
                        "from_tp1": r.get("from_tp1", 0)})
        if self._use_tp2 and not self._disable_tp1_exit and not self._tp2_skipped:
            pool = max(0, self.qty_remaining - tp1_qty - reserved)
            if self.tp2_hit:
                tp2_qty = 0
            elif self._tp2_qty_override is not None:
                tp2_qty = min(self._tp2_qty_override, pool)
            elif self.profile.get("tp2_close_pct", 0) >= 1.0:
                tp2_qty = max(0, pool - (1 if self._rungs else 0))
            else:
                tp2_qty = min(pool, max(1, math.floor(max(pool, 1) * self.profile.get("tp2_close_pct", 0))))
                if self._rungs:
                    tp2_qty = min(tp2_qty, max(0, pool - 1))
            out.append({"key": "tp2", "source": "engine", "premium": round(self.tp2, 4),
                        "qty": tp2_qty, "hit": self.tp2_hit, "hit_premium": self.tp2_hit_premium})
        out.sort(key=lambda x: (0 if x.get("replaces_tp1") else 1,
                                x["premium"] if x["premium"] is not None else float("inf")))
        for i, x in enumerate(out, 1):
            x["label"] = f"TP{i}"
        return out

    def update_qty(self, qty_closed: int) -> None:
        """Call after executing a partial close so remaining contract count stays accurate."""
        self.qty_remaining = max(0, self.qty_remaining - qty_closed)

    def _compute_use_tp2(self, qty: int) -> bool:
        """Shared with __init__ — see its comment above self._use_tp2 for why
        a 1-contract count is a hard override rather than just a default."""
        return False if qty <= 1 else self.profile.get("use_tp2", qty > 2)

    def recompute_use_tp2(self) -> None:
        """
        Re-derive `_use_tp2` from the CURRENT qty_remaining — call this after
        anything that changes the contract count post-entry (currently just
        ORBEngine.add_to_position()). Without this, a position that started
        at qty=1 (use_tp2 hard-forced False in __init__) stayed locked out of
        TP2 forever even after contracts were added and a runner became
        possible again (2026-09-02 fix).
        """
        self._use_tp2 = self._compute_use_tp2(self.qty_remaining)

    def apply_overrides(self, hard_stop: float | None = None, tp1: float | None = None,
                        tp2: float | None = None, sl_qty: int | None = None,
                        tp1_qty: int | None = None, tp2_qty: int | None = None,
                        sl_grace_minutes=_UNSET,
                        runner_mode: str | None = None,
                        cascade_enabled: bool | None = None,
                        runner_hold_eod: bool | None = None,
                        sl_enabled: bool | None = None,
                        tp_enabled: bool | None = None,
                        sl_floor_enabled: bool | None = None,
                        sl_outer_floor: float | None = None,
                        be_grace_seconds: int | None = None,
                        cancel_be_grace: bool = False,
                        tp_rungs: list | None = None,
                        current_price: float | None = None,
                        current_underlying: float | None = None,
                        sl_stock_price=_UNSET,
                        allow_immediate: bool = False) -> dict:
        """
        Validate and apply user-supplied SL/TP1/TP2 price and/or qty overrides
        to this (already open) position. Raises ValueError with a user-facing
        message on invalid input — never partially applies a rejected field.

        sl_qty/tp1_qty/tp2_qty are the "Advanced" per-level contract counts
        (see EditExitsModal) — how many of qty_remaining to sell at that
        level, replacing the profile's fixed close percentage. Only available
        when use_tp2 (qty > 1 at entry — see __init__); a 1-contract trade has
        no runner to split, so there is nothing for these to override. sl_qty
        is a genuine partial: firing it once sells exactly that many and
        leaves the rest running unprotected (see _resolve_sl_close) — the
        trader is explicitly choosing that trade-off, not asking for a lower
        stop.

        sl_grace_minutes is the independent per-trade "stop type" choice —
        None (or omitted) means Hard Stop, 5/10/15 arms the matching grace
        window (see profiles.py's grace_fields_for_minutes) on top of
        whatever sizing profile this trade already uses, decoupled from the
        SL_5/SL_10 profile identities. Omit the kwarg entirely to leave the
        current stop type untouched — it uses a sentinel default (not None)
        specifically so "not provided" and "explicitly switch to Hard Stop"
        are distinguishable.

        runner_mode ("trail"/"be_hold"/"none") and cascade_enabled let the
        user change how the runner is managed on an OPEN position — e.g. flip
        off cascade mid-trade if they've decided to just let the runner ride.
        Neither touches qty_remaining > 1 in evaluate(), which always exempts
        a single-contract runner from both regardless of these flags.

        sl_enabled/tp_enabled let a runner run its course (or hold into
        close) on an already-open position, same convention as the
        entry-time toggle (see immediate_trade_by_ticker). Disabling SL zeros
        self.hard_stop (the evaluate() breach check compares against this
        live float directly, not profile["max_loss_pct"], so this is what
        actually silences it) and mirrors that onto profile["max_loss_pct"]
        so to_dict()'s sl_enabled — which reads the profile, for parity with
        the entry-time-disabled case — stays consistent. Disabling TP just
        flips _disable_tp1_exit (TP2 can never fire without TP1 first, so
        nothing else is needed). Re-enabling either requires a real price
        provided in this SAME call (hard_stop/tp1 above) unless one already
        exists — turning "on" a stop that's still 0 would silently stay
        unreachable despite claiming to be active.

        sl_floor_enabled toggles the absolute worst-case floor (see
        __init__'s _sl_outer_floor) on/off for this trade independently of
        the grace-timer duration itself — off lets a position (typically a
        swing) hold through a drop past the floor price instead of being
        force-closed there. No-op if this trade's profile never defined a
        floor in the first place (_sl_outer_floor is None either way).

        sl_outer_floor directly overrides the floor PRICE itself (as opposed
        to sl_floor_enabled, which only toggles it on/off) — lets the user
        pick their own worst-case sell price instead of the profile's
        %-derived default. Applied after sl_grace_minutes below so that if a
        caller ever passes both in the same call, the explicit price wins
        over the grace-timer's own %-derived floor recompute.

        Shared by the mid-trade PATCH /configs/<id>/exits route and the
        confirm-entry approve path (edited fields from the confirmation modal,
        applied right after the real fill so levels are relative to the actual
        entry premium, not the pre-fill estimate shown in the modal).
        """
        if hard_stop is not None and hard_stop <= 0:
            raise ValueError("hard_stop must be > 0")
        # A user stop is a hard-stop override only; the worst-case floor stays
        # a separate backstop and is checked FIRST in evaluate(). A stop at or
        # below an armed floor could never be the one that sells, so refuse it
        # rather than let the floor silently win (PR #121 review).
        floor_after = sl_outer_floor if sl_outer_floor is not None else self._sl_outer_floor
        floor_on = self._sl_floor_enabled if sl_floor_enabled is None else sl_floor_enabled
        if (hard_stop is not None and floor_on and floor_after is not None
                and hard_stop <= floor_after):
            raise ValueError(f"Stop ${hard_stop:.2f} is at or below the floor ${floor_after:.2f}, which "
                             f"would sell first — set the stop above the floor, or turn the floor off")
        if sl_outer_floor is not None and sl_outer_floor <= 0:
            raise ValueError("sl_outer_floor must be > 0")
        if be_grace_seconds is not None and not (0 <= be_grace_seconds <= BE_GRACE_MAX_SECONDS):
            raise ValueError(f"be_grace_seconds must be between 0 and {BE_GRACE_MAX_SECONDS}")
        if runner_mode is not None and runner_mode not in ("trail", "be_hold", "none"):
            raise ValueError("runner_mode must be 'trail', 'be_hold', or 'none'")
        if tp1 is not None and tp1 <= self.entry_premium:
            raise ValueError("tp1 must be above entry premium")
        for label, qty in (("Stop-loss", sl_qty), ("TP1", tp1_qty), ("TP2", tp2_qty)):
            if qty is not None and (qty < 1 or qty > self.qty_remaining):
                raise ValueError(f"{label} quantity must be between 1 and {self.qty_remaining}")
        if tp2_qty is not None and not self._use_tp2:
            raise ValueError("TP2 is not available for this position (single contract)")
        grace_fields = None
        if sl_grace_minutes is not _UNSET:
            grace_fields = grace_fields_for_minutes(sl_grace_minutes)  # raises ValueError on bad input
        # Stock stop: a number sets/moves it, None clears it. It sits on the
        # adverse side of the stock (CALL: below, PUT: above) — a stop the
        # stock already crossed would sell on the next confirmed bar.
        if sl_stock_price is not _UNSET and sl_stock_price is not None:
            try:
                sl_stock_price = round(float(sl_stock_price), 2)
            except (TypeError, ValueError):
                raise ValueError("sl_stock_price must be a number") from None
            if not math.isfinite(sl_stock_price) or sl_stock_price <= 0:
                raise ValueError("sl_stock_price must be above $0")
            if current_underlying is not None:
                if self.direction == "CALL" and sl_stock_price >= current_underlying:
                    raise ValueError(f"A stop sits below the current price (${current_underlying:.2f})")
                if self.direction == "PUT" and sl_stock_price <= current_underlying:
                    raise ValueError(f"A stop sits above the current price (${current_underlying:.2f})")
        # Re-enable validation runs BEFORE any mutation (PR #139 review):
        # these raises used to sit after the runner-hold/hard-stop/etc.
        # mutations below, so a rejected edit (e.g. {runner_hold_eod: true,
        # sl_enabled: true} with no stop price) returned 400 while leaving
        # trail/cascade disabled in memory and persistence unchanged.
        if sl_enabled:
            _stock_on = sl_stock_price is not _UNSET and sl_stock_price is not None
            if hard_stop is None and self.hard_stop <= 0 and not _stock_on and self._sl_stock is None:
                raise ValueError("Set a stop-loss price to re-enable Stop Loss")
        if tp_enabled:
            _tp_on_first = bool(tp_rungs) and self._disable_tp1_exit
            if not _tp_on_first and tp1 is None and (self.tp1 is None or self.tp1 <= self.entry_premium):
                raise ValueError("Set a TP1 price to re-enable Take Profit")
        # A TP line saved with tp_enabled=true turns take profit on (inline
        # exit lines §3): flip it BEFORE the lines are validated (they're
        # refused while TP is off), and back if they're rejected.
        # Saving lines implies TP on — sent or not (redesign §4.2). A user line
        # in the same call is itself the TP price, so the TP1 check is moot.
        tp_on_first = bool(tp_rungs) and self._disable_tp1_exit and tp_enabled is not False
        skip_before = (self._tp1_skipped, self._tp2_skipped)
        if tp_on_first:
            tp_enabled = True
            self._disable_tp1_exit = False
            # Already-passed engine levels don't fire retroactively — the
            # user's line is the live TP (§4.3). Marked before the lines are
            # validated so TP1's carve sees a skipped TP1 as selling nothing.
            if current_price is not None:
                if not self.tp1_hit and not self._tp1_replaced and current_price >= self.tp1:
                    self._tp1_skipped = True
                if self._use_tp2 and not self.tp2_hit and current_price >= self.tp2:
                    self._tp2_skipped = True
        # TP rungs are validated + applied first: set_tp_rungs raises before
        # mutating anything, so a rejected ladder leaves every other field
        # in this call unapplied too.
        rungs_changed = None
        if tp_rungs is not None:
            if tp1_qty is not None:
                raise ValueError("Set TP1's quantity through the TP lines when lines are being saved")
            try:
                rungs_changed = self.set_tp_rungs(tp_rungs, current_price, allow_immediate,
                                                  current_underlying=current_underlying)
            except ValueError:
                if tp_on_first:
                    self._disable_tp1_exit = True
                    self._tp1_skipped, self._tp2_skipped = skip_before
                raise
            if tp_on_first and (self._tp1_skipped, self._tp2_skipped) != skip_before:
                    self._log_decision("TP_REENABLE_SKIPPED_PASSED", tp1=self._tp1_skipped,
                                       tp2=self._tp2_skipped, price=current_price)

        changed = {}
        if rungs_changed is not None:
            changed["tp_rungs"] = rungs_changed
        if hard_stop is not None:
            self.hard_stop = hard_stop
            changed["hard_stop"] = round(hard_stop, 4)
            # One live stop: a premium stop replaces a stock stop (§3.2).
            if self._sl_stock is not None and sl_stock_price is _UNSET:
                self._sl_stock, self._sl_stock_bars = None, 0
                changed["sl_stock_price"] = None
        if tp1 is not None:
            self.tp1 = tp1
            changed["tp1"] = round(tp1, 4)
        if tp2 is not None:
            self.tp2 = tp2
            changed["tp2"] = round(tp2, 4)
        if sl_qty is not None:
            self._sl_qty_override = sl_qty
            changed["sl_qty"] = sl_qty
        if tp1_qty is not None:
            self._tp1_qty_override = tp1_qty
            changed["tp1_qty"] = tp1_qty
        if tp2_qty is not None:
            self._tp2_qty_override = tp2_qty
            changed["tp2_qty"] = tp2_qty
        if grace_fields is not None:
            self._sl_grace_enabled = grace_fields["sl_grace_enabled"]
            self._sl_grace_seconds = grace_fields.get("sl_grace_seconds", 0)
            self._sl_grace_recovery_seconds = grace_fields.get("sl_grace_recovery_seconds", 0)
            # A stop-type switch never wipes the floor (2026-10-02): an
            # explicitly-set floor price is kept as-is; otherwise the floor
            # follows the new timer's default depth, and switching to Hard
            # Stop (no default depth) keeps whatever floor is already armed.
            outer_floor_pct = grace_fields.get("sl_outer_floor_pct")
            if not self._sl_floor_custom and outer_floor_pct is not None:
                self._sl_outer_floor = self.entry_premium * (1 - outer_floor_pct)
            if not self._sl_grace_enabled:
                # Switching to Hard Stop cancels any grace window already in
                # progress — a pending countdown shouldn't linger after the
                # user deliberately turns the timer off.
                self._sl_grace_active    = False
                self._sl_grace_down_bars = 0
                self._sl_grace_start     = None
                self._sl_recovery_start  = None
            changed["sl_grace_minutes"] = sl_grace_minutes
        if runner_mode is not None:
            self._runner_mode = runner_mode
            changed["runner_mode"] = runner_mode
        if cascade_enabled is not None:
            self._cascade_enabled = cascade_enabled
            changed["cascade_enabled"] = cascade_enabled
        if runner_hold_eod is not None:
            self._runner_hold_eod = bool(runner_hold_eod)
            if self._runner_hold_eod:
                # Cancel any in-flight trail/BE countdowns — the user just
                # said hold; a pending timer must not sell into that.
                self._trail_breach_start = None
                self._be_grace_start = None
                # Manual hold supersedes the automatic structure-hold
                # (0.8.18): "ride regardless" also means no TP1 floor and
                # no invalidation. Turning manual hold back off does not
                # resurrect the structure-hold — trail/BE resume instead.
                if self._structure_hold_active:
                    self._structure_hold_active = False
                    self._tp1_clock_start = None
                    self._runner_sl_grace_start = None
                    self._runner_sl_recovery_start = None
                    self._vwap_wrong_closes = []
                    self._log_decision("RUNNER_STRUCTURE_HOLD_OVERRIDDEN",
                                       floor=self._structure_hold_floor)
            elif self.tp1_hit and self._runner_mode == "trail":
                # Re-arm the trail from the peak premium seen so far
                # (ratchet only ever moves up), with a fresh confirm
                # window — if price is already below the floor, the
                # normal 60s confirm runs before any sale.
                self.runner_trail = max(
                    self.runner_trail,
                    self._peak_premium * (1 - self.profile["runner_trail_pct"]),
                )
                self._trail_breach_start = None
            changed["runner_hold_eod"] = self._runner_hold_eod
        if sl_enabled is not None:
            if not sl_enabled:
                self.hard_stop = 0.0
                self.profile["max_loss_pct"] = 1.0
                # Stop off means no stop of either kind.
                if self._sl_stock is not None and sl_stock_price is _UNSET:
                    self._sl_stock, self._sl_stock_bars = None, 0
                    changed["sl_stock_price"] = None
                # Also stamp "hard_stop" itself so the route's existing
                # persist-to-orb_trades call (keyed off changed.get(
                # "hard_stop")) captures the 0.0 too — otherwise a restart
                # would restore the pre-disable stop price from that row and
                # silently re-enable SL, the same class of bug
                # update_exit_levels' docstring describes.
                changed["hard_stop"] = 0.0
            else:
                stock_on = sl_stock_price is not _UNSET and sl_stock_price is not None
                if hard_stop is None and self.hard_stop <= 0 and not stock_on and self._sl_stock is None:
                    raise ValueError("Set a stop-loss price to re-enable Stop Loss")
                self.profile["max_loss_pct"] = (
                    max(0.01, min(0.99, (self.entry_premium - self.hard_stop) / self.entry_premium))
                    if self.entry_premium else 0.5
                )
            changed["sl_enabled"] = sl_enabled
        if tp_enabled is not None:
            if not tp_enabled:
                self._disable_tp1_exit = True
            else:
                if (not tp_on_first and tp1 is None
                        and (self.tp1 is None or self.tp1 <= self.entry_premium)):
                    raise ValueError("Set a TP1 price to re-enable Take Profit")
                self._disable_tp1_exit = False
            changed["tp_enabled"] = tp_enabled
        if sl_floor_enabled is not None:
            self._sl_floor_enabled = sl_floor_enabled
            changed["sl_floor_enabled"] = sl_floor_enabled
        if sl_outer_floor is not None:
            self._sl_outer_floor = sl_outer_floor
            self._sl_floor_custom = True
            changed["sl_outer_floor"] = round(sl_outer_floor, 4)
        if be_grace_seconds is not None:
            self._be_grace_seconds = be_grace_seconds
            if be_grace_seconds == 0:
                self._be_grace_start = None
            changed["be_grace_seconds"] = be_grace_seconds
        if sl_stock_price is not _UNSET:
            if sl_stock_price != self._sl_stock:
                self._sl_stock_bars = 0
            self._sl_stock = sl_stock_price
            changed["sl_stock_price"] = sl_stock_price
        if cancel_be_grace and self._be_grace_start is not None:
            # Trader chose to hold through this breach: stop the countdown,
            # keep the position. The breakeven stop stays armed — still below
            # it on the next confirmed tick starts a fresh window.
            self._be_grace_start = None
            changed["be_grace_cancelled"] = True
        if changed:
            self._log_decision("OVERRIDES_APPLIED", **{k: v for k, v in changed.items()})
        return changed

    def to_dict(self) -> dict:
        # Absolute timestamps (not durations) so a client never has to run its
        # own independent countdown clock — it just computes
        # deadline - now() every render, anchored to the same instant the
        # backend is anchored to. See the 2026-07-27 SL_5/SL_10 discussion.
        sl_grace_deadline = (
            (self._sl_grace_start + timedelta(seconds=self._sl_grace_seconds)).isoformat()
            if self._sl_grace_active and self._sl_grace_start else None
        )
        sl_recovery_deadline = (
            (self._sl_recovery_start + timedelta(seconds=self._sl_grace_recovery_seconds)).isoformat()
            if self._sl_grace_active and self._sl_recovery_start else None
        )
        return {
            "entry_premium":       self.entry_premium,
            "hard_stop":           self.hard_stop,
            "tp1":                 self.tp1,
            "tp2":                 self.tp2,
            "runner_trail":        self.runner_trail,
            "tp1_hit":             self.tp1_hit,
            "tp2_hit":             self.tp2_hit,
            "be_stop_active":      self.be_stop_active,
            "use_tp2":             self._use_tp2,
            "qty":                 self.qty,
            "qty_remaining":       self.qty_remaining,
            # Whether SL/TP are actually live for this trade — explicit
            # booleans rather than making the client infer it from hard_stop
            # being near 0 or tp1 being unset, which is ambiguous for a
            # legitimately cheap contract. sl_enabled mirrors the
            # NO_STOP_LOSS convention (max_loss_pct >= 1.0 == unreachable);
            # tp_enabled mirrors disable_tp1_exit (2026-08-30 — the SL/TP
            # enable toggle, see immediate-trade route).
            "sl_enabled":          self.profile.get("max_loss_pct", 0) < 1.0 or self._sl_stock is not None,
            # Chart stop set by stock price (None when the stop is a premium).
            "sl_stock_price":      self._sl_stock,
            "tp_enabled":          not self._disable_tp1_exit,
            # Current runner/cascade CONFIGURATION for this open trade — lets
            # a client (EditExitsModal) pre-select the toggle to what's
            # actually in effect right now, not just the profile default.
            "runner_mode":         self._runner_mode,
            "runner_hold_eod":     self._runner_hold_eod,
            # Automatic structure-hold (0.8.18): config, live state, and
            # the full TP2 decision record for judging the rule later.
            "runner_structure_hold": {
                "enabled":  self._structure_hold_enabled,
                "active":   self._structure_hold_active,
                "floor":    (round(self._structure_hold_floor, 4)
                             if self._structure_hold_floor is not None else None),
                "decision": self._structure_hold_decision,
                "clock": {
                    "tp1": round(self.tp1, 4),
                    "started_at": (self._tp1_clock_start.isoformat()
                                   if self._tp1_clock_start else None),
                    "minutes": self._clock_minutes,
                    "vwap_wrong_closes": self._vwap_closes_view(),
                    "closes_needed": RUNNER_VWAP_CLOSES_NEEDED,
                },
                "original_stop": self._runner_sl_level(),
                "original_stop_grace_started_at": (
                    self._runner_sl_grace_start.isoformat()
                    if self._runner_sl_grace_start else None),
            },
            "runner_floor_pct":    self._runner_floor_pct,
            "runner_exit":         self._runner_exit.to_dict() if self._runner_exit else None,
            "cascade_enabled":     self._cascade_enabled,
            "cascade_peak":        round(self._cascade_peak, 4) if self._cascade_peak is not None else None,
            "cascade_trigger":     (round(self.cascade_trigger_level(), 4)
                                    if self._cascade_peak is not None else None),
            "cascade_candidate":   ({"trigger_at": self._cascade_candidate["trigger_at"].isoformat(),
                                     "deadline":   self._cascade_candidate["deadline"].isoformat(),
                                     "against":    self._cascade_candidate["against"]}
                                    if self._cascade_candidate else None),
            "tp1_confirm_ticks":   self._tp1_ticks,
            "sl_confirm_ticks":    self._sl_ticks,
            "sl_grace_active":       self._sl_grace_active,
            "sl_grace_down_bars":    self._sl_grace_down_bars,
            "sl_grace_deadline":     sl_grace_deadline,
            "sl_recovery_deadline":  sl_recovery_deadline,
            # Stop-type CONFIGURATION (not just runtime grace state) — lets a
            # client (e.g. EditExitsModal) know which tab to pre-select.
            "sl_grace_enabled":      self._sl_grace_enabled,
            "sl_grace_minutes":      (self._sl_grace_seconds // 60) if self._sl_grace_enabled else None,
            # Absolute worst-case floor price (None if this trade's profile
            # never defined one) and whether it's currently armed — see
            # __init__/apply_overrides. Lets the client show "floor $X.XX"
            # on the SL-grace countdown and drive the Advanced on/off toggle.
            "sl_outer_floor":        round(self._sl_outer_floor, 4) if self._sl_outer_floor is not None else None,
            "sl_floor_enabled":      self._sl_floor_enabled,
            "sl_floor_custom":       self._sl_floor_custom,
            # Post-TP1 breakeven grace — configuration + live countdown.
            "be_grace_seconds":      self._be_grace_seconds,
            "be_grace_active":       self._be_grace_start is not None,
            "be_grace_deadline":     (
                (self._be_grace_start + timedelta(seconds=self._be_grace_seconds)).isoformat()
                if self._be_grace_start else None
            ),
            "be_guard":              round(self._be_guard, 4) if self._be_guard is not None else None,
            # "Advanced" per-level qty overrides — null means "profile default".
            "sl_qty":                self._sl_qty_override,
            "tp1_qty":               self._tp1_qty_override,
            "tp2_qty":               self._tp2_qty_override,
            "sl_override_consumed":  self._sl_override_consumed,
            # Time stop — config + live deadline (None once disarmed / after TP1).
            "time_stop_minutes":     self._time_stop_minutes or None,
            "time_stop_target":      round(self._time_stop_target(), 4) if self._time_stop_minutes else None,
            "time_stop_deadline":    (
                (self.entry_time + timedelta(minutes=self._time_stop_minutes)).isoformat()
                if self._time_stop_armed() else None
            ),
            "time_stop_progress_met": self.time_stop_progress_met,
            "peak_premium":          round(self._peak_premium, 4),
            # One rung list (engine TP1/TP2 + chart/Edit lines), premium order —
            # the chart lines, the Edit card rows and the strip summary all
            # read this, so they can't drift apart (spec 2026-11-10 §4.6).
            "tp_rungs":              self.rungs_public(),
            "tp_ladder":             self.ladder(),
            "tp1_replaced":          self._tp1_replaced,
        }