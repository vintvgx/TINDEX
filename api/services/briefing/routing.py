"""
Briefing v2 news routing — pure decision logic, clock-injected.

One scored news item (pertinence 1-10, judged against Kareem's position
and thesis) routes to exactly one outcome:

  notified  score >= threshold → push now. Tier follows the Dec 7
            hierarchy (services/strategy/notifier.py): 9-10 CRITICAL
            (never gated, retried, delivery-logged), below that GENERAL
            (toggleable, one retry).
  held      score >= threshold but inside quiet hours and score < 9 →
            no push overnight; it leads the next Daily's attention
            section instead. 9-10 always comes through.
  noted     score < threshold → a note in the next Daily, no push.

Quiet hours are ET wall-clock and may wrap midnight (default
22:00-07:00). start == end disables quiet hours.
"""

from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional

import pytz

ET = pytz.timezone("America/New_York")

OUTCOME_NOTIFIED = "notified"
OUTCOME_HELD = "held"
OUTCOME_NOTED = "noted"

TIER_CRITICAL = "critical"
TIER_GENERAL = "general"

DEFAULT_THRESHOLD = 7
DEFAULT_QUIET_START = time(22, 0)
DEFAULT_QUIET_END = time(7, 0)
DEFAULT_DAILY_TIME = time(8, 0)


@dataclass(frozen=True)
class RoutingDecision:
    outcome: str            # notified | held | noted
    tier: Optional[str]     # critical | general | None (no push)
    notified: bool
    held: bool
    in_daily: bool


def parse_time(value, default: time) -> time:
    """'HH:MM' / 'HH:MM:SS' (Supabase time columns) → time; default on junk."""
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        parts = value.strip().split(":")
        try:
            return time(int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
        except (ValueError, IndexError):
            return default
    return default


def in_quiet_hours(now: datetime, start: time, end: time) -> bool:
    """True when ET wall-clock `now` falls in [start, end). Wraps midnight
    when start > end (22:00-07:00). start == end = quiet hours disabled."""
    if start == end:
        return False
    t = now.astimezone(ET).time() if now.tzinfo else now.time()
    if start < end:
        return start <= t < end
    return t >= start or t < end


def route_news(score: int, threshold: int = DEFAULT_THRESHOLD,
               quiet_start: time = DEFAULT_QUIET_START,
               quiet_end: time = DEFAULT_QUIET_END,
               now: Optional[datetime] = None) -> RoutingDecision:
    """Decide what happens to one scored item. `now` defaults to ET now;
    tests inject it."""
    if now is None:
        now = datetime.now(ET)
    if score < threshold:
        return RoutingDecision(OUTCOME_NOTED, None,
                               notified=False, held=False, in_daily=True)
    tier = TIER_CRITICAL if score >= 9 else TIER_GENERAL
    if score < 9 and in_quiet_hours(now, quiet_start, quiet_end):
        return RoutingDecision(OUTCOME_HELD, tier,
                               notified=False, held=True, in_daily=True)
    return RoutingDecision(OUTCOME_NOTIFIED, tier,
                           notified=True, held=False, in_daily=False)
