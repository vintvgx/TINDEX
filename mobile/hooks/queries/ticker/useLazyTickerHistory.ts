import { useCallback, useEffect, useRef, useState } from "react";
import { RAILWAY_BASE_URL } from "@/lib/railway.config";
import { PricePeriod, TickerHistoryData } from "@/common/types/blogPosts/ticker";
import { DEFAULT_INTERVAL } from "@/lib/chartIntervals";
import { isOptionsSessionOpen } from "@/lib/marketHours";

/**
 * Lazy-loading chart history for the TradingView chart.
 *
 * The period slider is only the *initial viewport* — data is no longer
 * bounded by it. For intraday intervals the initial fetch is a ~3-month
 * windowed call (or as much as Yahoo serves for that bar size) (POST /ticker/<ticker>/history {interval, start, end}),
 * and `loadMore()` backfills older windows as the user pans left. Daily+
 * bars load one range "tier" above the selected period (1M → 1Y, 1Y → 5Y,
 * …) through the same windowed call, and backfill on pan the same way.
 *
 * Bars merge by timestamp (dedupe + ascending sort), so the tail poll,
 * backfills and the initial load all fold into one growing array that the
 * chart's EMAs / VWAP / ORB boxes recompute from.
 */

const INTRADAY = new Set(["1m", "5m", "15m", "30m", "1h"]);
// Initial load sizes in days: ~3 months where Yahoo has it. 5m/15m/30m
// only exist for the last ~60 days and 1m for ~7 (backend caps match), so
// those load everything available.
// 1h loads a full year (the 1M range's "one tier up"); Yahoo serves ~730d.
const INITIAL_DAYS: Record<string, number> = { "1m": 7, "5m": 60, "15m": 60, "30m": 60, "1h": 365 };
// Daily+ bars: the initial window is one range tier above the selected
// period, so there's context to the left from the first paint — and pan-
// back keeps loading older windows after that.
const DAILY_INITIAL_DAYS: Partial<Record<PricePeriod, number>> = {
  "1M": 365, "3M": 365, YTD: 365, "1Y": 5 * 365, "5Y": 10 * 365,
};
// Backfill chunk sizes in days — at or below the backend's per-window caps
// (5m/15m/30m ~60d, 1m ~7d, 1h ~730d, daily+ ~3650d).
const BACKFILL_DAYS: Record<string, number> = {
  "1m": 7, "5m": 55, "15m": 55, "30m": 55, "1h": 120,
  "1d": 730, "1wk": 5 * 365, "1mo": 3650,
};
const WINDOW_CAP_DAYS: Record<string, number> = { "1d": 3650, "1wk": 3650, "1mo": 3650 };
// Staged intraday load: pause between painting stage 1 and the backfill.
const STAGE2_DELAY_MS = 1_200;

class HistoryHttpError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/** Today in New York as YYYY-MM-DD. */
function etToday(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(new Date());
}

/** Add n days to a YYYY-MM-DD calendar date (exact — pure date arithmetic). */
function addDays(dateStr: string, n: number): string {
  const [y, m, d] = dateStr.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d) + n * 86_400_000).toISOString().slice(0, 10);
}

async function postHistory(ticker: string, body: object, signal?: AbortSignal): Promise<TickerHistoryData> {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 20_000);
  const onAbort = () => controller.abort();
  signal?.addEventListener("abort", onAbort);
  try {
    const res = await fetch(`${RAILWAY_BASE_URL}/ticker/${ticker}/history`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new HistoryHttpError(err.error || res.statusText, res.status);
    }
    const json = await res.json();
    if (!json.success) throw new Error(json.error || "history fetch failed");
    return json.data as TickerHistoryData;
  } finally {
    clearTimeout(timeoutId);
    signal?.removeEventListener("abort", onAbort);
  }
}

/** postHistory with a couple of retries on timeouts / network / 5xx — the
 *  initial load is the one request the chart can't paint without (a cold
 *  Yahoo fetch can take seconds), and the stale-recovery reload reuses it
 *  for the same reason. 4xx and caller cancellation never retry. */
async function postHistoryRetry(ticker: string, body: object, signal?: AbortSignal, attempts = 3): Promise<TickerHistoryData> {
  for (let i = 0; ; i++) {
    try {
      return await postHistory(ticker, body, signal);
    } catch (e) {
      if (signal?.aborted || i >= attempts - 1 || (e instanceof HistoryHttpError && e.status < 500)) throw e;
      await new Promise((r) => setTimeout(r, 800 * (i + 1)));
      // postHistory can't observe an abort that fired during the wait.
      if (signal?.aborted) throw e;
    }
  }
}

/** Merge `incoming` into `current`: dedupe by date, ascending order.
 *  On a duplicate timestamp the INCOMING bar wins — a tail poll re-fetches
 *  the still-forming bar, and keeping the stale copy (the old behavior)
 *  meant the live candle never updated, only new ones got appended.
 *  Session lines come from the incoming payload only when it's the live
 *  tail (`sessionFromIncoming`); a backfill window's lines describe some
 *  older day and must not replace today's. */
function mergeHistory(
  current: TickerHistoryData,
  incoming: TickerHistoryData,
  sessionFromIncoming = false,
): TickerHistoryData {
  // Fast path — the 30s tail poll: incoming only covers the newest day(s).
  // Keep the untouched head as-is and full-merge just the overlapping tail,
  // instead of de-duping and re-sorting all ~3,000 bars every poll.
  const cd = current.dates;
  if (cd.length > 1 && incoming.dates.length && incoming.dates[0] > cd[0]) {
    let lo = 0, hi = cd.length; // first index with date >= incoming.dates[0]
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (cd[mid] < incoming.dates[0]) lo = mid + 1; else hi = mid;
    }
    if (lo > 0) {
      const tail = mergeFull(sliceHistory(current, lo), incoming, sessionFromIncoming);
      return {
        dates: cd.slice(0, lo).concat(tail.dates),
        prices: current.prices.slice(0, lo).concat(tail.prices),
        volumes: (current.volumes ?? []).slice(0, lo).concat(tail.volumes),
        opens: (current.opens ?? current.prices).slice(0, lo).concat(tail.opens ?? []),
        highs: (current.highs ?? current.prices).slice(0, lo).concat(tail.highs ?? []),
        lows: (current.lows ?? current.prices).slice(0, lo).concat(tail.lows ?? []),
        interval: current.interval ?? incoming.interval,
        session_lines: tail.session_lines,
      };
    }
  }
  return mergeFull(current, incoming, sessionFromIncoming);
}

/** Bars [from, end) of `d` (same shape). */
function sliceHistory(d: TickerHistoryData, from: number): TickerHistoryData {
  return {
    ...d,
    dates: d.dates.slice(from),
    prices: d.prices.slice(from),
    volumes: (d.volumes ?? []).slice(from),
    opens: d.opens?.slice(from),
    highs: d.highs?.slice(from),
    lows: d.lows?.slice(from),
  };
}

function mergeFull(
  current: TickerHistoryData,
  incoming: TickerHistoryData,
  sessionFromIncoming = false,
): TickerHistoryData {
  const a = incoming;
  const b = current;
  const seen = new Set<string>();
  const dates: string[] = [];
  const prices: number[] = [];
  const volumes: number[] = [];
  const opens: number[] = [];
  const highs: number[] = [];
  const lows: number[] = [];
  const push = (d: TickerHistoryData, i: number) => {
    dates.push(d.dates[i]);
    prices.push(d.prices[i]);
    volumes.push(d.volumes?.[i] ?? 0);
    opens.push(d.opens?.[i] ?? d.prices[i]);
    highs.push(d.highs?.[i] ?? d.prices[i]);
    lows.push(d.lows?.[i] ?? d.prices[i]);
  };
  for (const [d] of [[a], [b]] as const) {
    for (let i = 0; i < d.dates.length; i++) {
      if (seen.has(d.dates[i])) continue;
      seen.add(d.dates[i]);
      push(d, i);
    }
  }
  const order = dates.map((_, i) => i).sort((x, y) => (dates[x] < dates[y] ? -1 : 1));
  const at = <T,>(arr: T[]): T[] => order.map((i) => arr[i]);
  return {
    dates: at(dates),
    prices: at(prices),
    volumes: at(volumes),
    opens: at(opens),
    highs: at(highs),
    lows: at(lows),
    interval: b.interval ?? a.interval,
    session_lines: sessionFromIncoming
      ? (incoming.session_lines ?? current.session_lines)
      : current.session_lines,
  };
}

const INTERVAL_MS: Record<string, number> = {
  "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
};
// No successful tail-poll merge for this long during market hours → the
// bars on screen are stale. 75s ≈ 2.5 poll cycles: one failed poll heals
// at the next tick, two-plus in a row means the candles stopped being
// the market (Dec 14, 2026: bars froze ~25 min under a green live dot
// because routine poll failures were swallowed with no surface).
const STALE_POLL_MS = 75_000;
// The newest bar may lag its own interval by this much (source publish
// delay + poll phase) before the bars count as stale even though polls
// are succeeding.
const STALE_BAR_SLACK_MS = 90_000;
// Minimum gap between stale-recovery reloads — a dead network gets one
// retried reload per 30s, not a hammer.
const RECOVERY_BACKOFF_MS = 30_000;

/**
 * Do the intraday bars on screen no longer match the market? Pure — the
 * hook feeds it timestamps; `marketOpen` comes from
 * isOptionsSessionOpen() (Mon–Fri 9:30–16:00 ET, holidays not modelled).
 *
 * Either signal is enough:
 *  - the tail poll hasn't merged successfully in STALE_POLL_MS
 *    (fetches failing), or
 *  - the newest bar started more than interval + slack ago
 *    (fetches succeeding but the source lagging).
 * The bar-age signal only arms once today's bars exist: before the
 * first bar of the session lands (pre-open carryover, market holiday)
 * an old newest bar is expected, not stale — without that guard the
 * dot would sit amber all day on every holiday.
 */
export function isChartStale(args: {
  now: number;
  marketOpen: boolean;
  lastPollSuccessAt: number | null;
  newestBarDate: string | null;
  todayEt: string;
  intervalMs: number;
}): boolean {
  const { now, marketOpen, lastPollSuccessAt, newestBarDate, todayEt, intervalMs } = args;
  if (!marketOpen) return false;
  if (lastPollSuccessAt != null && now - lastPollSuccessAt > STALE_POLL_MS) return true;
  if (newestBarDate && newestBarDate.slice(0, 10) === todayEt) {
    const start = new Date(newestBarDate).getTime();
    if (Number.isFinite(start) && now - start > intervalMs + STALE_BAR_SLACK_MS) return true;
  }
  return false;
}

export interface LazyHistory {
  data: TickerHistoryData | null;
  isLoading: boolean;
  isError: boolean;
  /** Backfill the next older window. No-op when already
   *  loading, or history is exhausted. */
  loadMore: () => void;
  loadingMore: boolean;
  exhausted: boolean;
  /** A refreshNonce-triggered tail catch-up (e.g. after the app was
   *  backgrounded) is in flight — the header live dot spins while the
   *  missing candles are fetched. Routine 30s polls never set this. */
  catchingUp: boolean;
  /** Intraday bars no longer match the market (see isChartStale) — the
   *  header live dot goes amber instead of green. The dot now reflects
   *  bar freshness, not just catch-up-in-flight: green must mean the
   *  candles on screen are the market. Always false outside market
   *  hours, on daily+ intervals, and before the first bars load. */
  stale: boolean;
  /** A stale-triggered retried tail reload is in flight — the header
   *  live dot spins (same as catchingUp) while the chart heals itself.
   *  Amber shows only while stale with no recovery actively running. */
  recovering: boolean;
}

export function useLazyTickerHistory(opts: {
  ticker: string;
  period: PricePeriod;
  interval?: string;
  /** Live tail poll (e.g. 30s on 1D) — merges the last few days. */
  pollMs?: number;
  enabled?: boolean;
  /** 1D/intraday: keep the extended-hours session (premarket candles). */
  extendedHours?: boolean;
  /** Bump to force an immediate tail catch-up (e.g. after the app was
   *  backgrounded — the 30s interval stalls while suspended, so the gap
   *  would otherwise wait up to a full interval to fill). */
  refreshNonce?: number;
}): LazyHistory {
  const { ticker, period, interval, pollMs, enabled = true, extendedHours = false, refreshNonce = 0 } = opts;
  const [bars, setBars] = useState<TickerHistoryData | null>(null);
  // Which ticker|period|interval|extendedHours `bars` belong to. Set in the
  // same commit that clears `bars`, so for the one render between a key
  // change and the load effect running, the old key's bars are withheld
  // instead of reaching a freshly mounted chart as the new ticker's data.
  const [barsKey, setBarsKey] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [isError, setIsError] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [exhausted, setExhausted] = useState(false);
  // True only while a refreshNonce-triggered catch-up tick is in flight
  // (see the tail poll below). The header live dot spins for exactly
  // this window — the existing candles stay put, so there is no
  // skeleton, just a signal that the newest ones are being drawn.
  const [catchingUp, setCatchingUp] = useState(false);
  // Bars no longer match the market (see isChartStale + the staleness
  // effect below) — header dot amber. `recovering` is the self-healing
  // retried tail reload that staleness triggers — header dot spinner.
  const [stale, setStale] = useState(false);
  const [recovering, setRecovering] = useState(false);
  // Last refreshNonce the tail-poll effect saw. A bump means "the app was
  // away" — the next immediate tick is a catch-up, not a routine poll.
  const prevNonce = useRef(refreshNonce);
  const live = useRef({ bars: null as TickerHistoryData | null, loadingMore: false, exhausted: false });
  live.current = { bars, loadingMore, exhausted };
  // Generation: bumped every time the initial-load effect (re)runs. An
  // in-flight backfill or tail poll from the previous ticker/period/interval
  // must not merge its bars — or its exhausted flag — into the new one.
  const gen = useRef(0);
  // Tail-poll sequence: incremented per tick. A response from an older tick
  // must not merge after a newer one started — a routine poll in flight
  // when the nonce bumps would otherwise let its (older) window win the
  // overlap and undo the catch-up until the next poll.
  const tickSeq = useRef(0);
  // Seq of the tick that turned the header spinner on (0 = none). Only
  // that tick's settle clears it, so a superseded catch-up can't clear a
  // newer catch-up's spinner.
  const catchUpSeq = useRef(0);
  // When the tail last merged successfully (initial load counts — it
  // just fetched the tail). The staleness clock: routine poll failures
  // used to be swallowed silently, so this timestamp is what turns a
  // dead poll into a visible amber dot + recovery instead of frozen
  // bars under a green one. Null until the first bars land.
  const lastPollSuccessAt = useRef<number | null>(null);
  // Recovery single-flight + backoff gate. recoveringRef also pauses
  // routine ticks while a recovery runs: the retried reload is the
  // stronger fetch of the same tail window, and a routine tick starting
  // mid-recovery would bump tickSeq and get the recovery's merge
  // dropped as superseded exactly when the network is slow.
  const recoveringRef = useRef(false);
  const recoverySeq = useRef(0);
  const nextRecoveryAt = useRef(0);
  // ticker|period|interval|extendedHours of the last successful initial
  // load. Re-enabling (tab refocus after the 30s blur pause) with the same
  // key keeps the bars and lets the tail poll catch up, instead of
  // re-running the whole staged load behind a spinner.
  const loadedKey = useRef<string | null>(null);

  const intraday = !!interval && INTRADAY.has(interval);
  const currentKey = `${ticker}|${period}|${interval ?? ""}|${extendedHours}`;

  // ── Initial load ──────────────────────────────────────────────────
  useEffect(() => {
    if (!enabled || !ticker) {
      // Paused mid-load: don't leave the spinner latched on.
      setIsLoading(false);
      return;
    }
    const key = currentKey;
    if (loadedKey.current === key && live.current.bars?.dates?.length) return;
    loadedKey.current = null;
    // Bump the generation: any in-flight backfill or tail poll captured the
    // previous value and will discard its result below.
    gen.current += 1;
    // Fresh load: the previous ticker's staleness clock must not carry
    // over — no amber flash on the new ticker while its bars load.
    lastPollSuccessAt.current = null;
    nextRecoveryAt.current = 0;
    setStale(false);
    // Any key change starts from a clean slate. Keeping the old bars on a
    // period/interval switch let stage 2 merge the new interval's bars into
    // the previous interval's series when stage 1 came back empty.
    setBars(null);
    setBarsKey(key);
    let dead = false;
    const ctrl = new AbortController();
    setIsLoading(true);
    setIsError(false);
    setExhausted(false);
    (async () => {
      try {
        if (intraday) {
          const fullDays = INITIAL_DAYS[interval!] ?? 30;
          // Backend window is [start, end) — end on tomorrow so today's
          // bars are included on trading days.
          const end = addDays(etToday(), 1);
          // Staged initial load: the full 60-day window is ~3,100 bars /
          // ~330KB, which the phone then has to parse, inject into the
          // WebView, and render — that's the "chart takes a while" wait.
          // Stage 1 fetches just the last few days (~400 bars) so candles
          // paint immediately; the on-chart indicators (EMAs up to 200,
          // session-anchored VWAP) only need this much. Stage 2 backfills
          // the rest for pan-back in the background.
          // Calendar days, so it must span a weekend/holiday: 1m at 2 days
          // came back EMPTY on Sundays, Monday pre-open and after holidays.
          const quickDays = Math.min(interval === "1m" ? 4 : 5, fullDays);
          const quickStart = addDays(end, -quickDays);
          const quick = await postHistoryRetry(ticker, { interval, start: quickStart, end,
            ...(extendedHours ? { extended_hours: true } : {}) }, ctrl.signal);
          if (dead) return;
          const quickHasBars = !!quick.dates?.length;
          // An empty quick window (long weekend) keeps the spinner up for
          // stage 2 instead of painting a blank chart.
          if (quickHasBars) {
            setBars(quick);
            setIsLoading(false);
            loadedKey.current = key;
            // The initial load just fetched the tail — start the
            // staleness clock here so it can't false-trigger.
            lastPollSuccessAt.current = Date.now();
          }
          if (fullDays > quickDays) {
            // Let the WebView finish painting stage 1 before handing it
            // ~3,000 more bars — they'd otherwise land mid-render.
            if (quickHasBars) await new Promise((r) => setTimeout(r, STAGE2_DELAY_MS));
            if (dead) return;
            try {
              const rest = await postHistory(ticker, { interval, start: addDays(end, -fullDays), end: quickStart,
                ...(extendedHours ? { extended_hours: true } : {}) }, ctrl.signal);
              if (!dead) setBars((prev) => (prev ? mergeHistory(prev, rest) : rest));
            } catch (e) {
              // Candles are already up — a failed backfill must not flip the
              // chart to its error state; pan-back loadMore() retries it.
              if (!quickHasBars) throw e;
            }
          }
          if (dead) return;
          if (!quickHasBars && fullDays <= quickDays) setBars(quick);
          setIsLoading(false);
          loadedKey.current = key;
          lastPollSuccessAt.current = Date.now();
        } else {
          // Daily+ bars: a windowed fetch one range tier up (see
          // DAILY_INITIAL_DAYS), which loadMore() then extends to the left.
          const iv = interval ?? DEFAULT_INTERVAL[period];
          const end = addDays(etToday(), 1);
          const days = Math.min(DAILY_INITIAL_DAYS[period] ?? 365, WINDOW_CAP_DAYS[iv] ?? 3650);
          const data = await postHistoryRetry(ticker, { interval: iv, start: addDays(end, -days), end }, ctrl.signal);
          if (!dead) {
            setBars(data);
            setIsLoading(false);
            loadedKey.current = key;
          }
        }
      } catch {
        // Only `dead` means "superseded, ignore". postHistory's own 20s
        // timeout also surfaces as an AbortError — treating that as a
        // cancellation (the old name check) left isLoading stuck true and
        // the chart spinning forever on a slow/cold request.
        if (!dead) {
          setIsError(true);
          setIsLoading(false);
        }
      }
    })();
    return () => {
      dead = true;
      ctrl.abort();
    };
  }, [enabled, ticker, period, interval, intraday, extendedHours, currentKey]);

  // ── Backfill ──────────────────────────────────────────────────────
  const loadMore = useCallback(() => {
    const s = live.current;
    if (!enabled || !interval || s.loadingMore || s.exhausted || !s.bars?.dates?.length) return;
    const myGen = gen.current;
    setLoadingMore(true);
    (async () => {
      try {
        const oldest = s.bars!.dates[0].slice(0, 10);
        const chunk = BACKFILL_DAYS[interval] ?? 55;
        const data = await postHistory(ticker, {
          interval,
          start: addDays(oldest, -chunk),
          end: oldest,
          ...(intraday && extendedHours ? { extended_hours: true } : {}),
        });
        // Ticker/period/interval moved on mid-flight: this window belongs to
        // the old one. Drop it — a 400 here must not mark the NEW ticker
        // exhausted, and its bars must not merge into the new series.
        if (myGen !== gen.current) return;
        if (!data.dates?.length) {
          setExhausted(true);
        } else {
          setBars((prev) => (prev ? mergeHistory(prev, data) : data));
        }
      } catch (e) {
        if (myGen !== gen.current) return;
        // 400 = past Yahoo's lookback cap (or bad window) → genuinely no
        // more history; stop asking. Anything else (network) just lets the
        // next pan retry.
        if (e instanceof HistoryHttpError && e.status === 400) setExhausted(true);
      } finally {
        // Always clear: a stuck `true` would block the new ticker's
        // backfills forever; a redundant `false` is harmless.
        setLoadingMore(false);
      }
    })();
  }, [enabled, intraday, ticker, interval, extendedHours]);

  // ── Live tail poll ────────────────────────────────────────────────
  useEffect(() => {
    if (!enabled || !pollMs || !intraday) return;
    const tick = async (catchUp = false) => {
      const s = live.current;
      // A stale-recovery reload owns the tail while it runs (see
      // recoveringRef) — even a catch-up tick skips: recovery is already
      // fetching the same window with retries, spinner already showing.
      if (!s.bars?.dates?.length || s.loadingMore || recoveringRef.current) return;
      const myGen = gen.current;
      const mySeq = ++tickSeq.current;
      if (catchUp) {
        catchUpSeq.current = mySeq;
        setCatchingUp(true);
      }
      try {
        // Only from the newest loaded bar's day (usually today, ~1-80 bars),
        // not a fixed 5-day window re-downloaded every 30s.
        const end = addDays(etToday(), 1);
        const start = s.bars.dates[s.bars.dates.length - 1].slice(0, 10);
        const data = await postHistory(ticker, { interval, start: start < end ? start : addDays(end, -1), end,
          ...(extendedHours ? { extended_hours: true } : {}) });
        // A ticker/period/interval switch mid-flight: don't merge the old
        // ticker's tail into the new ticker's chart.
        if (myGen !== gen.current) return;
        // Superseded by a newer tick (routine poll in flight when the nonce
        // bumped): the newer window is fresher — don't let this one win the
        // overlap.
        if (mySeq !== tickSeq.current) return;
        setBars((prev) => (prev ? mergeHistory(prev, data, true) : data));
        lastPollSuccessAt.current = Date.now();
      } catch {
        // No toast, no retry loop here: if failures persist, the
        // staleness clock (lastPollSuccessAt) trips stale → amber dot +
        // retried recovery reload. One failure heals at the next poll.
      } finally {
        if (catchUp && catchUpSeq.current === mySeq) setCatchingUp(false);
      }
    };
    // Catch up right away (no-op until bars exist) — on refocus the bars
    // were kept, so don't leave them a full interval stale. refreshNonce
    // re-runs this effect after a background gap, for the same reason — and
    // only that nonce-triggered tick reports itself as a catch-up, so the
    // routine 30s polls stay silent.
    const isCatchUp = refreshNonce !== prevNonce.current;
    prevNonce.current = refreshNonce;
    tick(isCatchUp);
    const id = setInterval(tick, pollMs);
    return () => clearInterval(id);
  }, [enabled, pollMs, ticker, interval, intraday, extendedHours, refreshNonce]);

  // ── Staleness detection + self-healing ──────────────────────────────
  // Dec 14, 2026: the 5m bars froze for ~25 min while the websocket
  // price line stayed current and the header dot stayed green — routine
  // poll failures were swallowed and the dot only reflected catch-up in
  // flight, never bar freshness. Now: a 5s check evaluates isChartStale;
  // stale flips the dot amber AND triggers a retried tail reload (the
  // same postHistoryRetry strength a ticker switch gets — switching
  // away and back was the manual workaround). While recovery runs the
  // dot spins; amber shows only between failed attempts, with a 30s
  // backoff so a dead network isn't hammered. Stale-triggered only —
  // never a full reload on foreground or load.
  useEffect(() => {
    if (!enabled || !intraday) return;
    const evaluate = (newestBarDate: string | null): boolean =>
      isChartStale({
        now: Date.now(),
        marketOpen: isOptionsSessionOpen(),
        lastPollSuccessAt: lastPollSuccessAt.current,
        newestBarDate,
        todayEt: etToday(),
        intervalMs: INTERVAL_MS[interval!] ?? 300_000,
      });

    const runRecovery = async () => {
      const s = live.current;
      if (!s.bars?.dates?.length) return;
      recoveringRef.current = true;
      setRecovering(true);
      const myRecovery = ++recoverySeq.current;
      const myGen = gen.current;
      // Claim the tail sequence like any tick, so merge ordering vs an
      // already-in-flight routine poll still resolves newest-wins.
      const mySeq = ++tickSeq.current;
      try {
        const end = addDays(etToday(), 1);
        const start = s.bars.dates[s.bars.dates.length - 1].slice(0, 10);
        const data = await postHistoryRetry(ticker, { interval, start: start < end ? start : addDays(end, -1), end,
          ...(extendedHours ? { extended_hours: true } : {}) });
        // Ticker/period/interval moved on, or a newer tail fetch started:
        // this window no longer belongs on screen.
        if (myGen !== gen.current || mySeq !== tickSeq.current) return;
        setBars((prev) => (prev ? mergeHistory(prev, data, true) : data));
        lastPollSuccessAt.current = Date.now();
        // Re-evaluate now rather than at the next 5s check, so a healed
        // chart goes straight spinner → green with no amber flash. The
        // tail window starts at the newest loaded bar's day, so the
        // incoming newest bar is the merged newest (empty = unchanged).
        const newest = data.dates?.length
          ? data.dates[data.dates.length - 1]
          : s.bars.dates[s.bars.dates.length - 1];
        setStale(evaluate(newest));
      } catch {
        // Retries exhausted — still stale. Amber shows; the backoff
        // below schedules the next attempt. No toast spam: the dot is
        // the surface.
      } finally {
        if (myRecovery === recoverySeq.current) {
          recoveringRef.current = false;
          setRecovering(false);
        }
        // Backoff gates the next attempt for THIS ticker — a recovery
        // superseded by a switch must not delay the new ticker's first.
        if (myGen === gen.current) {
          nextRecoveryAt.current = Date.now() + RECOVERY_BACKOFF_MS;
        }
      }
    };

    const check = () => {
      const s = live.current;
      // Bars from the previous key (switch in flight) must not evaluate
      // or recover against the new ticker.
      if (barsKey !== currentKey || !s.bars?.dates?.length) {
        setStale((prev) => (prev ? false : prev));
        return;
      }
      const isStale = evaluate(s.bars.dates[s.bars.dates.length - 1]);
      setStale((prev) => (prev === isStale ? prev : isStale));
      if (!isStale) {
        // Healed (recovery or a routine poll): the next stale episode
        // recovers immediately, no leftover backoff.
        nextRecoveryAt.current = 0;
        return;
      }
      if (recoveringRef.current || s.loadingMore || Date.now() < nextRecoveryAt.current) return;
      void runRecovery();
    };

    // Immediate check on enable/refocus — kept bars may already be
    // stale; don't leave them a full check interval under a green dot.
    check();
    const id = setInterval(check, 5_000);
    return () => clearInterval(id);
  }, [enabled, intraday, ticker, interval, extendedHours, barsKey, currentKey]);

  // ── Daily+ refresh on return ────────────────────────────────────────
  // The tail poll above only runs for intraday intervals, so a daily /
  // weekly / monthly chart has no poll — a refreshNonce bump (return after
  // >60s away) would otherwise leave its newest bar stale until the
  // history key changes. Re-fetch just the tail window and merge it in:
  // same shape as the tail poll, no spinner, no full reload. It reports
  // itself as a catch-up so the header live dot spins for it too.
  const prevDailyNonce = useRef(refreshNonce);
  useEffect(() => {
    if (!enabled || intraday) return;
    if (refreshNonce === prevDailyNonce.current) return;
    prevDailyNonce.current = refreshNonce;
    const s = live.current;
    if (!s.bars?.dates?.length) return;
    const iv = interval ?? DEFAULT_INTERVAL[period];
    const end = addDays(etToday(), 1);
    const start = s.bars.dates[s.bars.dates.length - 1].slice(0, 10);
    const myGen = gen.current;
    setCatchingUp(true);
    (async () => {
      try {
        const data = await postHistory(ticker, { interval: iv, start: start < end ? start : addDays(end, -1), end });
        if (myGen !== gen.current) return;
        setBars((prev) => (prev ? mergeHistory(prev, data) : data));
      } catch {
        /* next nonce bump retries */
      } finally {
        setCatchingUp(false);
      }
    })();
  }, [enabled, intraday, ticker, period, interval, refreshNonce]);

  const fresh = barsKey === currentKey;
  return {
    data: fresh ? bars : null,
    // Key just changed and the load effect hasn't run yet — report loading
    // rather than an idle, empty chart.
    isLoading: isLoading || (enabled && !!ticker && !fresh),
    isError,
    loadMore,
    loadingMore,
    exhausted,
    catchingUp,
    // Gated here as well as in the check: a blurred tab or a key switch
    // must never publish the previous state as this chart's staleness.
    stale: enabled && intraday && fresh ? stale : false,
    recovering,
  };
}
