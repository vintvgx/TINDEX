"""
Gate block → wait-and-monitor (TODO 073d0d9f).

When the technicals gate blocks a breakout entry, the engine keeps a PENDING
WATCH instead of discarding the signal: the gate is re-evaluated on each
1-min bar close and, the first time it passes, the normal entry path runs
(contract selection, confirm-first, every risk guard). 2026-10-26 SPY: the
gate blocked at 2/4 (daily trend + RSI lag intraday momentum) and a block
that never re-checks turned a delayed entry into a missed one.

Opt-in per gate — technicals_gate.watch. A gate saved before this existed has
no `watch` key and behaves exactly as before (constraint c8fc1694).

Two kinds (orb_gate_watches.kind):
  breakout — TREND_RIDER/BREAK profiles; rules below.
  reversal — REVERSAL profiles (2026-10-27): a reversal the gate (VWAP)
             blocked. Re-checked on OrbService's per-bar scorer status
             (hub.publish_reversal_status — bars reach engines before the
             scorer runs). Enters only when the gate passes AND the scorer's
             own fire condition (score ≥ threshold, boundary penetration —
             reversal_signals / OrbService._score_reversal, cooldown aside)
             still holds: VWAP alone never enters. Ends at the earliest of
             REVERSAL_WATCH_MAX_MIN, the scorer episode ending (re-break of
             the ORB level / new breakout), price closing further from VWAP
             than at the block, the breakout window, EOD − buffer, a position,
             or an opposite-side block. Not restored after a restart (the
             scorer's state is in memory).

One live watch per engine. A breakout watch ends at the earliest of:
  - a bar closing back through the trigger level (below ORH for a CALL,
    above ORL for a PUT)
  - GATE_WATCH_MAX_MIN after the block
  - the breakout window (profile breakout_time_limit_min), unless the
    strategy bypasses it — the same window that bounds a fresh signal
  - EOD close minus the profile's eod_buffer_minutes
  - a position opening, the session being skipped/reset, or a block on the
    opposite side replacing it
Persisted to orb_gate_watches; calculate_orb restores a live one after a
restart, and the minute sweep expires any whose deadline passed with no bars.
"""

import concurrent.futures
import logging
import uuid as _uuid
from datetime import datetime, timedelta
from typing import Optional

import pytz

from services.strategy import account_risk

logger = logging.getLogger(__name__)
ET = pytz.timezone("America/New_York")

GATE_WATCH_MAX_MIN = 120
REVERSAL_WATCH_MAX_MIN = 30   # reversal setups go stale fast

# Confirm-first auto-enter (2026-11-12): after a MODERATE entry pauses for
# confirmation, a STRONG gate auto-enters without waiting on the user — but
# only once the move is confirmed by this many consecutive STRONG closes with
# price beyond the breakout level, so a single STRONG print from a reversing
# bar can never enter on its own.
AUTO_ENTER_STRONG_CLOSES = 2

# Re-checks run off the hub's bar thread — a cold-cache gate evaluation can
# take seconds and must never stall bar delivery or exit evaluation.
_WATCH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="gate-watch")


def gate_score_label(gate: dict) -> str:
    """'2/4' for the factor gate, '+3/14' for the composite score."""
    if gate.get("mode") == "composite":
        return f"{int(gate.get('matched') or 0):+d}/{gate.get('total')}"
    return f"{gate.get('matched')}/{gate.get('total')}"


def gate_failed_factors(gate: dict) -> list[str]:
    if gate.get("mode") == "composite":
        tier = ((gate.get("composite") or {}).get("tier") or "").replace("_", " ")
        return [f"score {gate_score_label(gate)} {tier}".strip()]
    return [r["key"] for r in gate.get("results") or [] if not r.get("ok") and not r.get("skipped")]


class GateWatchMixin:
    """Mixed into ORBEngine. State: self._gate_watch (dict | None) and
    self._gate_watch_inflight, both reset in _reset_session_state. Every
    method that touches the watch expects the caller to hold _tick_lock,
    except on_bar's entry point, the worker, and the sweep, which take it."""

    # ── eligibility / deadline ────────────────────────────────────────────────

    def _gate_watch_eligible(self, gate_cfg: dict) -> bool:
        return bool(gate_cfg.get("watch"))

    def _watch_kind(self) -> str:
        return "reversal" if self.profile_key == "REVERSAL" else "breakout"

    def _gate_watch_deadline(self, now: datetime, kind: str = "breakout") -> tuple[datetime, str]:
        from services.strategy.orb_engine import EOD_CLOSE_TIMES, ORB_WINDOW_MINUTES

        if kind == "reversal":
            options = [(now + timedelta(minutes=REVERSAL_WATCH_MAX_MIN),
                        f"{REVERSAL_WATCH_MAX_MIN} min without confirmation")]
        else:
            options = [(now + timedelta(minutes=GATE_WATCH_MAX_MIN),
                        f"{GATE_WATCH_MAX_MIN // 60}h without confirmation")]
        eod_h, eod_m = (int(x) for x in EOD_CLOSE_TIMES.get(self.ticker, "15:58").split(":"))
        eod = now.replace(hour=eod_h, minute=eod_m, second=0, microsecond=0)
        options.append((eod - timedelta(minutes=self.profile.get("eod_buffer_minutes") or 0),
                        "end of day"))
        if not self.bypass_breakout_window:
            total_min = 9 * 60 + 30 + ORB_WINDOW_MINUTES
            orb_close = now.replace(hour=total_min // 60, minute=total_min % 60, second=0, microsecond=0)
            options.append((orb_close + timedelta(minutes=self.profile.get("breakout_time_limit_min", 45)),
                            "breakout window closed"))
        return min(options, key=lambda o: o[0])

    def _gate_watch_end_reason(self, price: Optional[float], now: datetime) -> Optional[str]:
        w = self._gate_watch
        if self.trade_taken:
            return "a position opened"
        if now >= w["expires_at"]:
            return w["expiry_reason"]
        if w.get("kind") == "reversal":
            return self._reversal_away_from_vwap(w, price)
        level = w.get("level")
        if price is not None and level:
            if w["direction"] == "CALL" and price < level:
                return f"price closed back below the ORB high ${level:.2f}"
            if w["direction"] == "PUT" and price > level:
                return f"price closed back above the ORB low ${level:.2f}"
        return None

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def _start_gate_watch(self, direction: str, trigger_price: float, gate: dict, mode: str,
                          expires_at=None, expiry_reason: str | None = None,
                          silent: bool = False) -> bool:
        """Called from _enter_trade when the gate blocks a watch-eligible
        signal. Returns False when no watch could start (deadline already
        passed) — the caller then sends the plain "blocked" push.

        expires_at/expiry_reason override the fresh deadline (the expiry
        re-arm preserves the original watch's deadline); silent skips the
        "watching" push and debug line (the re-arm logs its own line).
        """
        now = datetime.now(ET)
        kind = self._watch_kind()
        score = gate_score_label(gate)
        failed = gate_failed_factors(gate)
        w = self._gate_watch

        if w and w["direction"] == direction:
            # A fresh signal on the same side while watching: keep the original
            # deadline (it's measured from the first block), refresh the rest.
            w.update(trigger_price=trigger_price, score=score, failed=failed, summary=gate["summary"])
            self._persist_gate_watch(w, {"trigger_price": trigger_price, "failed_factors": failed,
                                         "summary": gate["summary"]})
            self.debug.emit("INFO", f"Gate still {score} on a new {direction} signal — "
                                    f"watch continues until {w['expires_at']:%H:%M} ET")
            return True

        if expires_at is None or expiry_reason is None:
            expires_at, expiry_reason = self._gate_watch_deadline(now, kind)
        if expires_at <= now:
            return False
        if w:
            self._end_gate_watch("cancelled", f"replaced by a {direction} block")

        level = self.orh if direction == "CALL" else self.orl
        w = {
            "id": str(_uuid.uuid4()), "strategy_id": self.strategy_id, "ticker": self.ticker,
            "kind": kind, "direction": direction, "trigger_price": trigger_price, "level": level,
            "mode": mode, "score": score, "failed": failed, "summary": gate["summary"],
            "created_at": now, "expires_at": expires_at, "expiry_reason": expiry_reason, "checks": 0,
            "trigger": True if kind == "reversal" else None,
        }
        if kind == "reversal":
            vwap = self._live_session_vwap()
            w["vwap_gap"] = self._vwap_gap(direction, trigger_price, vwap)
        row = {
            "id": w["id"], "strategy_id": self.strategy_id, "ticker": self.ticker,
            "direction": direction, "trigger_price": trigger_price, "level": level,
            "gate_mode": mode, "failed_factors": failed, "summary": gate["summary"],
            "expires_at": expires_at.isoformat(), "expiry_reason": expiry_reason,
        }
        if kind == "reversal":
            row["kind"] = "reversal"   # breakout rows rely on the column default
        try:
            self.logger.create_gate_watch(row)
        except Exception:
            # In-memory watch still runs; only restart-survival is lost.
            logger.error("[GateWatch] persist failed for %s %s", self.ticker, direction, exc_info=True)
        self._gate_watch = w
        if not silent:
            self.debug.emit("WARN", f"Entry blocked — technicals gate [{mode}] {score}: {gate['summary']} "
                                    f"— watching{' reversal' if kind == 'reversal' else ''}, re-checking "
                                    f"each 1-min close until {expires_at:%H:%M} ET ({expiry_reason})")
            self.notifier.notify_gate_watch_started(
                self.ticker, self.strategy_name or self.profile_key, direction, gate["summary"], expires_at,
                kind=kind)
        return True

    @staticmethod
    def _vwap_gap(direction: str, price: Optional[float], vwap: Optional[float]) -> Optional[float]:
        """How far price sits on the WRONG side of VWAP for `direction`
        (positive = wrong side; ≤ 0 = aligned). None without both inputs."""
        if price is None or vwap is None:
            return None
        return (vwap - price) if direction == "CALL" else (price - vwap)

    def _reversal_away_from_vwap(self, w: dict, price: Optional[float]) -> Optional[str]:
        start = w.get("vwap_gap")
        if price is None or start is None or start <= 0:
            return None
        gap = self._vwap_gap(w["direction"], price, self._live_session_vwap())
        if gap is not None and gap > start:
            return "price moved away from VWAP instead of toward it"
        return None

    def _end_gate_watch(self, status: str, reason: str, notify: bool = True) -> None:
        w = getattr(self, "_gate_watch", None)
        if not w:
            return
        self._gate_watch = None
        # A setup ending resets the STRONG-close streak so a stale count can
        # never fast-track the next setup's auto-enter.
        self._reset_auto_enter_streak()
        self._persist_gate_watch(w, {"status": status, "reason": reason,
                                     "resolved_at": datetime.now(ET).isoformat()})
        if status != "confirmed":
            self.debug.emit("WARN", f"Gate watch {status} — {w['ticker']} {w['direction']}: {reason}")
            if notify:
                self.notifier.notify_gate_watch_ended(
                    w["ticker"], self.strategy_name or self.profile_key, w["direction"], reason,
                    kind=w.get("kind", "breakout"))

    def _persist_gate_watch(self, w: dict, patch: dict) -> None:
        try:
            self.logger.update_gate_watch(w["id"], patch)
        except Exception:
            logger.error("[GateWatch] update failed for %s", w.get("id"), exc_info=True)

    # ── re-check on each bar ──────────────────────────────────────────────────

    def _on_bar_gate_watch(self, close: float) -> None:
        """on_bar hook (hub thread). Cheap end-condition check under the lock,
        then the gate re-evaluation goes to the worker pool."""
        w = getattr(self, "_gate_watch", None)
        if not w or w.get("kind") == "reversal":
            return  # a reversal watch re-checks on the scorer's status instead
        with self._tick_lock:
            w = self._gate_watch
            if not w:
                return
            reason = self._gate_watch_end_reason(close, datetime.now(ET))
            if reason:
                self._end_gate_watch("expired", reason)
                return
            # Every close the hook processes advances the generation — a
            # worker still evaluating an older close is stale after this.
            self._gate_watch_generation += 1
            generation = self._gate_watch_generation
            # A pending confirmation owns this close: the watch stands down
            # and the pending path evaluates it — no streak reset here, the
            # pending worker advances (or resets) the shared streak.
            if self._pending_confirmation is not None:
                return
            # Paused / halted: this close was never evaluated — an unchecked
            # close breaks the 2-consecutive-STRONG requirement.
            if (not self.config.get("active", True) or self._session_halted
                    or account_risk.after_loss_latched(self.paper)):
                self._reset_auto_enter_streak()
                return
            if self._gate_watch_inflight:
                # R4: this close was never evaluated — an unchecked close
                # breaks the 2-consecutive-STRONG requirement.
                self._reset_auto_enter_streak()
                return
            self._gate_watch_inflight = True
            watch_id = w["id"]
        try:
            _WATCH_EXECUTOR.submit(self._recheck_gate_watch, watch_id, close, None, generation)
        except Exception:
            self._gate_watch_inflight = False
            raise

    def _on_bar_pending_confirmation(self, close: float) -> None:
        """on_bar hook (hub thread). While a confirmation is pending, each
        1-min close is checked: if the price rejected back into ORB range
        the wait ends (EXPIRED, no re-arm) — the setup is dead. Otherwise,
        for an auto-enter-eligible pause, re-check the composite: a gate
        at the full bar auto-enters once the move confirms (0.8.08: no
        timer expiry; the wait ends only on user action, price rejection,
        or session end)."""
        pc = getattr(self, "_pending_confirmation", None)
        if not pc:
            return
        with self._tick_lock:
            pc = self._pending_confirmation
            if not pc:
                return
            # Price rejected back into ORB range — the setup is dead.
            # Applies to every pause type (auto-enter, opt-in, conflict):
            # with no timer expiry, rejection is the only price-based
            # end condition. Same wording as the gate-watch expiry.
            reason = self._pending_rejection_reason(pc["direction"], close)
            if reason:
                self.debug.emit("INFO",
                    f"Confirmation expired — {reason} — {pc['direction']} {pc['contract_symbol']}")
                self._resolve_pending("EXPIRED")
                return
            if not pc.get("_auto_enter"):
                return
            # Every close the hook processes advances the generation — a
            # worker still evaluating an older close is stale after this.
            self._pending_recheck_generation += 1
            generation = self._pending_recheck_generation
            if self._pending_recheck_inflight:
                # R4: this close was never evaluated — an unchecked close
                # breaks the 2-consecutive-STRONG requirement.
                self._reset_auto_enter_streak()
                return
            if account_risk.after_loss_latched(self.paper):
                # The latch never re-opens this session: expire the
                # confirmation now rather than leave it PENDING with its
                # preview subscription running (PR #141 review).
                self._expire_pending_for_after_loss()
                self._reset_auto_enter_streak()
                return
            if (not self.config.get("active", True)
                    or self._session_halted or self.trade_taken):
                # Paused / halted / filled: this close was never evaluated —
                # an unchecked close breaks the 2-consecutive-STRONG rule.
                self._reset_auto_enter_streak()
                return
            self._pending_recheck_inflight = True
        try:
            _WATCH_EXECUTOR.submit(self._recheck_pending_confirmation, close, generation)
        except Exception:
            self._pending_recheck_inflight = False
            raise

    def _pending_rejection_reason(self, direction: str, close: float) -> Optional[str]:
        """The rejection wording when a 1-min close invalidates a pending
        confirmation, else None. Shared by the per-bar hook and the re-check
        worker so both end the wait on the same condition (0.8.08).

        Setup-specific (CodeRabbit PR #129 T1): reversal setups
        (MUSE_REVERSAL, REVERSAL) invalidate on a close back across
        session VWAP — the bleed-cut rule — not on the ORB level. A valid
        MUSE PUT sits below VWAP but above ORL, so the ORB rule would
        expire it on an unchanged close. Breakout setups keep the
        ORB-range rule. No VWAP available (None) means no rejection —
        fail open and keep waiting. The setup is identified by the
        engine's profile family: the pending confirmation itself carries
        no setup flag, and the MUSE gate snapshot ("muse_internal")
        identifies MUSE only, not the plain REVERSAL profile."""
        if self.profile_key in ("MUSE_REVERSAL", "REVERSAL"):
            vwap = self._live_session_vwap()
            if vwap is not None:
                if direction == "PUT" and close > vwap:
                    return f"price closed back above session VWAP ${vwap:.2f}"
                if direction == "CALL" and close < vwap:
                    return f"price closed back below session VWAP ${vwap:.2f}"
            return None
        if direction == "CALL":
            level = self.orh
            if level is not None and close < level:
                return f"price closed back below the ORB high ${level:.2f}"
        else:
            level = self.orl
            if level is not None and close > level:
                return f"price closed back above the ORB low ${level:.2f}"
        return None

    def _recheck_pending_confirmation(self, close: float, generation: Optional[int] = None) -> None:
        """Worker: re-evaluate the gate for a pending MODERATE confirmation.
        A STRONG print with price beyond the breakout level advances the
        2-close confirmation; reaching it auto-enters without user input."""
        try:
            pc = self._pending_confirmation
            if not pc or not pc.get("_auto_enter"):
                return
            # R3: the confirmation this evaluation belongs to — a Skip + new
            # signal while it runs must not let the old result enter the new
            # setup, so the id is checked again under the lock below.
            pc_id = pc.get("id")
            direction = pc["direction"]
            gate_cfg = self.config.get("technicals_gate") or {}
            mode = self._gate_mode(gate_cfg)
            # R1: evaluate the gate at the current close, not the trigger
            # price — a STRONG verdict must describe this bar.
            ok, needs_confirm, gate = self._check_technicals_gate(
                direction, close, gate_cfg.get("required") or [], mode=mode, quiet=True)
            with self._tick_lock:
                pc = self._pending_confirmation
                if not pc or not pc.get("_auto_enter") or pc.get("id") != pc_id:
                    return  # replaced or skipped while evaluating — discard
                # R2: re-check the entry guards — the strategy may have been
                # paused, halted, or filled while the evaluation was running.
                if account_risk.after_loss_latched(self.paper):
                    self._expire_pending_for_after_loss()
                    return
                if (not self.config.get("active", True)
                        or self._session_halted or self.trade_taken):
                    return
                # A newer bar close arrived while this evaluation was running
                # — this result is stale: the newer bar's hook already reset
                # the streak, and only the newer bar's evaluation may count.
                if generation is not None and generation != self._pending_recheck_generation:
                    return
                # Rejection re-check (0.8.08): the price may have moved
                # back into ORB range between the hook and this worker —
                # if so the setup is dead, resolve EXPIRED (no re-arm)
                # instead of evaluating the gate.
                reason = self._pending_rejection_reason(direction, close)
                if reason:
                    self.debug.emit("INFO",
                        f"Confirmation expired — {reason} — {direction} {pc['contract_symbol']}")
                    self._resolve_pending("EXPIRED")
                    return
                if gate is None:
                    # R4: an unevaluated close breaks the streak — a STRONG
                    # print on either side of it is not 2 consecutive closes.
                    self._reset_auto_enter_streak()
                    return  # data hiccup — try again on the next bar
                # R5: tier is the authority — only a composite STRONG verdict
                # counts. (ok and not needs_confirm alone would also pass a
                # daily/binary-mode gate, which has no tier at all.) The
                # gate's own mode is the authority for what was evaluated:
                # in confirmation mode _check_technicals_gate forces
                # composite even when the strategy configured daily, so the
                # configured mode would wrongly block auto-enter (0.8.08).
                tier = ((gate.get("composite") or {}).get("tier") or "")
                strong = (bool(ok and not needs_confirm) and gate.get("mode") == "composite"
                          and tier == "STRONG"
                          and self._beyond_breakout_level(direction, close))
                count = self._auto_enter_streak_count(direction, strong)
                if count >= AUTO_ENTER_STRONG_CLOSES:
                    # R6: record the STRONG gate that authorized the order,
                    # not the MODERATE snapshot the pause was created with.
                    # If the auto-enter is blocked (conflict / expired), the
                    # confirmation stays open — restore the snapshot the
                    # confirm card showed, so a later manual approval records
                    # the original gate, not this STRONG one.
                    previous_snapshot = pc.get("_gate_snapshot")
                    pc["_gate_snapshot"] = gate
                    self.debug.emit("SUCCESS",
                        f"Gate now STRONG {gate_score_label(gate)} while awaiting confirmation — "
                        f"auto-entering {direction} {pc['contract_symbol']} (no user input)")
                    if not self._auto_enter_pending():
                        pc["_gate_snapshot"] = previous_snapshot
        except Exception:
            logger.error("[GateWatch] pending re-check failed for %s", self.ticker, exc_info=True)
        finally:
            self._pending_recheck_inflight = False

    def _on_reversal_status(self, status: dict) -> None:
        """Hub callback (OrbService loop thread), once per scored bar while
        the reversal episode is live, and once when it ends."""
        w = getattr(self, "_gate_watch", None)
        if not w or w.get("kind") != "reversal":
            return
        with self._tick_lock:
            w = self._gate_watch
            if not w or w.get("kind") != "reversal":
                return
            if not status or not status.get("active"):
                self._end_gate_watch("expired", f"reversal setup ended — "
                                                f"{(status or {}).get('reason') or 'scorer reset'}")
                return
            if status.get("direction") and status["direction"] != w["direction"]:
                self._end_gate_watch("expired", f"the scorer is now tracking a {status['direction']} reversal")
                return
            price = status.get("close")
            reason = self._gate_watch_end_reason(price, datetime.now(ET))
            if reason:
                self._end_gate_watch("expired", reason)
                return
            if w.get("trigger") != bool(status.get("trigger")):
                w["trigger"] = bool(status.get("trigger"))
                self.debug.emit("INFO", f"Reversal watch {w['direction']} — reversal trigger "
                                        f"{'present' if w['trigger'] else 'not present'} "
                                        f"(score {status.get('score')}/{status.get('threshold')})")
            # Every status the hook processes advances the generation — a
            # worker still evaluating an older close is stale after this.
            self._gate_watch_generation += 1
            generation = self._gate_watch_generation
            if self._pending_confirmation is not None or price is None:
                return
            if (not self.config.get("active", True) or self._session_halted
                    or account_risk.after_loss_latched(self.paper)):
                # Paused / halted: this close was never evaluated — an
                # unchecked close breaks the 2-consecutive-STRONG rule.
                self._reset_auto_enter_streak()
                return
            if self._gate_watch_inflight:
                # R4: this close was never evaluated — an unchecked close
                # breaks the 2-consecutive-STRONG requirement.
                self._reset_auto_enter_streak()
                return
            self._gate_watch_inflight = True
            watch_id = w["id"]
        try:
            _WATCH_EXECUTOR.submit(self._recheck_gate_watch, watch_id, price, bool(status.get("trigger")), generation)
        except Exception:
            self._gate_watch_inflight = False
            raise

    def _recheck_gate_watch(self, watch_id: str, price: float, trigger: Optional[bool] = None,
                            generation: Optional[int] = None) -> None:
        try:
            w = self._gate_watch
            if not w or w["id"] != watch_id:
                return
            gate_cfg = self.config.get("technicals_gate") or {}
            # R9 (option A): a re-armed watch (auto_enter) stays eligible for
            # rechecks even when technicals_gate.watch is off — auto-enter
            # eligibility never depended on that flag. The gate-enabled check
            # still applies: a disabled gate cancels the watch.
            if not gate_cfg.get("enabled") or not (self._gate_watch_eligible(gate_cfg)
                                                   or (w and w.get("auto_enter"))):
                with self._tick_lock:
                    if self._gate_watch and self._gate_watch["id"] == watch_id:
                        self._end_gate_watch("cancelled", "gate or watch turned off")
                return
            mode = self._gate_mode(gate_cfg)
            ok, needs_confirm, gate = self._check_technicals_gate(
                w["direction"], price, gate_cfg.get("required") or [], mode=mode, quiet=True)

            with self._tick_lock:
                w = self._gate_watch
                if not w or w["id"] != watch_id:
                    return
                # A newer bar close arrived while this evaluation was running
                # — this result is stale: the newer bar's hook already reset
                # the streak, and only the newer bar's evaluation may count
                # (or end the watch, on its own price).
                if generation is not None and generation != self._gate_watch_generation:
                    return
                reason = self._gate_watch_end_reason(price, datetime.now(ET))
                if reason:
                    self._end_gate_watch("expired", reason)
                    return
                if gate is None:
                    # R4: an unevaluated close breaks the streak — a STRONG
                    # print on either side of it is not 2 consecutive closes.
                    self._reset_auto_enter_streak()
                    return  # data hiccup — try again on the next bar
                w["checks"] += 1
                score = gate_score_label(gate)
                if not ok:
                    w["gate_ok"] = False
                    if score != w["score"]:
                        w.update(score=score, failed=gate_failed_factors(gate), summary=gate["summary"])
                        self.debug.emit("INFO", f"Gate watch {w['direction']} — now {score}: {gate['summary']}")
                        self._persist_gate_watch(w, {"failed_factors": w["failed"], "summary": gate["summary"]})
                    if w.get("auto_enter"):
                        # A failed close breaks the STRONG streak.
                        self._reset_auto_enter_streak()
                    return
                if (self._pending_confirmation is not None or not self.config.get("active", True)
                        or self._session_halted
                        or account_risk.after_loss_latched(self.paper)):
                    return
                kind = w.get("kind", "breakout")
                if kind == "reversal" and not trigger:
                    # VWAP aligned without the reversal trigger is a breakdown,
                    # not a reversal — keep watching.
                    if not w.get("gate_ok"):
                        w["gate_ok"] = True
                        self.debug.emit("INFO", f"Reversal watch {w['direction']} — gate passes but the "
                                                f"reversal trigger isn't present; not entering")
                    return
                direction = w["direction"]
                if w.get("auto_enter"):
                    if needs_confirm:
                        # Re-armed watch, still MODERATE: keep watching silently.
                        # No second confirmation prompt — only STRONG enters.
                        if score != w["score"]:
                            w.update(score=score, failed=gate_failed_factors(gate), summary=gate["summary"])
                            self.debug.emit("INFO", f"Gate watch {direction} — still {score} MODERATE, "
                                                  f"watching for STRONG")
                            self._persist_gate_watch(w, {"failed_factors": w["failed"],
                                                        "summary": gate["summary"]})
                        self._reset_auto_enter_streak()
                        return
                    # STRONG — but only enter once the move confirms (2
                    # consecutive STRONG closes with price beyond the level).
                    # R5: tier is the authority — only a composite STRONG
                    # verdict counts, never a daily/binary-mode pass. The
                    # gate's own mode is the authority for what was
                    # evaluated (0.8.08: in confirmation mode the gate is
                    # forced to composite even when the strategy
                    # configured daily).
                    tier = ((gate.get("composite") or {}).get("tier") or "")
                    strong = (gate.get("mode") == "composite" and tier == "STRONG"
                              and self._beyond_breakout_level(direction, price))
                    count = self._auto_enter_streak_count(direction, strong)
                    if count < AUTO_ENTER_STRONG_CLOSES:
                        if count == 1:
                            self.debug.emit("INFO", f"Gate watch {direction} — STRONG {score}, "
                                                  f"confirming ({count}/{AUTO_ENTER_STRONG_CLOSES})")
                        return
                    # 2 sustained STRONG closes — fall through to end + enter.
                self._end_gate_watch("confirmed", f"gate now {score}")
                self.debug.emit("SUCCESS", f"Watch confirmed — {self.ticker} {direction}"
                                           f"{' reversal, VWAP aligned' if kind == 'reversal' else f' gate now {score}'}"
                                           f" @ {price:.2f} — running entry")
                self.notifier.notify_gate_watch_confirmed(
                    self.ticker, self.strategy_name or self.profile_key, direction, score,
                    confirm_first=bool(needs_confirm or self.confirm_entry), kind=kind)
                # The gate just passed — hand its verdict to _enter_trade so it
                # doesn't re-run (and can't loop back into a new watch). The
                # gate dict and the watch deadline ride along so a MODERATE
                # pause can re-arm the watch with the same score and deadline.
                watch_deadline = (w["expires_at"], w["expiry_reason"])
                if kind == "reversal":
                    self._reversal_entry_in_progress = True
                    try:
                        self._enter_trade(direction, price, gate_result=bool(needs_confirm),
                                          gate_snapshot=gate, watch_deadline=watch_deadline)
                    finally:
                        self._reversal_entry_in_progress = False
                else:
                    self._enter_trade(direction, price, gate_result=bool(needs_confirm),
                                      gate_snapshot=gate, watch_deadline=watch_deadline)
        except Exception:
            logger.error("[GateWatch] re-check failed for %s", self.ticker, exc_info=True)
        finally:
            self._gate_watch_inflight = False

    # ── sweep / restart / API ─────────────────────────────────────────────────

    def expire_gate_watch_if_stale(self) -> bool:
        """Minute-sweep hook: ends a watch whose deadline passed with no bar
        to notice it (quiet ticker, dead hub)."""
        if not getattr(self, "_gate_watch", None):
            return False
        with self._tick_lock:
            if not self._gate_watch:
                return False
            reason = self._gate_watch_end_reason(None, datetime.now(ET))
            if reason:
                self._end_gate_watch("expired", reason)
                return True
        return False

    def restore_gate_watch(self) -> None:
        """Called at the end of a successful calculate_orb: pick up a watch
        that was live when the backend restarted. Anything else still marked
        watching for this strategy is closed."""
        if not self.strategy_id:
            return
        try:
            rows = self.logger.list_gate_watches(strategy_id=self.strategy_id, status="watching")
        except Exception:
            logger.error("[GateWatch] restore lookup failed for %s", self.ticker, exc_info=True)
            return
        if not rows:
            return
        now = datetime.now(ET)
        gate_cfg = self.config.get("technicals_gate") or {}
        live = None
        for row in sorted(rows, key=lambda r: r.get("created_at") or "", reverse=True):
            try:
                created = _parse_ts(row["created_at"])
                expires = _parse_ts(row["expires_at"])
            except Exception:
                created = expires = None
            if (live is None and created and expires and created.date() == now.date() and expires > now
                    and (row.get("kind") or "breakout") == "breakout"
                    and gate_cfg.get("enabled") and (self._gate_watch_eligible(gate_cfg)
                                                     or row.get("auto_enter"))):
                live = (row, created, expires)
                continue
            try:
                self.logger.update_gate_watch(row["id"], {"status": "expired", "reason": "not restored after restart",
                                                          "resolved_at": now.isoformat()})
            except Exception:
                pass
        if not live:
            return
        row, created, expires = live
        self._gate_watch = {
            "id": row["id"], "strategy_id": self.strategy_id, "ticker": self.ticker,
            "kind": "breakout", "trigger": None, "direction": row["direction"], "trigger_price": float(row["trigger_price"]),
            "level": self.orh if row["direction"] == "CALL" else self.orl,
            "mode": row.get("gate_mode") or "daily", "score": "?", "failed": row.get("failed_factors") or [],
            "summary": row.get("summary") or "", "created_at": created, "expires_at": expires,
            "expiry_reason": row.get("expiry_reason") or "expired", "checks": 0,
            # R9: a restored re-armed watch keeps its auto_enter eligibility.
            "auto_enter": bool(row.get("auto_enter")),
        }
        self.debug.emit("INFO", f"Gate watch restored after restart — {row['direction']} until "
                                f"{expires:%H:%M} ET")

    def gate_watch_public(self) -> Optional[dict]:
        w = getattr(self, "_gate_watch", None)
        if not w:
            return None
        return {
            "id": w["id"], "strategy_id": w["strategy_id"], "ticker": w["ticker"],
            "kind": w.get("kind", "breakout"), "reversal_trigger": w.get("trigger"),
            "gate_ok": bool(w.get("gate_ok")),
            "direction": w["direction"], "trigger_price": w["trigger_price"], "level": w["level"],
            "mode": w["mode"], "score": w["score"], "failed": w["failed"], "summary": w["summary"],
            "created_at": w["created_at"].isoformat(), "expires_at": w["expires_at"].isoformat(),
            "expiry_reason": w["expiry_reason"], "checks": w["checks"],
        }


def _parse_ts(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = pytz.utc.localize(dt)
    return dt.astimezone(ET)
