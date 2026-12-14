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
  active: boolean;
}

export interface BriefingNewsItem {
  id: string;
  ticker: string;
  headline: string;
  source?: string | null;
  url?: string | null;
  /** Pertinence 1-10, judged against position + thesis. */
  score: number;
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
}

export interface BriefingHolding {
  ticker: string;
  price?: number;
  day_change_pct?: number;
  week_change_pct?: number;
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
  macro?: string;
}

export interface BriefingDaily {
  id?: string;
  /** ET date "YYYY-MM-DD". */
  date: string;
  payload: BriefingDailyPayload;
  published_at: string;
}
