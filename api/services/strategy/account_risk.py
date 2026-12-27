"""
Account-level daily loss caps (2026-11-19, 0.8.05).

One day P&L shared by EVERY strategy engine in the same paper/live
account. The per-engine `daily_loss_limit` (profiles.py) stays as a
per-strategy backstop; these caps are the primary control, because the
Nov 18 chop day proved per-strategy limits don't protect the account:
RIDER halted after -$845 but MUSE's fresh $400 limit let a third
trade in, and the day ended -$950.

Modes, from the account's realized day P&L:
  NORMAL        day P&L > -$250 — standard entry rules.
  CONFIRMATION  day P&L <= -$250 — re-entries need much more confluence
                (composite >= +10 + 10 consecutive 1-min closes beyond
                the level; MUSE: normal 3-bar VWAP hold + technicals >= 6).
                Latches for the rest of the day once triggered — a winning
                re-entry does not loosen it.
  HALTED        day P&L <= -$400 — no new entries from any strategy.
                Latches like CONFIRMATION — a profitable exit does not
                release it. Resets at the next session open.

Paper and live are separate books: state is keyed by `paper`, so a
paper halt never blocks a live entry (or vice versa) — the same
isolation rule as `_find_ticker_conflict` (2026-07-30 incident).

After-loss done-for-day (0.8.18, Kareem Dec 23 2026): the first trade
that FULLY closes with net realized P&L < 0 (net across all of that
trade's legs — not per-leg, not day-net) latches the account done for
the session: no new entries from any strategy in that book, no
composite/STRONG exception. Dec 14 backtest on 38 paper trades:
after-loss re-entries were the biggest leak (7 trades, 1W, -$930);
ending the day after a loss would have saved +$899, PF 1.60 -> 2.33,
and a >=+10 exception did not help. A winning or breakeven close never
latches; a trade that banked TP1 and then BE-stops net positive does
not latch. Open positions are unaffected — exits keep managing.

State is in-process, but boot seeding (seed_from_closed_trades, called
from recover_open_positions) rebuilds today's caps + latch from the
orb_trades rows already closed today, so a mid-day Railway restart no
longer silently re-arms entries after a loss. Residual gap: partial
legs banked by a trade that is still OPEN at restart are not in the
seed (its row has no exit_time yet), so the seeded day P&L can
understate realized profit/loss until that trade closes — at which
point record_pnl/record_trade_close see its full net in-process.
"""

import threading
from datetime import datetime

import pytz

ET = pytz.timezone("America/New_York")

# Caps in dollars of realized day P&L (Kareem, 2026-11-19).
ACCOUNT_SOFT_CAP_PNL = -250.0
ACCOUNT_HARD_CAP_PNL = -400.0

# Confirmation-mode entry bars (Kareem's design, 2026-11-19; the +10 /
# 10-close / MUSE >=6 numbers are Bandit's proposed mapping of it).
CONFIRM_COMPOSITE_MIN = 10
CONFIRM_HOLD_BARS = 10
# MUSE_CONFIRM_TECHNICALS_MIN must stay <= the scorer's max (6 — see
# _muse_intraday_score, three terms of at most +2 each). 7 was
# unreachable: no MUSE entry could pass after the soft cap (CodeRabbit
# PR #126). 6 means confirmation requires a perfect intraday score —
# stricter than the normal 5, but reachable.
MUSE_CONFIRM_TECHNICALS_MIN = 6
# MUSE keeps its normal 3-bar VWAP hold in confirmation mode: a reversal's
# edge is the first minutes, so a longer hold would all but disable it.

NORMAL = "NORMAL"
CONFIRMATION = "CONFIRMATION"
HALTED = "HALTED"

# Mode strictness order — the latch only ever moves up this list.
_STRICTNESS = {NORMAL: 0, CONFIRMATION: 1, HALTED: 2}

_lock = threading.Lock()
# paper (bool) -> {"date": date, "realized_pnl": float, "mode": str,
#                  "after_loss_done": bool, "after_loss_pnl": float|None}
# "mode" is the strictest mode reached today (latched — see record_pnl);
# "realized_pnl" is the running day total, kept for reporting.
# "after_loss_done" latches on the first net-losing full close of the
# session (see record_trade_close); "after_loss_pnl" is that trade's net.
_STATE: dict[bool, dict] = {}


def _today() -> object:
    return datetime.now(ET).date()


def _state_for(paper: bool, today) -> dict:
    """The day's record for this account, resetting on a date change.
    The reset clears BOTH the day P&L and the latched mode."""
    rec = _STATE.get(paper)
    if rec is None or rec["date"] != today:
        rec = {"date": today, "realized_pnl": 0.0, "mode": NORMAL,
               "after_loss_done": False, "after_loss_pnl": None}
        _STATE[paper] = rec
    return rec


def mode_for_pnl(pnl: float) -> str:
    """Mode for a given realized day P&L. Boundary is inclusive: exactly
    -$250 is confirmation mode, exactly -$400 is halted."""
    if pnl <= ACCOUNT_HARD_CAP_PNL:
        return HALTED
    if pnl <= ACCOUNT_SOFT_CAP_PNL:
        return CONFIRMATION
    return NORMAL


def mode(paper: bool, today=None) -> str:
    """Current account mode for the paper/live book. Latched: the
    strictest mode reached today — a winning re-entry that pulls the
    day P&L back above a cap does NOT loosen it (CodeRabbit PR #126:
    mode() used to recompute from the running P&L, so -$300 then +$100
    dropped RIDER back to NORMAL and a profitable exit could release
    HALTED). Only a date change resets it."""
    with _lock:
        return _state_for(paper, today or _today())["mode"]


def realized_pnl(paper: bool, today=None) -> float:
    """Realized day P&L for the paper/live book."""
    with _lock:
        return _state_for(paper, today or _today())["realized_pnl"]


def record_pnl(paper: bool, pnl: float, today=None) -> str:
    """Add one leg's realized P&L to the account's day total. Returns the
    mode after the update, so the caller can log a mode transition.
    The mode only ever moves stricter within a day (NORMAL -> CONFIRMATION
    -> HALTED): mode_for_pnl classifies the new running total, and the
    latched mode takes the stricter of the two."""
    with _lock:
        rec = _state_for(paper, today or _today())
        rec["realized_pnl"] += pnl
        new_mode = mode_for_pnl(rec["realized_pnl"])
        if _STRICTNESS[new_mode] > _STRICTNESS[rec["mode"]]:
            rec["mode"] = new_mode
        return rec["mode"]


def after_loss_latched(paper: bool, today=None) -> bool:
    """True once a trade has fully closed net-negative today in this
    book: no new entries for the rest of the session (0.8.18)."""
    with _lock:
        return bool(_state_for(paper, today or _today())["after_loss_done"])


def record_trade_close(paper: bool, net_pnl: float, today=None) -> bool:
    """Record one trade's FULL close at its net realized P&L across all
    legs. Latches after-loss done-for-day iff net_pnl < 0. Returns True
    only when this close newly set the latch (so the caller logs /
    notifies once, not on every later losing close). Winning and
    breakeven closes never latch and never clear an existing latch."""
    with _lock:
        rec = _state_for(paper, today or _today())
        if net_pnl < 0 and not rec["after_loss_done"]:
            rec["after_loss_done"] = True
            rec["after_loss_pnl"] = float(net_pnl)
            return True
        return False


def seed_from_closed_trades(rows, today=None) -> dict:
    """Boot seeding from today's orb_trades rows (0.8.18): rebuild each
    book's realized day P&L, cap mode, and after-loss latch from trades
    already FULLY closed today (exit_time set; row pnl is the trade's
    cumulative net across legs — see TradeLogger.log_exit). Closes are
    replayed in exit order so the cap mode is the strictest reached, not
    just the final total's. Open rows
    are ignored: their banked partial legs are not seeded (see module
    docstring). Sets state outright rather than adding, so calling it
    once at boot — before any in-process P&L exists — is the contract;
    a second call with the same rows is a no-op in effect. Returns a
    per-book summary for the boot log."""
    today = today or _today()
    summary = {}
    with _lock:
        for paper in (True, False):
            rec = _state_for(paper, today)
            closed = [r for r in rows
                      if bool(r.get("paper_mode")) == paper and r.get("exit_time")]
            if not closed:
                continue
            # Replay the closes in exit order (PR #141 review): the cap mode
            # is a high-water mark, so -$574 then +$274 must restore HALTED
            # (what record_pnl would have latched live), not CONFIRMATION
            # from the final -$300 total. ISO-8601 UTC strings sort
            # chronologically; rows missing exit_time were filtered above.
            closed.sort(key=lambda r: str(r.get("exit_time")))
            running = 0.0
            for r in closed:
                leg = float(r.get("pnl") or 0.0)
                running += leg
                step_mode = mode_for_pnl(running)
                if _STRICTNESS[step_mode] > _STRICTNESS[rec["mode"]]:
                    rec["mode"] = step_mode
                if leg < 0 and not rec["after_loss_done"]:
                    rec["after_loss_done"] = True
                    rec["after_loss_pnl"] = leg
            total = running
            rec["realized_pnl"] = total
            summary["paper" if paper else "live"] = {
                "closed_trades": len(closed),
                "realized_pnl": round(total, 2),
                "mode": rec["mode"],
                "after_loss_done": rec["after_loss_done"],
            }
    return summary


def reset_for_tests() -> None:
    """Clear all account state. Tests only."""
    with _lock:
        _STATE.clear()
