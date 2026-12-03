# Confirmation-mode user-confirm + no-timeout wait (0.8.08) — spec / design note

**Date:** 2026-12-03
**Branch:** `0.8.08-confirmation-user-confirm` (off Master `6b35a9f`)
**Kareem's requirement (verbatim, Dec 2, 12:49 PM ET):** "ok, thats fine and how the system should work but if you look now, the price is shooting up. It should still be a Wait for Confirmation (by the user) and the auto entry should respect the +10 composite logic. Also, remove the time out when awaiting confirmation. It should await confirmation until the price rejects and goes back into ORB range. dont wait for claude, make this update now and open a PR for it"

## Evidence (Dec 2, 2026, verified from live logs)

- SPY RIDER CALL 741C entered 09:52 ET @ +7 STRONG (NORMAL mode, first trade, account $0) → hard stop −$244.
- MUSE PUT 736P entered 10:41 → hard stop −$99.
- Account day P&L hit −$343 → CONFIRMATION mode (soft cap −$250, hard cap −$400; PR #126).
- Later CALL breakouts at 11:11 (+6) and 12:27 (+7) were BLOCKED: "Entry blocked — technicals gate [composite] +7/14: composite +7/14 STRONG — confirmation mode needs ≥+10 + 10 closes beyond the level (hold not met)." No way for the user to approve them.

## Change 1 — confirmation mode pauses for the user instead of blocking

`api/services/entry_check_service.py`, `evaluate_gate` (~1156–1225):

| Composite in confirmation mode | Before | After (0.8.08) |
|---|---|---|
| STRONG (+6..+9), below +10 | blocked outright | `passed=True, needs_confirm=True` — pause |
| ≥ +10, 10-close hold not met | blocked outright | `passed=True, needs_confirm=True` — pause |
| ≥ +10 + hold met | enter | enter (unchanged) |
| +5 or below | blocked outright | blocked outright (unchanged — no prompt for a weak setup) |
| No bar data at all | fail closed | fail closed (unchanged — the hold can't be judged) |

The hold gates auto-entry, not the pause: the pending re-check auto-enters once the hold completes. Effect: `_check_technicals_gate` returns `(True, True, gate)` for a confirmation-mode STRONG-below-10, so `_enter_trade` proceeds through contract selection and, at the tail, calls `_pause_for_confirmation(..., require_confirm=True, ...)` instead of starting a gate watch and blocking. No gate watch is started — the pending confirmation IS the wait state.

`_enter_trade` confirmation-mode re-check (~1405): now propagates `needs_confirm` — a STRONG-below-10 that reaches the re-check (disabled gate, or a watch that confirmed before the soft cap) pauses instead of entering directly.

## Change 2 — auto-entry respects +10

Mostly automatic via Change 1. `_recheck_pending_confirmation` (`gate_watch.py`) calls `_check_technicals_gate`, which in confirmation mode forces composite + `min_composite=10` + `min_hold_bars=10`:

- At +7: `ok=True` but `needs_confirm=True` → `strong=False` → streak resets, no auto-enter.
- At +10 + 10 closes: `ok=True`, `needs_confirm=False`, tier STRONG → `strong=True` → after `AUTO_ENTER_STRONG_CLOSES = 2` consecutive closes, `_auto_enter_pending()` fires. The 2-close streak is kept (guards against a single reversing bar); the 10-close hold is already inside the gate's `passed`.

One fix inside the worker: the `strong` computation used the strategy's configured `mode` (`mode == "composite"`), but `_check_technicals_gate` forces composite mode in confirmation mode — so a daily-mode strategy would wrongly never auto-enter. Now uses `gate.get("mode") == "composite"` (the mode actually evaluated). Same change in `_recheck_gate_watch` for consistency. In normal mode the gate's mode equals the configured mode, so behavior is unchanged.

`_pause_for_confirmation` sets `_auto_enter=True` when `require_confirm=True`, and `_enter_trade` passes `require_confirm=gate_needs_confirm and not self.confirm_entry`. So when `confirm_entry` is off (the normal case), the confirmation-mode wait auto-enters at +10. When the user has `confirm_entry=True` (opt-in approve-everything), auto-enter stays off — correct, don't override their opt-in.

## Change 3 — no timer expiry

The MODERATE confirm-first and the new confirmation-mode path share the `_pending_confirmation` mechanism, so removing the TTL from it covers both — matching Kareem's general wording. This also removes the 5-min TTL from `confirm_entry` opt-in and ticker-conflict pauses. The user Skip path is unchanged (explicit skip still kills the wait immediately, no re-arm).

- `_pause_for_confirmation` (`orb_engine.py` ~2344): `expires_at` is now the far-future sentinel `PENDING_CONFIRMATION_NO_EXPIRY = datetime(2999, 1, 1, tzinfo=ET)` instead of `now + 5 min`. **Why a sentinel, not NULL:** `orb_pending_confirmations.expires_at` is `timestamptz NOT NULL` (migration `20260707_confirm_entry.sql`). A NULL + migration would fail closed (insert fails → require_confirm pauses skip the entry) if the migration isn't applied before deploy, and the repo already has an unapplied migration (PR #124's `auto_enter`). The sentinel keeps the insert and the bulk-expire sweep working unchanged while never firing. A follow-up migration could drop the NOT NULL if desired — not required.
- New helper `_pending_expired(pc)` returns False for missing/None expires_at or the sentinel; used by `approve_pending_entry` and `_auto_enter_pending`.
- **Rejection end condition:** `_on_bar_pending_confirmation` (`gate_watch.py`, runs each 1-min close) now checks rejection FIRST, before the `_auto_enter` early exit — so it applies to EVERY pause type (auto-enter, opt-in, conflict): CALL close < ORH / PUT close > ORL resolves the pending as EXPIRED with the gate-watch wording ("price closed back below the ORB high $X" / "price closed back above the ORB low $X"), no re-arm. Shared helper `_pending_rejection_reason` is also re-checked under the lock in `_recheck_pending_confirmation` in case price moved between hook and worker.
- `expire_pending_if_stale` is repurposed as an **EOD/session-end safety net only**: expires a still-open pending confirmation if the current time is past the 4:00 PM ET close or the pending was created on a prior day. The EOD/breakout-window remain outer session bounds (session rules, not a timeout).
- **Removed:** `_rearm_gate_watch` + the `EXPIRED_REARMED` path (only used by the TTL sweep; with no TTL there's no expiry to re-arm from). `_resolve_pending` always resets the auto-enter streak now.
- `notify_confirm_entry` (`notifier.py`): `expires_in_min: Optional[int] = None`; the "expires in X min" phrase is omitted from both body branches when None.

## What did NOT change

- Normal-mode STRONG (+6) auto-enter.
- Soft cap (−$250) / hard cap (−$400, halt).
- Contract selection; MUSE (no composite gate — its confirmation bar is enforced in `_muse_on_bar`, and `_enter_trade`'s confirmation-mode re-check already skips MUSE).

## Known leftover (not in this PR)

- The `auto_enter` branch in `_recheck_gate_watch` (2-close STRONG confirmation for re-armed watches) is now unreachable for freshly-created watches — no watch is created with `auto_enter=True` anymore. It survives only for gate-watch rows restored from before the deploy that carry `auto_enter=True`. The R4/R5 watch-path tests still exercise it via a directly-started watch with the flag set. Removing the branch is a cleanup for a later PR, not this one.

## Tests

- New file `api/tests/test_confirmation_user_confirm.py` — 14 tests: confirmation-mode +7 pauses (gate path + disabled-gate re-check path), auto-enter at +10 with hold, +7 re-check does not auto-enter, rejection ends the wait (bar hook + worker re-check), no timer expiry (10 min past old TTL), session-end sweep expiry, user skip, normal-mode +6 enters directly, +5 still blocked, opt-in `confirm_entry` never auto-enters, notifier omits/keeps the expiry phrase.
- `api/tests/test_confirm_expiry_auto_enter.py` — 29 tests (was 36): re-arm-only tests deleted (7); expiry tests rewritten to assert the new behavior (pending persists past the old TTL); watch-path tests now build their watch directly via `_start_gate_watch` instead of via an expired confirmation.
- `api/tests/test_account_daily_loss_caps.py` — 16 tests (unchanged count): +7 now passes with needs_confirm; 9 closes / broken hold now pass with needs_confirm, no-data still fails closed; disabled-gate block test now uses a below-STRONG (+5) mock.
- **Full suite: 548 passed** (529 at PR open + 19 new CodeRabbit-fix tests; see the CodeRabbit fixes section below).

## CodeRabbit fixes (PR #129 review, 2026-12-03)

Four Major threads, all addressed in the follow-up commits on this branch. No change to the +10 auto-enter threshold, the caps, contract selection, or MUSE's entry logic beyond T1.

- **T1 — reversal confirmations use the VWAP-cross rule** (`gate_watch.py`, `_pending_rejection_reason`): the ORB-range rejection applied to every pause type, so a valid MUSE PUT below VWAP but above ORL (e.g. VWAP=766, ORL=758, price=765) expired on an unchanged close. Reversal setups (`MUSE_REVERSAL`, `REVERSAL` — identified by the engine's profile family; the pending row carries no setup flag, and the `muse_internal` gate snapshot identifies MUSE only) now invalidate on a close back across session VWAP — the bleed-cut rule — not the ORL. No VWAP available means no rejection (fail open, keep waiting). Breakout setups keep the ORB rule.
- **T2 — session bounds gate approval and auto-enter** (`orb_engine.py`, `_pending_session_bounds_reason`): with the TTL gone, an opt-in confirmation created at 09:59 could be approved at 10:40, past the 10:30 breakout deadline — the 2999 sentinel passes `_pending_expired`. New helper checks, before both manual approval and auto-enter: session skipped, created on a prior session, past 16:00 ET, and past the breakout window (ORB close + profile `breakout_time_limit_min`, the same window that bounds a fresh signal in `_process_tick`; `bypass_breakout_window` strategies skip the deadline check, as before). Out-of-bounds resolves EXPIRED (a passed window never re-opens, unlike a ticker conflict, which still leaves the row open). The re-check worker is covered via `_auto_enter_pending`.
- **T3 — stale confirmations no longer survive overnight** (`strategy_routes.py` sweep + `trade_logger.py` bulk expiry): the sweep returned before any cleanup when `is_market_hours()` was false, and the bulk expiry compared only `expires_at` (2999 sentinel — never matches), so a confirmation open at the close stayed PENDING overnight and `GET /pending-confirmations` kept listing it; an engine-less row never expired at all. Fix: (a) the sweep now runs the session-end cleanup (live-engine `expire_pending_if_stale` + bulk expiry) even outside market hours — the pg_cron pings every minute around the clock, so the first post-close sweep expires the day's rows; gate watches still ride the market-hours path only. (b) The bulk pass now also expires PENDING rows whose session has passed: created before today's 16:00 ET once the close has passed, else before today's 00:00 ET (prior-day rows only — a same-day row is never touched during market hours). Legacy `expires_at`-based expiry is kept for pre-0.8.08 rows.
- **T4 — no-timer tests pin the clock** (`test_confirmation_user_confirm.py`, `test_confirm_expiry_auto_enter.py`): the two no-timer tests (plus the opt-in variant) read the wall clock, so they failed whenever the suite ran after 4:00 PM ET (`expire_pending_if_stale` treats ≥16:00 as session end). `expire_pending_if_stale` now takes an optional `now` (clock-injection seam; the sweep passes nothing), and the tests pin `now` to a 10:30 AM ET instant with `created_at` 10 minutes earlier. Session-end behavior stays covered by the prior-day test plus a new same-day after-16:00 test.
- Clock injection is used consistently for testability: `expire_pending_if_stale(now=None)`, `_pending_session_bounds_reason(pc, now=None)`, `approve_pending_entry(..., now=None)`, `_auto_enter_pending(now=None)`, `expire_stale_pending_confirmations(now=None)` — all optional, production callers pass nothing.
- **Tests added (19):** T1 — 6 in `test_confirmation_user_confirm.py` (MUSE PUT survives below VWAP/above ORL, expires on VWAP cross, CALL mirrors, no-VWAP fails open, TREND_RIDER PUT control). T2 — 7 (approve after window rejected / within window ok / after session end / prior-day / session skipped / bypass ignores deadline / auto-enter after window resolves EXPIRED). T3 — 5 in new `api/tests/test_pending_confirmation_sweep.py` (bulk cutoff before/after close, both passes counted, sweep runs cleanup outside hours, gate watches only in hours). T4 — 1 new same-day after-close session-end test; 3 existing no-timer tests re-pinned.

## Decision log (for Claude's cross-reference)

- Sentinel over NULL: fail-closed risk if a migration isn't applied before deploy; repo already has one unapplied migration (PR #124 `auto_enter`).
- Rejection check runs before the `_auto_enter` early exit so opt-in/conflict pauses also end on rejection — with no timer, rejection is the only price-based end condition.
- 2-close STRONG streak kept for auto-enter; the 10-close hold is already inside the gate's `passed`.
- `gate.get("mode")` over configured `mode` in the worker's `strong` computation: the gate is the authority for what was actually evaluated.
