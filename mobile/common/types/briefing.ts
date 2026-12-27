/**
 * Briefing v2 ("Your Book", 0.8.16) — mirrors api/routes/briefing_routes.py
 * and the briefing_* tables (supabase/migrations/20261214_briefing_v2.sql).
 * Replaces the options-plays morning brief in the Brief tab; v1 types in
 * morningBrief.ts stay for the untouched v1 endpoints.
 */

export interface BriefingSettings {
  /** News scoring at/above this pushes immediately (default 7). */
  pertinence_threshold: number;
  /** ET wall-clock "HH:MM"; 7-8 held overnight, 9-10 always through. */
  quiet_hours_start: string;
  quiet_hours_end: string;
  /** ET "HH:MM" the Daily publishes (weekdays). */
  daily_time: string;
}

export type TrackedNameKind = 'holding' | 'swap_candidate';

export interface TrackedName {
  id?: string;
  ticker: string;
  kind: TrackedNameKind;
  /** Swap Watch only: the holding this candidate would replace. */
  replaces_ticker?: string | null;
  reasoning?: string | null;
  /** Swap scoreboard baseline; seeded Dec 14, 2026 for the five pairs. */
  start_price?: number | null;
  start_date?: string | null;
  active: boolean;
}

export type BriefingNewsKind = 'news' | 'price_move';

export interface BriefingNewsItem {
  id: string;
  ticker: string;
  headline: string;
  source?: string | null;
  url?: string | null;
  /** Pertinence 1-10, judged against position + thesis. */
  score: number;
  /** price_move = ±7% intraday move item, headline or not. */
  kind?: BriefingNewsKind;
  rationale?: string | null;
  notified: boolean;
  /** >= threshold but quiet-hours held for the morning Daily. */
  held: boolean;
  /** Queued as a note/attention item in the next Daily. */
  in_daily: boolean;
  published_at?: string | null;
  created_at: string;
}

export interface BriefingPortfolio {
  value?: number;
  day_change?: number;
  day_change_pct?: number;
  /** $100K-by-end-of-2027 progress. */
  goal_target?: number;
  goal_progress_pct?: number;
  pacing?: {
    needed_per_month?: number;
    contributions_per_month?: number;
    market_owes?: number;
  };
}

/** H/B/S verdict: Hold / Buy / Sell. Confluence 1-10 = how imperative,
 *  scored from checkpoints, news pertinence, price vs average, and the
 *  Swap Watch gap. Imperative, not probability. */
export type BriefingVerdict = 'H' | 'B' | 'S';

export type BriefingDirection = 'rising' | 'falling' | 'flat';

export interface BriefingHolding {
  ticker: string;
  price?: number;
  /** Kareem's average cost; null/absent when unknown (row shows price only). */
  avg_cost?: number | null;
  day_pct?: number;
  /** Legacy alias for day_pct; generator may send either. */
  day_change_pct?: number;
  week_change_pct?: number;
  direction?: BriefingDirection;
  /** e.g. "rising 2w" — falls back to the bare direction word. */
  direction_label?: string;
  verdict?: BriefingVerdict;
  /** 1-10, required whenever verdict is present (validated on publish). */
  confluence?: number;
  /** One line: why this verdict at this score. */
  why?: string;
  /** e.g. "Thesis intact" | "Watch" | "Proof pending". */
  thesis_status?: string;
  /** One line: what changed. Quiet names say "Nothing material". */
  note?: string;
}

export interface BriefingSwapWatch {
  holding_ticker: string;
  candidate_ticker: string;
  reasoning?: string;
  caveat?: string;
  holding_day_change_pct?: number;
  candidate_day_change_pct?: number;
  /** Scoreboard: generator computes since-start % from start prices. */
  start_date?: string;
  holding_start_price?: number;
  candidate_start_price?: number;
  holding_since_start_pct?: number;
  candidate_since_start_pct?: number;
  /** Candidate verdict, typically a B-score; same H/B/S contract. */
  verdict?: BriefingVerdict;
  confluence?: number;
  why?: string;
}

export interface BriefingCheckpoint {
  ticker: string;
  label: string;
  /** ET date "YYYY-MM-DD". */
  due: string;
  status: 'pass' | 'fail' | 'pending';
  note?: string;
}

export interface BriefingPayday {
  is_payday: boolean;
  buys?: { ticker: string; amount: number }[];
}

export interface BriefingUpcoming {
  date?: string;
  label: string;
  ticker?: string;
}

/** Attention (>= threshold) and notes (< threshold) share this shape. */
export interface BriefingDailyItem {
  ticker: string;
  headline: string;
  score?: number;
  kind?: BriefingNewsKind;
  source?: string;
  url?: string;
  rationale?: string;
}

export interface BriefingDailyPayload {
  version: string;
  portfolio: BriefingPortfolio;
  attention: BriefingDailyItem[];
  holdings: BriefingHolding[];
  swap_watch: BriefingSwapWatch[];
  upcoming: BriefingUpcoming[];
  notes: BriefingDailyItem[];
  checkpoints?: BriefingCheckpoint[];
  payday?: BriefingPayday;
  macro?: string;
}

export interface BriefingDaily {
  id?: string;
  /** ET date "YYYY-MM-DD". */
  date: string;
  payload: BriefingDailyPayload;
  published_at: string;
}

/** Road to $100K (0.8.19) — allocation slices, never a blended total
 *  alone. Robinhood liquid snapshots once per business day after the
 *  close (stored, not live); Roth + 401(k)s are manual (in-app edit or
 *  a screenshot Bandit writes via the Muse API) — no feed reaches them.
 *  Every slice is dated; stale (>45 days) is flagged, not hidden. */
export type GoalAccountKey =
  | 'robinhood_liquid' | 'robinhood_roth' | 'voya_401k' | 'trowe_401k';

export type GoalBalanceSource =
  | 'screenshot' | 'manual' | 'seed' | 'robinhood_daily';

export interface GoalAccount {
  account_key: GoalAccountKey;
  label: string;
  liquidity: 'liquid' | 'locked';
  amount: number;
  /** ET date "YYYY-MM-DD" the balance was true. */
  as_of_date: string | null;
  source: GoalBalanceSource;
  /** as_of_date more than 45 days old. */
  stale: boolean;
  /** Share of the combined total, 0-100. */
  share_pct: number;
  updated_at?: string | null;
}

/** Straight-line pace to the goal date (0.8.20) — not a forecast. */
export interface GoalPace {
  target_date: string;
  months_left: number;
  /** null once the goal date has passed. */
  monthly_needed: number | null;
}

/** Last Robinhood snapshot run (in-process; null until one has run). */
export interface GoalSnapshotStatus {
  status: string | null;
  date: string | null;
  error?: string | null;
}

export interface GoalBalances {
  pace?: GoalPace;
  snapshot?: GoalSnapshotStatus | null;
  goal_target: number;
  goal_pct: number;
  total: number;
  liquid: number;
  locked: number;
  to_go: number;
  /** Freshest as_of_date across slices; per-slice dates still show. */
  last_updated: string | null;
  /** True while serving seed values (migration not yet applied). */
  seeded: boolean;
  accounts: GoalAccount[];
}

export interface GoalBalanceUpdate {
  account_key: GoalAccountKey;
  amount: number;
  as_of_date: string;
}
