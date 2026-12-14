import { router } from 'expo-router';
import TickerSheetService from '@/common/services/TickerSheetService';

type NotificationData = Record<string, any>;

/**
 * Maps a notification's `data.screen` to the real route. All of these are
 * registered with `href: null` in app/(app)/(tabs)/_layout.tsx specifically
 * so they stay directly `router.push`-able even though they're normally
 * only reached by swiping a pager (see orb.tsx) — see that file's shell
 * comment for the full rationale.
 */
const ROUTE_BY_SCREEN: Record<string, string> = {
  position:      '/(app)/(tabs)/position',
  tradelog:      '/(app)/(tabs)/tradelog',
  strategy:      '/(app)/(tabs)/strategy',
  daily_review:  '/(app)/(tabs)/daily_review',
  options:       '/(app)/(tabs)/options',
  dashboard:     '/(app)/(tabs)/dashboard',
  // Zone approach/break alerts (StructureTracker) — opens that ticker's chart.
  charts:        '/(app)/(tabs)/charts',
  // Home (feed.tsx) — the Market Digest modal presents on top of it, same
  // pattern as `section` deep-links into the Home pager (see feed.tsx).
  market_digest: '/(app)/(tabs)/feed',
  // Your Book (Briefing v2 news/Daily pushes) — the ORB tab's Your Book page.
  brief:         '/(app)/(tabs)/orb',
};

/** Screens that live as a page of a pager: push the pager with ?section=. */
const SECTION_BY_SCREEN: Record<string, string> = {
  brief: 'brief',
};

/**
 * Routes a tapped push notification to the screen it's actually about,
 * instead of leaving the user on whatever tab happened to be open when the
 * app foregrounds. Reads the `data` payload every notify_* method in
 * api/services/strategy/notifier.py already attaches — `data.screen` is the
 * one required field; everything else below is screen-specific and optional.
 *
 * `confirm_entry` notifications land on `dashboard` — that's where every
 * pending confirmation now shows as its own non-blocking card (Edit/Skip/
 * Enter), replacing the old blocking full-screen modal that could stack two
 * deep. TickerTape also surfaces an "Awaiting Trade Confirmation" banner
 * from anywhere in the app independent of this tap.
 */
export function navigateFromNotification(data: NotificationData | undefined | null): void {
  if (!data || typeof data !== 'object') return;

  const screen = data.screen as string | undefined;
  if (!screen) return;
  // "Your NVDA thesis is ready" — the ticker sheet isn't a route.
  if (screen === 'ticker_thesis' && data.ticker) {
    TickerSheetService.getInstance().open(String(data.ticker), { thesis: true });
    return;
  }
  const path = ROUTE_BY_SCREEN[screen];
  if (!path) return;

  const params: Record<string, string> = {};
  if (SECTION_BY_SCREEN[screen])    params.section = SECTION_BY_SCREEN[screen];
  // Briefing v2 pushes carry which Your Book view to open (daily | news)
  // and, for news, the exact item to scroll to and highlight; the pager
  // consumes `section`, the Briefing screen reads these two.
  if (screen === 'brief' && data.section != null) {
    params.briefing_section = String(data.section);
  }
  if (screen === 'brief' && data.news_item_id != null) {
    params.briefing_item_id = String(data.news_item_id);
  }
  if (data.symbol != null)          params.symbol = String(data.symbol);
  if (data.paper_mode != null)      params.paper_mode = String(data.paper_mode);
  if (data.review_date != null)     params.review_date = String(data.review_date);
  if (data.digest_date != null)     params.digest_date = String(data.digest_date);
  if (data.ticker != null)          params.ticker = String(data.ticker);
  if (data.contract_symbol != null) params.contract_symbol = String(data.contract_symbol);
  if (data.pending_id != null)      params.pending_id = String(data.pending_id);
  if (data.level_id != null)        params.level_id = String(data.level_id);

  if (Object.keys(params).length > 0) {
    router.push({ pathname: path as any, params });
  } else {
    router.push(path as any);
  }
}
