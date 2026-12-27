"""
Road to $100K — once-per-business-day Robinhood snapshot (0.8.19).

Kareem's cadence (Dec 23, 2026): Robinhood balances update once a
business day, after the close (~4:15 PM ET). The card reads stored
snapshots, never live calls — stable intraday, matching the Daily
brief rhythm.

What robin_stocks can actually reach (verified against the installed
3.4.0 source, not assumed):
  - load_account_profile(dataType="pagination") hits
    /accounts/?default_to_all_accounts=true and returns every
    brokerage account; load_portfolio_profile(account_number=...)
    gives per-account equity. Kareem's liquid $16,458 spans two
    brokerage accounts, so the liquid slice is their sum.
  - The Roth IRA is NOT reachable this way: /accounts/ never returns
    IRA accounts and robin_stocks has no IRA account discovery
    (upstream issue #426). So the Roth slice stays manual/screenshot
    like the 401(k)s — unless an explicitly Roth-classified account
    ever appears in the enumeration, in which case it is snapshotted
    too. It is never guessed from an unlabeled account.

Safety rules, in order:
  - Weekends and NYSE holidays: no snapshot.
  - Login/fetch failure: keep the last stored value and its old date;
    the card's stale flag does its job.
  - Partial data never overwrites: every enumerated brokerage account
    must return positive equity, and the brokerage count must match
    expectations (default: at least 2 — Kareem's liquid spans two
    accounts, so a single returned account is a partial sum, not a
    balance; override with ROBINHOOD_BROKERAGE_ACCOUNT_COUNT).
  - A manual/screenshot balance dated after the snapshot date wins
    until the next business-day snapshot. Snapshots only ever write
    the Robinhood slices, never the 401(k)s.
"""

import os
from datetime import date, datetime, timedelta

import pytz

from log.logging_config import get_logger

logger = get_logger(__name__)
ET = pytz.timezone("America/New_York")


# ── NYSE holiday calendar (full closures only; early closes still
#    snapshot at 16:15, after the 13:00 early close) ────────────────────

def _nth_weekday(year, month, weekday, n):
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
    return d


def _last_weekday(year, month, weekday):
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    """Weekend holiday -> observed Friday/Monday closure."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _good_friday(year):
    # Anonymous Gregorian computus for Easter Sunday, minus two days.
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day) - timedelta(days=2)


def nyse_holidays(year):
    return {
        _observed(date(year, 1, 1)),          # New Year's Day
        _nth_weekday(year, 1, 0, 3),          # MLK Day
        _nth_weekday(year, 2, 0, 3),          # Presidents Day
        _good_friday(year),
        _last_weekday(year, 5, 0),            # Memorial Day
        _observed(date(year, 6, 19)),         # Juneteenth
        _observed(date(year, 7, 4)),          # Independence Day
        _nth_weekday(year, 9, 0, 1),          # Labor Day
        _nth_weekday(year, 11, 3, 4),         # Thanksgiving
        _observed(date(year, 12, 25)),        # Christmas
    }


def is_business_day(d):
    if d.weekday() >= 5:
        return False
    # Observed New Year can land on Dec 31 of the prior year.
    return d not in nyse_holidays(d.year) and d not in nyse_holidays(d.year + 1)


# ── Account classification / summation (pure, testable) ─────────────────

def classify_account(account):
    """'roth' only on an explicit Roth label in a type-ish field;
    'retirement' for other IRA/retirement labels (never guessed into a
    slice); 'brokerage' otherwise. /accounts/ is documented to exclude
    IRAs entirely, so in practice everything returned is brokerage."""
    labels = []
    for key, value in (account or {}).items():
        k = str(key).lower()
        if isinstance(value, str) and any(
                t in k for t in ("type", "retirement", "classification")):
            labels.append(value.lower())
    joined = " ".join(labels)
    if "roth" in joined:
        return "roth"
    if "ira" in joined or "retirement" in joined or "traditional" in joined:
        return "retirement"
    return "brokerage"


def summarize_accounts(accounts, equity_for, expected_brokerage=None):
    """Sum per-account equity into {liquid, roth, brokerage_count}.
    equity_for(account_number) -> float. Raises ValueError on any
    partial/zero/ambiguous data — the caller writes nothing then."""
    if expected_brokerage is None:
        raw = os.getenv("ROBINHOOD_BROKERAGE_ACCOUNT_COUNT", "").strip()
        expected_brokerage = int(raw) if raw.isdigit() else None

    brokerage, roth = [], []
    for account in accounts or []:
        if not isinstance(account, dict):
            raise ValueError("account entry is not an object")
        if account.get("deactivated") or account.get("permanently_deactivated"):
            continue
        number = account.get("account_number")
        if not number:
            raise ValueError("account without account_number — partial data")
        kind = classify_account(account)
        if kind == "retirement":
            # An unlabeled-as-Roth retirement account: excluding it from
            # liquid is right, but its existence means the enumeration
            # shape changed — refuse to guess and write nothing.
            raise ValueError("unclassified retirement account in enumeration")
        (roth if kind == "roth" else brokerage).append(str(number))

    if expected_brokerage is not None:
        if len(brokerage) != expected_brokerage:
            raise ValueError(
                f"expected {expected_brokerage} brokerage accounts, "
                f"got {len(brokerage)} — partial sum refused")
    elif len(brokerage) < 2:
        # Kareem's liquid spans two brokerage accounts (…1395 + …8916);
        # one returned account understates it. Set
        # ROBINHOOD_BROKERAGE_ACCOUNT_COUNT=1 if that ever changes.
        raise ValueError(
            f"only {len(brokerage)} brokerage account(s) returned — "
            "partial sum refused")
    if len(roth) > 1:
        raise ValueError(f"{len(roth)} Roth accounts returned — ambiguous")

    def _equity(number):
        value = equity_for(number)
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"non-numeric equity for account …{number[-4:]}")
        if value <= 0:
            raise ValueError(
                f"zero/negative equity for account …{number[-4:]} — "
                "refusing to overwrite with a partial sum")
        return value

    liquid = round(sum(_equity(n) for n in brokerage), 2)
    return {
        "liquid": liquid,
        "roth": round(_equity(roth[0]), 2) if roth else None,
        "brokerage_count": len(brokerage),
    }


def fetch_robinhood_snapshot():
    """Live fetch via the existing read-only robin_stocks session.
    Raises on login/fetch/partial failure; caller keeps stored values."""
    import robin_stocks.robinhood as rh
    from services.robinhood.robinhood_service import _ensure_login

    _ensure_login()
    accounts = rh.load_account_profile(dataType="pagination")
    if isinstance(accounts, dict):  # defensive: single-account shape
        accounts = [accounts]

    def equity_for(number):
        portfolio = rh.load_portfolio_profile(account_number=number) or {}
        return portfolio.get("equity")

    return summarize_accounts(accounts, equity_for)


# ── Snapshot write ───────────────────────────────────────────────────────

def _sb():
    from services.supabase.supabase_service import get_supabase_service
    return get_supabase_service().client


# Last run outcome, in-process (0.8.20): surfaced on the card so a failed
# snapshot isn't silent. Resets on restart — the push below is the durable
# signal; the next run overwrites it.
LAST_RUN: dict = {}
_FAILURE_STATUSES = ("fetch_failed", "read_failed", "write_failed")

_notifier = None


def _notify_failure(result: dict) -> None:
    """Best-effort GENERAL push when a snapshot fails. Never raises."""
    global _notifier
    try:
        if _notifier is None:
            from services.strategy.notifier import StrategyNotifier
            _notifier = StrategyNotifier(_sb())
        _notifier.notify_goal_snapshot_failed(
            result.get("status"), result.get("error"), result.get("date", ""))
    except Exception as e:
        logger.warning("[goal-snapshot] failure push failed (non-fatal): %s", e)


def run_daily_snapshot(now=None, fetch_fn=None, sb=None, notify_fn=None):
    """One business-day snapshot. Returns a status dict; never raises
    for fetch/write failures (stored values simply stay, dated). Records
    the outcome in LAST_RUN and pushes once on a failure."""
    result = _run_daily_snapshot(now=now, fetch_fn=fetch_fn, sb=sb)
    LAST_RUN.clear()
    LAST_RUN.update({k: result.get(k) for k in ("status", "date", "error")})
    if result.get("status") in _FAILURE_STATUSES:
        (notify_fn or _notify_failure)(result)
    return result


def _run_daily_snapshot(now=None, fetch_fn=None, sb=None):
    now_et = (now or datetime.now(ET)).astimezone(ET)
    today = now_et.date()
    if not is_business_day(today):
        logger.info("[goal-snapshot] %s is not a business day — skipped", today)
        return {"status": "skipped_non_business_day", "date": str(today)}

    try:
        snapshot = (fetch_fn or fetch_robinhood_snapshot)()
    except Exception as e:
        logger.warning(
            "[goal-snapshot] fetch failed, keeping stored balances: %s", e)
        return {"status": "fetch_failed", "date": str(today), "error": str(e)}

    client = sb if sb is not None else _sb()
    try:
        existing = {
            r.get("account_key"): r
            for r in (client.table("goal_balances").select("*")
                      .execute().data or [])
        }
    except Exception as e:
        logger.warning("[goal-snapshot] stored-balance read failed: %s", e)
        return {"status": "read_failed", "date": str(today), "error": str(e)}

    planned = [("robinhood_liquid", "Robinhood", snapshot["liquid"])]
    if snapshot.get("roth") is not None:
        planned.append(("robinhood_roth", "RH Roth IRA", snapshot["roth"]))

    written, skipped = [], []
    for key, label, amount in planned:
        prior = existing.get(key) or {}
        prior_as_of = str(prior.get("as_of_date") or "")[:10]
        # Manual/screenshot balance dated after this snapshot wins until
        # the next business-day snapshot.
        if prior_as_of > str(today):
            skipped.append(key)
            continue
        row = {
            "account_key": key,
            "label": label,
            "liquidity": "liquid" if key == "robinhood_liquid" else "locked",
            "amount": amount,
            "as_of_date": str(today),
            "source": "robinhood_daily",
            "updated_at": datetime.now(pytz.utc).isoformat(),
        }
        try:
            client.table("goal_balances").upsert(
                row, on_conflict="account_key").execute()
            written.append(key)
        except Exception as e:
            logger.error("[goal-snapshot] write failed for %s: %s", key, e)
            return {"status": "write_failed", "date": str(today),
                    "written": written, "error": str(e)}

    logger.info("[goal-snapshot] %s wrote %s (skipped %s, %d brokerage accts)",
                today, written, skipped, snapshot.get("brokerage_count", 0))
    return {"status": "written", "date": str(today), "written": written,
            "skipped_newer_manual": skipped,
            "liquid": snapshot["liquid"], "roth": snapshot.get("roth")}
