/**
 * TVChart — TradingView lightweight-charts (v5) rendered inside a WebView.
 *
 * This is the spike replacement for the hand-rolled SVG AdvancedPriceChart:
 * TradingView's own open-source chart engine gives us kinetic pan/zoom,
 * crosshair, and canvas rendering for free, instead of reimplementing each
 * TradingView behavior by hand.
 *
 * Architecture:
 *  - mobile/assets/tvchart.html (built by scripts/build-tvchart-html.js)
 *    inlines the lightweight-charts standalone bundle + the chart bootstrap
 *    (scripts/tvchart-bootstrap.js), so the chart works fully offline.
 *  - S/R zone bands are drawn with the v5 PANE PRIMITIVES API (the
 *    documented tool for price-pinned decorations — not custom series).
 *  - Zone score pills are a DOM overlay inside the primitive layer: real
 *    HTML, so they're tappable (canvas can't do that). Taps postMessage
 *    back and the parent opens ZoneDetailSheet.
 *  - ORB/ORH/ORL + watch-zone edges are built-in price lines — one layout
 *    authority for axis labels, so the legacy "band % drawn over ORH"
 *    overlap can't happen.
 *
 * Not in the spike (see parent): infinite pan-back history loading (needs
 * a cursor-paginated history endpoint), watch-zone drag-to-edit, live
 * price streaming into the last bar.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { View, Text, StyleSheet, AppState } from 'react-native';
import { ChartSkeleton } from './ChartSkeleton';
import { WebView, WebViewMessageEvent } from 'react-native-webview';
import { useThemeColors } from '@/lib/useColorScheme';
import { useWatchZonesVisibility } from '@/hooks/useWatchZonesVisibility';
import { TVCHART_HTML } from './tvchart-html.generated';
import type { TickerHistoryData } from '@/common/types/blogPosts/ticker';
import {
  ChartAutoZone,
  ChartWatchZone,
  ChartReferenceLine,
  INVESTMENT_ZONE_COLOR,
} from './AdvancedPriceChart';
import { AUTO_ZONE_RESISTANCE_COLOR, AUTO_ZONE_SUPPORT_COLOR } from './autoZoneColors';
import type { OverlayLine, OverlayMarker, TradeOverlayFrame } from '@/lib/chartTradeOverlay';

// ── Bridge protocol ──────────────────────────────────────────────────
interface TVCandle { t: number; o: number; h: number; l: number; c: number; v: number }
export interface TVEmaOverlay { period: number; color: string; visible: boolean }
interface TVZoneBand {
  id: string; low: number; high: number; color: string; opacity: number; edgeOpacity: number; dashed: boolean;
  score?: number;
  /** Auto zones only — picks the pill's trend arrow. */
  kind?: 'resistance' | 'support';
  /** Band starts at this bar (unix s) instead of the left edge — ORB. */
  startTime?: number;
  /** Band ends at this bar instead of the right edge — ORB. */
  endTime?: number;
  /** Edge line color when it differs from the fill (ORB: teal fill, grey edges). */
  edgeColor?: string;
  /** Dashed line through the middle of the band (ORB midpoint). */
  midline?: boolean;
  /** Edge line width multiplier (selected alert line draws thicker). */
  edgeWidth?: number;
}
interface TVRefLine {
  price: number; color: string; title: string; dashed: boolean;
  lineWidth?: 1 | 2;
  /** false = axis label only (the band primitive already draws the line). */
  lineVisible?: boolean;
  /** Overrides `dashed` — legacy '2,3'-style dashes render as dots. */
  dotted?: boolean;
  /** Fold this price into the autoscaled y-range (like the legacy chart
   *  does for every reference line) so e.g. an EMA is never off-screen. */
  fitInScale?: boolean;
  /** Draw `title` as small plain text above the line instead of the
   *  built-in filled title box (technicals lines). */
  textLabel?: boolean;
  axisLabelVisible?: boolean;
}
/** Chart trade overlay line, colors resolved RN-side (see tradeOverlayMsg). */
interface TVTradeLine {
  key: string; kind: OverlayLine['kind']; label: string; price: number; color: string; labelText: string;
  style: OverlayLine['style']; width: 1 | 2; title: string; editable: boolean;
  deletable: boolean; stockLine: boolean;
}
/** Long-press chip state (inline exit lines §2) — sent on every change so
 *  the TP gray-out is never stale. */
export interface ExitChipState { open: boolean; tpAllowed: boolean }
/** RN → page: show the pending line + chips at a price (a line dragged
 *  across the current price, §1.3), or hide it after a saved chip. `id`
 *  makes each command fire once. */
export type PendingExitCommand = { id: number; show: true; price: number } | { id: number; show: false };
interface TVTradeMarker {
  key: string; label: string | null; count: string; pnlText: string;
  edge: string; toneColor: string; selected: boolean; sim: boolean; stale: boolean;
  summary: string | null;
}
/** The long-press sheet's dashed preview at the pressed price (§4.2). */
export interface TradePreviewLine { price: number; color: string; style: 'dashed' | 'dotted'; title: string }
interface TVTheme {
  background: string; text: string; textSecondary: string; grid: string;
  separator: string; crosshair: string; up: string; down: string;
}
type WVOutbound =
  | { type: 'init'; theme: TVTheme }
  | { type: 'setData'; candles: TVCandle[]; ohlc: boolean; fit: boolean; preserve?: boolean; visibleFrom?: number }
  /** Live-tick path: update the last bar and/or append one — no full reload. */
  | { type: 'updateBars'; bars: TVCandle[] }
  | { type: 'setZones'; auto: TVZoneBand[]; watch: TVZoneBand[]; bands: TVZoneBand[] }
  | { type: 'setRefLines'; lines: TVRefLine[] }
  | { type: 'setTradeOverlay'; lines: TVTradeLine[]; markers: TVTradeMarker[]; selectedKey: string | null;
      quote: TradeOverlayFrame['quote']; stopColor: string; tpColor: string;
      stock: number | null; direction: 'CALL' | 'PUT' | null }
  | { type: 'setPreviewLine'; line: TradePreviewLine | null }
  | { type: 'setExitChips'; open: boolean; tpAllowed: boolean; colors: { alert: string; tp: string; sl: string } }
  | { type: 'pendingExit'; show: boolean; price?: number }
  | { type: 'setEmaOverlays'; emas: TVEmaOverlay[] }
  | { type: 'setVwap'; visible: boolean }
  | { type: 'setHistoryExhausted'; exhausted: boolean }
  | { type: 'setOptions'; crosshair: boolean }
  | { type: 'setCountdown'; barSeconds: number | null }
  | { type: 'applyTheme'; theme: TVTheme };
type WVInbound =
  | { type: 'loaded' }
  | { type: 'ready' }
  | { type: 'requestMoreHistory' }
  /** The pending line's + chip was tapped at this price. */
  | { type: 'addAlert'; price: number }
  /** The pending line's TP / SL chip (blocked: TP tapped while grayed). */
  | { type: 'exitChip'; kind: 'tp' | 'sl'; price: number; blocked?: boolean }
  /** The pending line was dismissed (tap away / on it / a new press). */
  | { type: 'pendingDismiss' }
  /** × on the selected trade line. */
  | { type: 'tradeLineDelete'; key: string }
  | { type: 'zone-tap'; id: string; kind: 'auto' | 'watch' }
  /** A chart trade overlay marker was tapped. */
  | { type: 'tradeMarkerTap'; key: string }
  /** A trade line (TP/BE/SL) was tapped — select it. */
  | { type: 'tradeLineTap'; key: string; price: number }
  /** The selected line is being dragged ('move', per frame) / was let go ('end'). */
  | { type: 'tradeLineDrag'; key: string; price: number; phase: 'move' | 'end' }
  /** A pan/zoom, or a clean tap that missed every line. */
  | { type: 'chart-interact' }
  | { type: 'log'; message: string }
  | { type: 'error'; message: string };

export interface ChartLevelBand {
  id: string;
  low: number;
  high: number;
  color: string;
  tag?: { price: number; title: string };
}

export interface TVChartProps {
  data?: TickerHistoryData | null;
  isLoading?: boolean;
  autoZones?: ChartAutoZone[] | null;
  watchZones?: ChartWatchZone[] | null;
  orbRange?: { high: number; low: number } | null;
  showOrbRange?: boolean;
  sessionReferenceLines?: ChartReferenceLine[] | null;
  /** Technicals overlays from useChartSettings — VWAP, daily EMA-20/50,
   *  options walls. Already filtered by their own toggles. */
  referenceLines?: ChartReferenceLine[] | null;
  /** Tinted price bands with dashed edges, full width — e.g. a Morning Brief
   *  target zone, drawn like the Pick Detail Sheet's. `tag` adds a price-axis
   *  label (and keeps the band in the autoscaled range). */
  levelBands?: ChartLevelBand[] | null;
  /** The "Pre / post-market lines" setting — sessionReferenceLines are
   *  hidden unless this is on (same as AdvancedPriceChart). */
  showSessionLines?: boolean;
  livePrice?: number | null;
  /** Wall-clock ms of the last tick behind `livePrice` (from
   *  useChartLiveStream.priceAt / MarketStreamContext.livePricesAt), or
   *  null when no tick has arrived yet. The forming bar gates on it: a
   *  tick older than FORMING_BAR_FRESH_MS during market hours is stale
   *  and never seeds the forming bar (Dec 7: the $721.69 tick survived
   *  backgrounding and re-seeded the forming bar on reopen). Callers
   *  that omit it get no forming bar at all — pass the timestamp
   *  alongside the price. */
  livePriceAt?: number | null;
  onAutoZoneTap?: (zone: ChartAutoZone) => void;
  onWatchZoneTap?: (zone: ChartWatchZone) => void;
  /** This alert line draws highlighted (thicker, full opacity) — the one
   *  whose pill is open. */
  selectedWatchZoneId?: string | null;
  /** Any pan/zoom, or a tap that didn't hit a line — e.g. to dismiss a pill. */
  onChartInteract?: () => void;
  /** Changing identity (ticker/period) refits the viewport. */
  resetKey?: string;
  /** Timeframe EMA overlays — computed in-page from the loaded bars. */
  emas?: TVEmaOverlay[] | null;
  /** Chart style setting, already resolved to the period's default when
   *  unset. 'line' draws a close line even when OHLC data exists. */
  mode?: 'candle' | 'line';
  /** "Data points" setting — off hides the press-and-hold crosshair. */
  crosshair?: boolean;
  /** Initial viewport width in seconds (the date range is only the initial
   *  viewport now that history lazy-loads). Applied on fit. */
  visibleSeconds?: number;
  /** Fired when the user pans near the oldest loaded bar — backfill more. */
  onRequestMoreHistory?: () => void;
  /** No older history exists — stop asking the page to request it. */
  historyExhausted?: boolean;
  /** Long-press (press-and-hold) on the chart resolved to this price —
   *  the caller offers a "set crossing alert here" action. */
  onAddAlertAtPrice?: (price: number) => void;
  /** Chart trade overlay (display only) — lines + current-price marker(s)
   *  for the open trade(s) on this ticker. Already cadence-gated by
   *  useTradeOverlay: every change here is a deliberate redraw. */
  tradeOverlay?: TradeOverlayFrame | null;
  onTradeMarkerPress?: (key: string) => void;
  /** The selected trade line (thicker, with a drag handle), by OverlayLine.key. */
  selectedTradeLineKey?: string | null;
  onTradeLineTap?: (key: string, price: number) => void;
  onTradeLineDrag?: (key: string, price: number, phase: 'move' | 'end') => void;
  /** Long-press sheet preview line; null when no sheet is open. */
  previewLine?: TradePreviewLine | null;
  /** The open trade's side — drag relabel of stock lines (TP ↔ SL). */
  tradeDirection?: 'CALL' | 'PUT' | null;
  /** Which chips the long-press shows (inline exit lines §1.1, §3). */
  exitChips?: ExitChipState | null;
  pendingExit?: PendingExitCommand | null;
  onExitChip?: (kind: 'tp' | 'sl', price: number, blocked: boolean) => void;
  onPendingDismiss?: () => void;
  onTradeLineDelete?: (key: string) => void;
  style?: any;
}

/** '#30D158' / 'rgb(…)' + alpha → an rgba() string (1 = unchanged). */
function withAlpha(color: string, a: number): string {
  if (a >= 1) return color;
  const hex = /^#([0-9a-f]{6})$/i.exec(color);
  if (hex) {
    const n = parseInt(hex[1], 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
  }
  const rgb = /^rgba?\(([^)]+)\)$/i.exec(color);
  if (rgb) {
    const [r, g, b, a0] = rgb[1].split(',').map(x => parseFloat(x));
    return `rgba(${r},${g},${b},${(Number.isFinite(a0) ? a0 : 1) * a})`;
  }
  return color;
}

// Auto zones stay deliberately quiet (fill 0.03-0.08, faint edges) so the
// ORB box is always the dominant shaded region on the chart.
// Legacy SVG dash pattern ('2,3', '5,3', …) → price-line style: a short
// first segment reads as dots, anything else as dashes; no pattern = dashed
// (AdvancedPriceChart's default is '4,4').
const refLineStyle = (dash?: string) => {
  const seg = dash ? parseFloat(dash) : NaN;
  return { dashed: true, dotted: isFinite(seg) && seg <= 2 };
};

const zoneOpacityForScore = (score: number) =>
  0.03 + (Math.max(0, Math.min(100, score)) / 100) * 0.05;

// TradingView's own default palette — candles, volume, ORB box.
const TV_UP = '#089981';
const TV_DOWN = '#F23645';
const TV_ORB_EDGE = '#B2B5BE';

/** Bar length per history interval — drives live-candle bucketing. */
const INTERVAL_SECONDS: Record<string, number> = { '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600 };
const SESSION_OPEN_MIN = 9 * 60 + 30;
/** Live ticks are coalesced to at most one per this many ms (see tickPrice). */
const TICK_MIN_MS = 500;
/** How old a tick may be before the forming bar stops trusting it. During
 *  market hours the stream publishes at most every 500ms, so a tick older
 *  than this is a stale survivor of backgrounding, not a live price (Dec 7:
 *  the $721.69 tick lived on after the app was backgrounded and re-seeded
 *  the forming bar on reopen, painting a big green candle that corrected
 *  to $719.80 seconds later when the socket reconnected). */
export const FORMING_BAR_FRESH_MS = 10_000;
const SESSION_CLOSE_MIN = 16 * 60;

/** ET calendar date + minute-of-day + second-of-day for a unix time.
 *  Cached: the ORB scan runs over every bar on each history change, and
 *  Intl formatting is far too slow to call thousands of times in a row. */
const etCache = new Map<number, { date: string; mins: number; secs: number; weekday: string }>();
function etParts(t: number) {
  const hit = etCache.get(t);
  if (hit) return hit;
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, weekday: 'short',
  }).formatToParts(new Date(t * 1000));
  const get = (k: string) => parts.find(p => p.type === k)?.value ?? '';
  const hh = Number(get('hour')) % 24;
  const mm = Number(get('minute'));
  const ss = Number(get('second'));
  const v = {
    date: `${get('year')}-${get('month')}-${get('day')}`,
    mins: hh * 60 + mm,
    secs: hh * 3600 + mm * 60 + ss,
    weekday: get('weekday'),
  };
  if (etCache.size > 50_000) etCache.clear();
  etCache.set(t, v);
  return v;
}

/** History with the live bar folded onto its tail (replacing the bar at the
 *  same time, or appended). Cold path only — runs on history changes. */
function withLiveTail(bars: TVCandle[], tail: TVCandle | null): TVCandle[] {
  if (!tail || !bars.length) return bars;
  const last = bars[bars.length - 1];
  if (tail.t < last.t) return bars;
  if (tail.t === last.t) return [...bars.slice(0, -1), tail];
  return [...bars, tail];
}

/** Initial viewport start (unix s) — only computed when a fit is sent.
 *  1D on intraday bars frames the latest bar's trading day (from its first
 *  bar, premarket included) instead of a rolling 24h that starts in the
 *  middle of yesterday — with a ~30-bar floor so an early-morning chart
 *  isn't three stretched candles. */
function initialVisibleFrom(candles: TVCandle[], visibleSeconds?: number, barSec?: number): number | undefined {
  if (!visibleSeconds || !candles.length) return undefined;
  const last = candles[candles.length - 1];
  if (visibleSeconds <= 86_400 && barSec) {
    const day = etParts(last.t).date;
    let i = candles.length - 1;
    while (i > 0 && etParts(candles[i - 1].t).date === day) i--;
    return Math.min(candles[i].t, last.t - 30 * barSec);
  }
  return last.t - visibleSeconds;
}

/** One ET trading day's opening-range stats for the ORB boxes. */
interface OrbDay {
  date: string;
  hi: number;
  lo: number;
  /** First bar at/after 09:45 — the box starts here once the range is set. */
  startT?: number;
  /** First 09:30–09:45 bar — a still-forming box starts here. */
  formStartT?: number;
  lastT: number;
}
const newOrbDay = (date: string): OrbDay => ({ date, hi: -Infinity, lo: Infinity, lastT: 0 });
function foldOrbBar(d: OrbDay, c: TVCandle) {
  const { mins } = etParts(c.t);
  if (mins >= 570 && mins < 585) {
    if (c.h > d.hi) d.hi = c.h;
    if (c.l < d.lo) d.lo = c.l;
    if (d.formStartT === undefined) d.formStartT = c.t;
  }
  if (mins >= 585 && d.startT === undefined) d.startT = c.t;
  if (c.t > d.lastT) d.lastT = c.t;
}

export function TVChart({
  data, isLoading, autoZones, watchZones, orbRange, showOrbRange,
  sessionReferenceLines, referenceLines, levelBands, showSessionLines, onAutoZoneTap, onWatchZoneTap, resetKey, emas, mode, crosshair = true, style,
  visibleSeconds, onRequestMoreHistory, historyExhausted, onAddAlertAtPrice, livePrice, livePriceAt,
  selectedWatchZoneId, onChartInteract, tradeOverlay, onTradeMarkerPress,
  selectedTradeLineKey, onTradeLineTap, onTradeLineDrag, previewLine,
  tradeDirection, exitChips, pendingExit, onExitChip, onPendingDismiss, onTradeLineDelete,
}: TVChartProps) {
  const colors = useThemeColors();
  const { visible: showWatchZones } = useWatchZonesVisibility();
  const webViewRef = useRef<WebView>(null);
  const readyRef = useRef(false);
  const queueRef = useRef<WVOutbound[]>([]);
  const [htmlReady, setHtmlReady] = useState(false);
  const [chartReady, setChartReady] = useState(false);
  // Bumped on every page (re)load so the handshake watchdog re-arms.
  const [reloadNonce, setReloadNonce] = useState(0);
  const watchdogReloads = useRef(0);
  // The page has posted `loaded` since the last (re)load — it's alive, just
  // possibly late with `ready`; the watchdog re-sends `init` instead of
  // reloading it.
  const loadedSeenRef = useRef(false);
  const [pageError, setPageError] = useState<string | null>(null);
  const prevResetKey = useRef<string | undefined>(undefined);
  // Long-press price from the page — shows the "set alert here" pill until
  // tapped, dismissed, or replaced by a newer long-press.
  const onAddAlertRef = useRef(onAddAlertAtPrice);
  onAddAlertRef.current = onAddAlertAtPrice;
  const onChartInteractRef = useRef(onChartInteract);
  onChartInteractRef.current = onChartInteract;
  const onTradeMarkerPressRef = useRef(onTradeMarkerPress);
  onTradeMarkerPressRef.current = onTradeMarkerPress;
  const onTradeLineTapRef = useRef(onTradeLineTap);
  onTradeLineTapRef.current = onTradeLineTap;
  const onTradeLineDragRef = useRef(onTradeLineDrag);
  onTradeLineDragRef.current = onTradeLineDrag;
  const onExitChipRef = useRef(onExitChip);
  onExitChipRef.current = onExitChip;
  const onPendingDismissRef = useRef(onPendingDismiss);
  onPendingDismissRef.current = onPendingDismiss;
  const onTradeLineDeleteRef = useRef(onTradeLineDelete);
  onTradeLineDeleteRef.current = onTradeLineDelete;

  // The chart HTML is bundled as a TS string (generated by
  // scripts/build-tvchart-html.js) — no expo-asset, no file:// URLs, no
  // native modules beyond the already-installed webview.
  useEffect(() => {
    console.log('[TVChart] bundled html length:', TVCHART_HTML.length);
    setHtmlReady(true);
  }, []);

  const theme: TVTheme = useMemo(() => ({
    background: colors.background,
    text: colors.text,
    textSecondary: colors.textSecondary,
    grid: colors.separator,
    separator: colors.separator,
    crosshair: colors.textTertiary,
    up: TV_UP,
    down: TV_DOWN,
  }), [colors]);

  // Overlay messages (zones, lines, EMAs, theme…) are re-derived on every
  // live tick; skip ones identical to the last of their type so the page
  // isn't rebuilding price lines every second. Bar data is never deduped.
  const lastSentJson = useRef<Record<string, string>>({});
  const send = useCallback((msg: WVOutbound) => {
    if (msg.type !== 'setData' && msg.type !== 'updateBars' && msg.type !== 'init') {
      const json = JSON.stringify(msg);
      if (lastSentJson.current[msg.type] === json) return;
      lastSentJson.current[msg.type] = json;
    }
    if (!readyRef.current || !webViewRef.current) {
      // Queue until the page script has loaded; flushed after init.
      queueRef.current.push(msg);
      return;
    }
    webViewRef.current.postMessage(JSON.stringify(msg));
  }, []);

  const flush = useCallback(() => {
    const q = queueRef.current;
    queueRef.current = [];
    for (const m of q) webViewRef.current?.postMessage(JSON.stringify(m));
  }, []);

  // ── Data ───────────────────────────────────────────────────────────
  const baseCandles: TVCandle[] | null = useMemo(() => {
    if (!data?.dates?.length || !data.prices?.length) return null;
    const n = Math.min(data.dates.length, data.prices.length);
    const hasOhlc = !!data.opens && !!data.highs && !!data.lows;
    const out: TVCandle[] = [];
    for (let i = 0; i < n; i++) {
      const t = Math.floor(new Date(data.dates[i]).getTime() / 1000);
      if (!isFinite(t)) continue;
      const c = data.prices[i];
      out.push({
        t,
        o: hasOhlc ? data.opens![i] : c,
        h: hasOhlc ? data.highs![i] : c,
        l: hasOhlc ? data.lows![i] : c,
        c,
        v: data.volumes?.[i] ?? 0,
      });
    }
    return out;
  }, [data]);

  // ── Live candle ────────────────────────────────────────────────────
  // Streamed price ticks build the forming bar between history polls, like
  // TradingView: a tick inside the latest bar's interval moves its close
  // (stretching high/low); a tick past it opens a new bar. Regular session
  // only (09:30-16:00 ET, weekdays) — the candles are regular-session bars,
  // so pre/post-market ticks would distort them. Daily bars take ticks into
  // today's bar once the poll/history has it.
  const barSec = data?.interval ? INTERVAL_SECONDS[data.interval] : undefined;
  const isDailyBars = data?.interval === '1d';
  // The forming bar is tied to the series it was seeded from (key +
  // interval). Before, a bar seeded from the previous ticker's last candle
  // survived the switch — the new ticker's history then landed on the same
  // time bucket and inherited its high/low (IWM's candle reaching SPY's
  // $774), blowing out the price scale.
  const liveKey = `${resetKey ?? ''}|${data?.interval ?? ''}`;
  const [liveBar, setLiveBar] = useState<(TVCandle & { k: string }) | null>(null);

  // Ticks are coalesced to at most one per TICK_MIN_MS (trailing value
  // kept): the stream can deliver ~4/s, but a candle moving 2×/s reads as
  // live, and every processed tick re-runs the bar/ORB/overlay chain on the
  // JS thread (polling audit 2026-10-07, phone thermal).
  const [tickPrice, setTickPrice] = useState<number | null | undefined>(livePrice);
  const lastTickAt = useRef(0);
  const pendingTick = useRef<number | null | undefined>(undefined);
  const tickTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    const now = Date.now();
    const wait = lastTickAt.current + TICK_MIN_MS - now;
    if (wait <= 0) {
      lastTickAt.current = now;
      setTickPrice(livePrice);
      return;
    }
    pendingTick.current = livePrice;
    if (!tickTimer.current) {
      tickTimer.current = setTimeout(() => {
        tickTimer.current = null;
        lastTickAt.current = Date.now();
        setTickPrice(pendingTick.current);
      }, wait);
    }
  }, [livePrice]);
  useEffect(() => () => { if (tickTimer.current) clearTimeout(tickTimer.current); }, []);

  useEffect(() => {
    // Not before the chart exists: the forming bar catches up from the next
    // tick, and ticks during the handshake only compete with it for the JS
    // thread.
    if (!chartReady) return;
    // No fresh tick (stream down / backgrounded / not yet connected): never
    // paint a forming bar from a stale price — show only completed bars
    // (lastBar falls back to baseLast). Clear any forming bar a stale tick
    // seeded, so it can't linger on the fresh history after a foreground
    // (liveTail would otherwise keep folding it onto the new last bar —
    // Dec 7: the $721.69 tick re-seeded the forming bar on reopen).
    const fresh =
      tickPrice != null && isFinite(tickPrice) && tickPrice > 0 &&
      livePriceAt != null && Date.now() - livePriceAt <= FORMING_BAR_FRESH_MS;
    if (!fresh || !baseCandles?.length) {
      setLiveBar(prev => (prev && prev.k === liveKey ? null : prev));
      return;
    }
    if (!barSec && !isDailyBars) return;
    const now = Math.floor(Date.now() / 1000);
    const et = etParts(now);
    if (et.weekday === 'Sat' || et.weekday === 'Sun') return;
    if (et.mins < SESSION_OPEN_MIN || et.mins >= SESSION_CLOSE_MIN) return;
    const baseLast = baseCandles[baseCandles.length - 1];
    let bucket: number;
    if (barSec) {
      const sinceOpen = et.secs - SESSION_OPEN_MIN * 60;
      bucket = now - (sinceOpen % barSec);
    } else {
      // Daily: only extend today's bar, never invent one.
      if (etParts(baseLast.t).date !== et.date) return;
      bucket = baseLast.t;
    }
    const p = tickPrice;
    const k = liveKey;
    setLiveBar(prev => {
      if (bucket < baseLast.t) return null; // history already past this bar
      if (prev && prev.k === k && prev.t === bucket) {
        return { ...prev, h: Math.max(prev.h, p), l: Math.min(prev.l, p), c: p };
      }
      if (bucket === baseLast.t) {
        return { ...baseLast, h: Math.max(baseLast.h, p), l: Math.min(baseLast.l, p), c: p, k };
      }
      return { t: bucket, o: p, h: p, l: p, c: p, v: 0, k };
    });
  }, [chartReady, tickPrice, livePriceAt, baseCandles, barSec, isDailyBars, liveKey]);

  // ── Hot path vs. cold path ─────────────────────────────────────────
  // Like TradingView, a tick must only move the forming bar. Everything
  // derived from the full series (the merged candle array, the per-day ORB
  // scan, the initial viewport) depends on `baseCandles` — history, which
  // changes on load/poll/backfill — never on the live bar. Deriving them
  // from history+live rebuilt a ~3,000-bar array and rescanned every bar on
  // each tick: megabytes/sec of garbage, a pegged JS thread, a hot phone.
  const liveBarValid = liveBar && liveBar.k === liveKey ? liveBar : null;
  // The live bar folded onto history's tail — the bar to draw at the right
  // edge, or null when history is already past it. O(1) per tick.
  const liveTail: TVCandle | null = useMemo(() => {
    if (!baseCandles?.length || !liveBarValid) return null;
    const last = baseCandles[baseCandles.length - 1];
    if (liveBarValid.t < last.t) return null;
    if (liveBarValid.t === last.t) {
      // Keep the poll's volume and the wider of the two high/low.
      return { ...last, h: Math.max(last.h, liveBarValid.h), l: Math.min(last.l, liveBarValid.l), c: liveBarValid.c };
    }
    const { k: _k, ...bar } = liveBarValid;
    return bar;
  }, [baseCandles, liveBarValid]);
  const liveTailRef = useRef(liveTail);
  liveTailRef.current = liveTail;
  const baseLast = baseCandles?.length ? baseCandles[baseCandles.length - 1] : null;
  const lastBar = liveTail ?? baseLast;
  const ohlc = !!(data?.opens && data?.highs && data?.lows) && mode !== 'line';

  // Fit the viewport exactly once per resetKey — on the first setData that
  // carries the NEW key's own candles. A render-time
  // `prevResetKey.current !== resetKey` check is true for a single render:
  // on mount that's the render where chartReady is still false, and on a
  // period/interval change it's the render still showing the old key's
  // candles — so the fit request always died before any setData could carry
  // it. The pending flag survives until the setData effect actually sends.
  const fitPending = useRef(true);
  const baseAtKeyChange = useRef<TVCandle[] | null>(null);
  const prevFirstT = useRef<number | null>(null);
  useEffect(() => {
    if (prevResetKey.current !== resetKey) {
      prevResetKey.current = resetKey;
      fitPending.current = true;
      baseAtKeyChange.current = baseCandles;
      prevFirstT.current = null;
    }
  });
  // Backfill detection: same key, first candle got older (bars were
  // prepended on the left). A live poll appends on the right instead.
  const isBackfill =
    !!baseCandles?.length && prevFirstT.current != null && baseCandles[0].t < prevFirstT.current;

  // Full setData only when the history itself changed (load, poll,
  // backfill, ticker/range switch, style); the live bar rides along. Ticks
  // go through the effect below as a one-bar 'updateBars'.
  const sentRef = useRef<{ base: TVCandle[] | null; ohlc: boolean; key?: string; ready: boolean; tail?: TVCandle | null }>({ base: null, ohlc: false, ready: false });
  useEffect(() => {
    if (!chartReady || !baseCandles?.length) return;
    const prev = sentRef.current;
    const historyChanged = !prev.ready || prev.base !== baseCandles || prev.ohlc !== ohlc || prev.key !== resetKey;
    if (!historyChanged) return;
    const tail = liveTailRef.current;
    sentRef.current = { base: baseCandles, ohlc, key: resetKey, ready: true, tail };
    // A 30s tail poll only rewrites the forming bar and appends a few new
    // ones. Re-sending the whole series for that (~3,000 bars stringified,
    // bridged, re-set and re-rendered every 30s) was the steady-state cost
    // while watching a chart — send just the tail as an incremental update.
    const pb = prev.base;
    const tailOnly =
      prev.ready && !!pb?.length &&
      prev.ohlc === ohlc && prev.key === resetKey &&
      baseCandles[0].t === pb[0].t &&
      baseCandles.length >= pb.length && baseCandles.length - pb.length <= 30 &&
      baseCandles[pb.length - 1].t === pb[pb.length - 1].t;
    if (tailOnly) {
      send({ type: 'updateBars', bars: withLiveTail(baseCandles.slice(pb!.length - 1), tail) });
      return;
    }
    const candles = withLiveTail(baseCandles, tail);
    // First setData carrying this key's own candles → frame it. While the
    // previous key's candles are still on screen (or on a backfill), send
    // without fit so the incoming range — not the outgoing one — gets
    // framed, and backfilled bars shift the view instead of refitting it.
    const fit = fitPending.current && baseCandles !== baseAtKeyChange.current;
    if (fit) fitPending.current = false;
    send({
      type: 'setData', candles, ohlc, fit, preserve: !fit && isBackfill,
      visibleFrom: fit ? initialVisibleFrom(candles, visibleSeconds, barSec) : undefined,
    });
  }, [chartReady, baseCandles, ohlc, isBackfill, resetKey, visibleSeconds, barSec, send]);

  // Hot path: a tick moved the forming bar (or opened a new one) — send that
  // one bar. A history change in the same commit already sent it above.
  useEffect(() => {
    if (!chartReady || !liveTail) return;
    const prev = sentRef.current;
    if (!prev.ready || prev.base !== baseCandles || prev.tail === liveTail) return;
    sentRef.current = { ...prev, tail: liveTail };
    send({ type: 'updateBars', bars: [liveTail] });
  }, [chartReady, liveTail, baseCandles, send]);
  // A page reload re-sends everything as a full setData.
  useEffect(() => { if (!chartReady) sentRef.current = { base: null, ohlc: false, ready: false }; }, [chartReady]);

  useEffect(() => {
    if (baseCandles?.length) prevFirstT.current = baseCandles[0].t;
  });

  // ── Zones → primitive bands ────────────────────────────────────────
  const autoBands: TVZoneBand[] = useMemo(() => (autoZones ?? []).map(z => ({
    id: z.id, low: z.low, high: z.high, score: z.score, kind: z.type,
    color: z.type === 'resistance' ? AUTO_ZONE_RESISTANCE_COLOR : AUTO_ZONE_SUPPORT_COLOR,
    opacity: zoneOpacityForScore(z.score), edgeOpacity: 0.25, dashed: false,
  })), [autoZones]);

  const watchBands: TVZoneBand[] = useMemo(() => (showWatchZones ? watchZones ?? [] : []).map(z => {
    // Tracked prices are white (theme text) — never green/red, so they
    // can't be mistaken for the live last-price line/tag.
    const color = z.zoneType === 'investment' ? INVESTMENT_ZONE_COLOR : colors.text;
    const selected = z.id === selectedWatchZoneId;
    return {
      id: z.id, low: z.low, high: z.high, color,
      opacity: selected ? 0.14 : 0.06, edgeOpacity: selected ? 1 : 0.9,
      dashed: z.status === 'watching' && !selected, edgeWidth: selected ? 2.5 : 1,
    };
  }), [showWatchZones, watchZones, colors, selectedWatchZoneId]);

  // Per-day ORB boxes (TradingView-style context): for each trading day in
  // intraday data, the 09:30–09:45 ET high/low becomes a box from the first
  // 09:45 bar to the day's last bar. Today's box prefers the backend's
  // orbRange (1-min precision) when available. On daily+ bars there's no
  // intraday data, so only today's backend box is drawn.
  // The full scan runs on history only; a tick folds the live bar into
  // the last day's stats (O(days), not O(bars)).
  const orbDays = useMemo(() => {
    if (!showOrbRange || !baseCandles?.length) return null;
    const intraday = baseCandles.length >= 2 && (baseCandles[1].t - baseCandles[0].t) < 86400;
    const days: OrbDay[] = [];
    if (intraday) {
      for (const c of baseCandles) {
        const date = etParts(c.t).date;
        let d = days[days.length - 1];
        if (!d || d.date !== date) { d = newOrbDay(date); days.push(d); }
        foldOrbBar(d, c);
      }
    }
    return { intraday, days };
  }, [showOrbRange, baseCandles]);

  // A tick can only change the ORB boxes by opening a new bar (today's box
  // end moves) or, during 09:30–09:45, by moving the forming range's
  // high/low. Key on exactly that, so most ticks don't rebuild every day's
  // box (and the ref lines that read them) just to send nothing.
  const orbTailKey = (() => {
    if (!liveTail) return '';
    const mins = etParts(liveTail.t).mins;
    const forming = mins >= 570 && mins < 585;
    return forming ? `${liveTail.t}|${liveTail.h}|${liveTail.l}` : `${liveTail.t}`;
  })();
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const orbTail = useMemo(() => liveTail, [orbTailKey]);
  const lastBarT = lastBar?.t ?? null;

  const orbBands: TVZoneBand[] = useMemo(() => {
    if (!orbDays || lastBarT == null) return [];
    const box = (id: string, low: number, high: number, startTime: number | undefined, endTime: number | undefined): TVZoneBand => ({
      id, low, high, startTime, endTime,
      color: TV_UP, opacity: 0.18, edgeColor: TV_ORB_EDGE, edgeOpacity: 0.75,
      dashed: false, midline: true,
    });
    if (!orbDays.intraday) {
      if (!orbRange) return [];
      return [box('__orb__', orbRange.low, orbRange.high, undefined, lastBarT)];
    }
    let days = orbDays.days;
    if (orbTail) {
      const date = etParts(orbTail.t).date;
      const tail = days[days.length - 1];
      const d = tail && tail.date === date ? { ...tail } : newOrbDay(date);
      foldOrbBar(d, orbTail);
      days = tail && tail.date === date ? [...days.slice(0, -1), d] : [...days, d];
    }
    const todayKey = etParts(lastBarT).date;
    const bands: TVZoneBand[] = [];
    for (const d of days) {
      if (d.hi === -Infinity) continue;
      if (d.startT === undefined) {
        // Still forming (09:30-09:45, today only): a box over the bars so
        // far that grows with every tick, like TradingView's live ORB.
        if (d.date === todayKey) {
          bands.push(box(`__orb__${d.date}`, d.lo, d.hi, d.formStartT, d.lastT));
        }
        continue;
      }
      let high = d.hi, low = d.lo;
      if (d.date === todayKey && orbRange) { high = orbRange.high; low = orbRange.low; }
      bands.push(box(`__orb__${d.date}`, low, high, d.startT, d.lastT));
    }
    return bands;
  }, [orbDays, orbRange, orbTail, lastBarT]);

  // Level bands: 10% fill, dashed edges at 70% — the Pick Detail Sheet's
  // target-zone look (SetupChart).
  const levelZoneBands: TVZoneBand[] = useMemo(() => (levelBands ?? []).map(b => ({
    id: `__level__${b.id}`, low: Math.min(b.low, b.high), high: Math.max(b.low, b.high),
    color: b.color, opacity: 0.1, edgeOpacity: 0.7, dashed: true,
  })), [levelBands]);

  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setZones', auto: autoBands, watch: watchBands, bands: [...orbBands, ...levelZoneBands] });
  }, [chartReady, autoBands, watchBands, orbBands, levelZoneBands, send]);

  // ── Reference lines (ORB edges, session lines) ─────────────────────
  const lastBarDate = lastBarT != null ? etParts(lastBarT).date : null;
  const refLines: TVRefLine[] = useMemo(() => {
    const lines: TVRefLine[] = [];
    // ORH/ORL axis tags follow today's box (live while it forms); daily
    // bars, with no intraday box, fall back to the backend range.
    const todayBox = orbBands.length ? orbBands[orbBands.length - 1] : null;
    const orbTag = todayBox && lastBarDate && todayBox.id === `__orb__${lastBarDate}`
      ? { high: todayBox.high, low: todayBox.low }
      : orbRange;
    if (showOrbRange && orbTag) {
      // The box primitive draws the ORB lines; these are axis tags only.
      lines.push({ price: orbTag.high, color: TV_ORB_EDGE, title: 'ORH', dashed: false, lineVisible: false });
      lines.push({ price: orbTag.low, color: TV_ORB_EDGE, title: 'ORL', dashed: false, lineVisible: false });
    }
    if (showSessionLines) {
      for (const l of sessionReferenceLines ?? []) {
        lines.push({ price: l.price, color: l.color ?? colors.textSecondary, title: l.label, ...refLineStyle(l.dash) });
      }
    }
    for (const l of referenceLines ?? []) {
      // VWAP is drawn as a dynamic session series in-page (setVwap) instead
      // of the backend's straight price line — skip it here.
      if (l.label === 'VWAP') continue;
      lines.push({
        price: l.price, color: l.color ?? colors.textSecondary, title: l.label,
        ...refLineStyle(l.dash), fitInScale: true, textLabel: true,
      });
    }
    // Level band tags: axis label only (the band draws its own edges).
    for (const b of levelBands ?? []) {
      if (b.tag) {
        lines.push({ price: b.tag.price, color: b.color, title: b.tag.title, dashed: false, lineVisible: false, fitInScale: true });
      }
    }
    // Watch levels: price-axis tag per edge. The band primitive already
    // draws the dashed/solid line, so these are label-only.
    for (const b of watchBands) {
      lines.push({ price: b.high, color: b.color, title: '', dashed: false, lineVisible: false });
      if (b.low !== b.high) {
        lines.push({ price: b.low, color: b.color, title: '', dashed: false, lineVisible: false });
      }
    }
    return lines;
  }, [showOrbRange, orbRange, orbBands, lastBarDate, showSessionLines, sessionReferenceLines, referenceLines, levelBands, watchBands, colors]);

  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setRefLines', lines: refLines });
  }, [chartReady, refLines, send]);

  // ── Chart trade overlay ───────────────────────────────────────────
  // Trade lines are their own price-line layer in-page (never mixed into
  // setRefLines), so moving them never rebuilds candles, EMAs or VWAP.
  const tradeOverlayMsg = useMemo(() => {
    const f = tradeOverlay;
    // A rung that sold stays green with ✓ TP (spec §4.4) — never greyed.
    const lineColor = (l: OverlayLine) =>
      l.hit ? colors.success
        : l.muted ? colors.textTertiary : l.kind === 'SL' ? colors.error : l.kind === 'BE' ? colors.textSecondary : colors.success;
    // Opacity is the line's alpha (inline exit lines §9) — it composes with
    // muting (a muted line is a dimmed tertiary, not dimmed green/red).
    const lines: TVTradeLine[] = (f?.lines ?? []).map((l) => ({
      key: l.key, kind: l.kind, label: l.label, editable: l.editable, price: l.price,
      color: withAlpha(lineColor(l), l.opacity ?? 1),
      labelText: (l.kind === 'BE' || l.muted) && !l.hit ? colors.background : '#0A0B0F',
      style: l.style, width: (l.kind === 'BE' && l.style === 'solid') || l.hit ? 2 : 1, title: l.title,
      deletable: !!l.deletable, stockLine: !!l.stockLine,
    }));
    const tone = (m: OverlayMarker) =>
      m.tone === 'up' ? colors.success : m.tone === 'down' ? colors.error : m.tone === 'stale' ? colors.textTertiary : colors.textSecondary;
    const markers: TVTradeMarker[] = (f?.markers ?? []).map((m) => ({
      key: m.key, label: m.label, count: m.count, pnlText: m.pnlText,
      // Runner (selected) gets the amber edge; stale greys everything.
      edge: m.stale ? colors.textTertiary : m.runner && m.selected ? colors.warning : tone(m),
      toneColor: tone(m), selected: m.selected, sim: m.sim, stale: m.stale,
      // The ladder rides on the selected trade's pill only (§3.4).
      summary: m.selected ? m.summary : null,
    }));
    return { type: 'setTradeOverlay' as const, lines, markers, selectedKey: selectedTradeLineKey ?? null,
             quote: f?.quote ?? null, stopColor: colors.error, tpColor: colors.success,
             stock: f?.stock ?? null, direction: tradeDirection ?? null };
  }, [tradeOverlay, colors, selectedTradeLineKey, tradeDirection]);
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setExitChips', open: !!exitChips?.open, tpAllowed: exitChips?.tpAllowed !== false,
           colors: { alert: colors.text, tp: colors.success, sl: colors.error } });
  }, [chartReady, exitChips?.open, exitChips?.tpAllowed, colors, send]);
  const pendingSentRef = useRef<number | null>(null);
  useEffect(() => {
    if (!chartReady || !pendingExit || pendingSentRef.current === pendingExit.id) return;
    pendingSentRef.current = pendingExit.id;
    send(pendingExit.show ? { type: 'pendingExit', show: true, price: pendingExit.price } : { type: 'pendingExit', show: false });
  }, [chartReady, pendingExit, send]);
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setPreviewLine', line: previewLine ?? null });
  }, [chartReady, previewLine, send]);
  useEffect(() => {
    if (!chartReady) return;
    send(tradeOverlayMsg);
  }, [chartReady, tradeOverlayMsg, send]);

  // ── Dynamic session VWAP ──────────────────────────────────────────
  // The VWAP reference line (1D only, from the technicals check) becomes a
  // per-bar series in-page instead of a straight price line.
  const vwapVisible = useMemo(
    () => (referenceLines ?? []).some((l) => l.label === 'VWAP'),
    [referenceLines],
  );
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setVwap', visible: vwapVisible });
  }, [chartReady, vwapVisible, send]);

  // ── EMA overlays ───────────────────────────────────────────────────
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setEmaOverlays', emas: emas ?? [] });
  }, [chartReady, emas, send]);

  // ── Next-candle countdown (intraday bars only) ─────────────────────
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setCountdown', barSeconds: barSec ?? null });
  }, [chartReady, barSec, send]);

  // ── Crosshair ("Data points") ──────────────────────────────────────
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setOptions', crosshair });
  }, [chartReady, crosshair, send]);

  // ── Theme ──────────────────────────────────────────────────────────
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'applyTheme', theme });
  }, [chartReady, theme, send]);

  // ── Inbound ────────────────────────────────────────────────────────
  const handleMessage = useCallback((e: WebViewMessageEvent) => {
    let msg: WVInbound;
    try { msg = JSON.parse(e.nativeEvent.data); } catch { return; }
    console.log('[TVChart] ← page:', msg.type);
    if (msg.type === 'loaded') {
      // Page script is live → create the chart. The page replies `ready`.
      loadedSeenRef.current = true;
      readyRef.current = true;
      webViewRef.current?.postMessage(JSON.stringify({ type: 'init', theme } as WVOutbound));
      flush();
    } else if (msg.type === 'ready') {
      // Also (re)opens the outbound channel: if a stray onLoadStart landed
      // after `loaded`, readyRef would be false here and every setData
      // would sit in the queue forever behind a "ready" chart.
      readyRef.current = true;
      flush();
      setChartReady(true);
      setPageError(null);
    } else if (msg.type === 'log') {
      console.log('[TVChart] page log:', msg.message);
    } else if (msg.type === 'error') {
      console.warn('[TVChart] page error:', msg.message);
      setPageError(msg.message);
    } else if (msg.type === 'requestMoreHistory') {
      onRequestMoreHistory?.();
    } else if (msg.type === 'addAlert') {
      // TradingView flow: long-press → the page pins a ⊕ on that price's
      // line → tapping it lands here and creates the alert directly (no
      // confirmation pill; the new line on the chart is the confirmation).
      if (typeof msg.price === 'number' && isFinite(msg.price)) {
        onAddAlertRef.current?.(msg.price);
      }
    } else if (msg.type === 'exitChip') {
      if ((msg.kind === 'tp' || msg.kind === 'sl') && typeof msg.price === 'number' && isFinite(msg.price)) {
        onExitChipRef.current?.(msg.kind, msg.price, !!msg.blocked);
      }
    } else if (msg.type === 'pendingDismiss') {
      onPendingDismissRef.current?.();
    } else if (msg.type === 'tradeLineDelete') {
      if (typeof msg.key === 'string') onTradeLineDeleteRef.current?.(msg.key);
    } else if (msg.type === 'chart-interact') {
      onChartInteractRef.current?.();
    } else if (msg.type === 'tradeMarkerTap') {
      if (typeof msg.key === 'string') onTradeMarkerPressRef.current?.(msg.key);
    } else if (msg.type === 'tradeLineTap') {
      if (typeof msg.key === 'string' && isFinite(msg.price)) onTradeLineTapRef.current?.(msg.key, msg.price);
    } else if (msg.type === 'tradeLineDrag') {
      if (typeof msg.key === 'string' && isFinite(msg.price)) onTradeLineDragRef.current?.(msg.key, msg.price, msg.phase);
    } else if (msg.type === 'zone-tap') {
      if (msg.kind === 'auto') {
        const z = (autoZones ?? []).find(z => z.id === msg.id);
        if (z) onAutoZoneTap?.(z);
      } else {
        const z = (watchZones ?? []).find(z => z.id === msg.id);
        if (z) onWatchZoneTap?.(z);
      }
    }
  }, [autoZones, watchZones, onAutoZoneTap, onWatchZoneTap, onRequestMoreHistory, theme, send, flush]);

  // Handshake watchdog. "Late" is not "dead": if the page has posted
  // `loaded` it's alive, so re-send `init` (the page answers `ready` again
  // even if it already initialised) instead of reloading it — under load a
  // reload restarted a handshake that was about to finish, and after three
  // of those the spinner stayed up until the app was foregrounded again.
  // Only a page that never said `loaded` is reloaded. Retries back off
  // (6s, 12s, 24s, then every 30s) rather than stopping, so a WebView parked
  // offscreen isn't hammered but a slow one still recovers on its own.
  const themeRef = useRef(theme);
  themeRef.current = theme;
  useEffect(() => {
    if (chartReady) { watchdogReloads.current = 0; return; }
    if (!htmlReady) return;
    const kick = (why: string) => {
      if (loadedSeenRef.current) {
        console.warn(`[TVChart] ${why} — page alive, re-sending init`);
        webViewRef.current?.postMessage(JSON.stringify({ type: 'init', theme: themeRef.current } as WVOutbound));
      } else {
        console.warn(`[TVChart] ${why} — no 'loaded' yet, reloading WebView`);
        webViewRef.current?.reload();
      }
    };
    let t: ReturnType<typeof setTimeout> | undefined;
    const arm = () => {
      const delay = Math.min(6_000 * 2 ** watchdogReloads.current, 30_000);
      t = setTimeout(() => {
        watchdogReloads.current += 1;
        kick(`no ready after ${Math.round(delay / 1000)}s`);
        arm();
      }, delay);
    };
    arm();
    const sub = AppState.addEventListener('change', (st) => {
      if (st === 'active') kick('foregrounded without ready');
    });
    return () => { if (t) clearTimeout(t); sub.remove(); };
  }, [chartReady, htmlReady, reloadNonce]);

  // Tell the page when there's no older history so it stops asking.
  useEffect(() => {
    if (!chartReady) return;
    send({ type: 'setHistoryExhausted', exhausted: !!historyExhausted });
  }, [chartReady, historyExhausted, send]);

  // Rebuild the HTML if it's regenerated (dev).
  return (
    <View style={[{ flex: 1 }, style]}>
      {htmlReady ? (
        <WebView
          ref={webViewRef}
          source={{ html: TVCHART_HTML, baseUrl: '' }}
          originWhitelist={['*']}
          style={[StyleSheet.absoluteFill, { backgroundColor: colors.background }]}
          javaScriptEnabled
          domStorageEnabled={false}
          scrollEnabled={false}
          bounces={false}
          // WKWebView's own long-press recognizers (text selection loupe,
          // link preview) can claim a press-and-hold and cancel the page's
          // touches before the alert long-press arms.
          textInteractionEnabled={false}
          allowsLinkPreview={false}
          showsVerticalScrollIndicator={false}
          showsHorizontalScrollIndicator={false}
          onLoadStart={() => {
            console.log('[TVChart] WebView onLoadStart');
            readyRef.current = false;
            loadedSeenRef.current = false;
            // A reload (e.g. iOS reclaimed the WebView while backgrounded)
            // starts a blank page — dropping chartReady makes every effect
            // re-send its state once the new page reports `ready`. Re-arm
            // the fit too (with a cleared snapshot so the unchanged candles
            // still count as this key's own) so the initial viewport is
            // restored instead of the default full-range view.
            fitPending.current = true;
            baseAtKeyChange.current = null;
            queueRef.current = [];
            lastSentJson.current = {};
            setChartReady(false);
            setReloadNonce((n) => n + 1);
          }}
          onContentProcessDidTerminate={() => webViewRef.current?.reload()}
          onLoadEnd={() => console.log('[TVChart] WebView onLoadEnd')}
          onError={(e) => console.warn('[TVChart] WebView onError', JSON.stringify(e.nativeEvent))}
          onHttpError={(e) => console.warn('[TVChart] WebView onHttpError', JSON.stringify(e.nativeEvent))}
          onMessage={handleMessage}
        />
      ) : null}
      {pageError ? (
        <View style={[StyleSheet.absoluteFill, { alignItems: 'center', justifyContent: 'center', backgroundColor: colors.background, padding: 24 }]}>
          <Text style={{ color: colors.error, fontSize: 13, textAlign: 'center' }}>{pageError}</Text>
        </View>
      ) : (!chartReady || (isLoading && !baseCandles?.length)) && (
        // Only when there's nothing to draw — a background reload/refetch
        // must never hide candles that are already on the chart. A chart-
        // shaped skeleton, not a spinner on black (audit B5).
        <ChartSkeleton />
      )}
    </View>
  );
}
