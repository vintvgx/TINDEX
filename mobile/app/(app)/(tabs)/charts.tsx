import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  View, Text, ScrollView, TouchableOpacity, Pressable, LayoutAnimation, Platform, UIManager,
  LayoutChangeEvent, useWindowDimensions, Alert, AppState, ActivityIndicator,
} from 'react-native';
import { Ionicons } from '@expo/vector-icons';
import { useLocalSearchParams } from 'expo-router';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useIsFocused } from '@react-navigation/native';
import { useChartDisplayPrefs } from '@/hooks/useChartDisplayPrefs';
import { useThemeColors } from '@/lib/useColorScheme';
import { TickerContractsModal } from '@/common/components/ticker/TickerContractsModal';
import { AdvancedPriceChart, ChartReferenceLine, ChartWatchZone, ChartWatchDraft, ChartAutoZone } from '@/common/components/ticker/AdvancedPriceChart';
import type { LegacyTradeLine, LegacyTradeMarker } from '@/common/components/ticker/AdvancedPriceChart';
import { TVChart, FORMING_BAR_FRESH_MS } from '@/common/components/ticker/TVChart';
import { ZoneDetailSheet } from '@/common/components/ticker/ZoneDetailSheet';
import { ChartBottomToolbar, CHART_PILLS_CLEARANCE } from '@/common/components/ticker/ChartBottomToolbar';
import { ChartPositionStrip } from '@/common/components/ticker/ChartPositionStrip';
import { TechnicalsSheet } from '@/common/components/ticker/TechnicalsSheet';
import { ChartTechnicalsStrip } from '@/common/components/ticker/ChartTechnicals';
import { OptionsPositioningPanel } from '@/common/components/ticker/brief/TickerBrief';
import { useChartSettings } from '@/common/components/ticker/useChartSettings';
import { useChartTape } from '@/common/components/ui/ChartTapeContext';
import type { ChartTapeInfo, ChartTapeLens } from '@/common/components/ui/ChartTapeContext';
import { fmtScore, resolveLens } from '@/common/components/ticker/compositeMeta';
import { useChartAutoZones } from '@/hooks/queries/technicals/useTickerZones';
import { SearchBottomSheet } from '@/common/components/search/SearchBottomSheet';
import { useTickerQuery } from '@/hooks/queries/ticker/useTickerQuery';
import { useTickerHistoryQuery } from '@/hooks/queries/ticker/useTickerHistoryQuery';
import { useLazyTickerHistory } from '@/hooks/queries/ticker/useLazyTickerHistory';
import { useChartInterval, useSetChartIntervalFor } from '@/hooks/useChartInterval';
import type { TickerStatus } from '@/common/components/ticker/TickerWheel';
import { useTickerORBRange } from '@/hooks/queries/orb/useTickerORBRange';
import { computeOrbRangeFromHistory } from '@/common/utils/orb/computeOrbRangeFromHistory';
import { useMarketStream } from '@/hooks/useMarketStream';
import { useChartLiveStream } from '@/hooks/queries/ticker/useChartLiveStream';
import { useChartPriceSource } from '@/hooks/useChartPriceSource';
import { useAccountMode } from '@/hooks/useAccountMode';
import { useUserORBFollows, setTickerORBFollow, invalidateORBFollowQueries } from '@/hooks/mutations/ticker/tickerORB';
import { useQueryClient } from '@tanstack/react-query';
import { useLivePositionsData } from '@/common/components/strategy/LivePositionsSection';
import type { UseLivePositionsDataResult } from '@/common/components/strategy/LivePositionsSection';
import type { LivePriceData } from '@/hooks/queries/strategy/useStrategyLivePrice';
import { useHiddenPositions } from '@/hooks/useHiddenPositions';
import { positionHideKey } from '@/lib/positionHideKey';
import { useStrategyLiveValues } from '@/hooks/queries/strategy/useStrategyLivePrice';
import { useTradeOverlay } from '@/hooks/useTradeOverlay';
import type { OverlayTradeInput } from '@/lib/chartTradeOverlay';
import { router } from 'expo-router';
import { useContractDelta } from '@/hooks/queries/strategy/useContractDelta';
import { chipState, crossesPrice, planChip, planDelete, planMove, type ExitLive, type ExitPlan } from '@/lib/chartExitLines';
import { useUpdateStrategyExits } from '@/hooks/mutations/strategy/useUpdateStrategyExits';
import type { PendingExitCommand } from '@/common/components/ticker/TVChart';

const NO_OVERLAY_TRADES: OverlayTradeInput[] = [];
import type { PricePeriod } from '@/common/types/blogPosts/ticker';
import { useAuth } from '@/common/utils/context/auth/AuthContext';
import { useToast } from '@/common/components/ui/Toast';
import { useKeyLevels } from '@/hooks/queries/priceLevels/useKeyLevels';
import type { WatchedPriceLevel } from '@/common/types/priceLevels';
import { useCreateKeyLevel } from '@/hooks/mutations/priceLevels/useCreateKeyLevel';
import { useCancelKeyLevel } from '@/hooks/mutations/priceLevels/useCancelKeyLevel';
import { useUpdateKeyLevel } from '@/hooks/mutations/priceLevels/useUpdateKeyLevel';
import { useBriefLevels, useBriefTickers, useBriefTriggerAlert } from '@/common/components/digest/briefLevels';
import type { ChartLevelBand } from '@/common/components/ticker/TVChart';
import { isSimId } from '@/lib/devSim/simPositions';

if (Platform.OS === 'android' && UIManager.setLayoutAnimationEnabledExperimental) {
  UIManager.setLayoutAnimationEnabledExperimental(true);
}

// The major index ETFs come right after position and watched-level
// tickers, ahead of the rest of the followed list — they're the reference
// charts checked every session, and the list's guaranteed floor when there
// are no positions/follows at all.
const PINNED_TICKERS = ['SPY', 'IWM', 'QQQ'];
// Chart chrome above the canvas (contracts row, control toggles, technicals
// strip, TV period pills) is MEASURED via onLayout (see chromeH), not
// hardcoded — new toolbar rows can't silently eat the plot anymore.

/**
 * Charts — a TradingView-style full-screen chart. Presented as a full-screen
 * overlay from the Chart tab-bar button (see ChartOverlayContext), and still
 * reachable as the `charts` route for deep links (?ticker=). Cycles through
 * followed tickers and tickers with an open position; an expandable bar
 * shows/hides that ticker's open positions (reusing the exact same
 * live-position data/actions as position.tsx — so Edit/Exit here is the
 * real thing, not a separate reimplementation).
 *
 * ChartsContent is the route-independent body; the default export is the
 * thin route wrapper that feeds ?ticker= in as initialTicker.
 */
export function ChartsContent({ initialTicker, topInset, headerRightInset = 0, active = true }: {
  initialTicker?: string | null;
  /** Override the top safe-area padding — 0 when rendered under the global
   *  ticker tape (the tape already clears the notch). */
  topInset?: number;
  /** Right padding for the top rows (technicals strip, trade status) so
   *  nothing renders behind a control overlaid at the top right — the
   *  chart overlay's collapse button. */
  headerRightInset?: number;
  /** False while the chart overlay is fully collapsed (it stays mounted
   *  between opens): pauses every poll/stream below and hands the tape back
   *  to the marquee. Always true for the route. */
  active?: boolean;
}) {
  const colors = useThemeColors();
  const [contractsModalOpen, setContractsModalOpen] = useState(false);

  // ── Ticker list, by priority: open positions (live, then paper-only) →
  // tickers with an active watch level → SPY/IWM/QQQ → followed
  // (alphabetical). Each ticker appears once, at its highest tier. ──────
  const allLive = useLivePositionsData('live', undefined, active);
  const allPaper = useLivePositionsData('paper', undefined, active);
  // Global account mode (default Paper) — the per-ticker positions panel
  // lists the active mode's trades first.
  const { mode: accountMode } = useAccountMode();
  const { data: follows } = useUserORBFollows();
  const { data: allKeyLevels } = useKeyLevels(undefined, active);

  const liveTickers = useMemo(
    // Dev sim positions don't pull their ticker into the wheel (no fetches).
    () => new Set(allLive.filteredPositions.filter(p => !isSimId(p.strategy_id)).map(p => p.ticker.toUpperCase())),
    [allLive.filteredPositions],
  );
  const paperTickers = useMemo(
    () => new Set(allPaper.filteredPositions.filter(p => !isSimId(p.strategy_id)).map(p => p.ticker.toUpperCase())),
    [allPaper.filteredPositions],
  );
  const watchedTickers = useMemo(() => {
    const set = new Set<string>();
    for (const l of allKeyLevels ?? []) {
      if (l.status === 'watching' || l.status === 'confirmed') set.add(l.ticker.toUpperCase());
    }
    return set;
  }, [allKeyLevels]);

  const tickerList = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    const add = (ts: Iterable<string>) => {
      for (const t of ts) if (!seen.has(t)) { seen.add(t); out.push(t); }
    };
    add(Array.from(liveTickers).sort());
    add(Array.from(paperTickers).sort());
    add(Array.from(watchedTickers).sort());
    add(PINNED_TICKERS);
    add((follows ?? []).map(f => f.ticker.toUpperCase()).sort());
    return out;
  }, [liveTickers, paperTickers, watchedTickers, follows]);

  // Letter-badge state for the ticker wheel (see TickerWheel's LetterBadge),
  // plus the Morning Brief flag.
  const briefTickers = useBriefTickers();
  const tickerStatus = useMemo(() => {
    const map: Record<string, TickerStatus> = {};
    for (const t of tickerList) {
      map[t] = {
        live: liveTickers.has(t),
        paper: paperTickers.has(t),
        watching: watchedTickers.has(t),
        pinned: PINNED_TICKERS.includes(t),
        brief: briefTickers.has(t),
      };
    }
    return map;
  }, [tickerList, liveTickers, paperTickers, watchedTickers, briefTickers]);

  const [selectedTicker, setSelectedTicker] = useState<string | null>(null);
  // A ticker opened from search or a deep link that isn't otherwise in the
  // list (not followed, no position/watch). Kept separately from the
  // selection: the old version prepended whatever was *selected*, so a
  // ticker you unfollowed while viewing it never left the list.
  const [adHocTicker, setAdHocTicker] = useState<string | null>(null);
  const openTicker = useCallback((t: string) => {
    const up = t.toUpperCase();
    setAdHocTicker(up);
    setSelectedTicker(up);
  }, []);
  // A tapped zone-alert push lands here with ?ticker= (see
  // NotificationNavigationService) — open that ticker's chart. The overlay
  // passes its ticker in as a prop instead of route params.
  // The overlay keeps this mounted between opens, so re-run on each open
  // (`active` false → true) too — not just when the prop changes.
  useEffect(() => {
    if (active && initialTicker) openTicker(initialTicker);
  }, [active, initialTicker, openTicker]);

  // Last-viewed ticker, persisted (useChartDisplayPrefs.lastChartTicker):
  // the overlay unmounts on close, so without this every reopen fell back
  // to the top of the list. An explicit ticker (deep link / openChart(t))
  // wins over the stored one. Saving starts only after the restore ran, so
  // the first render's default (list[0]) never overwrites it.
  const { prefs: tickerPrefs, setPref: setTickerPref, loaded: tickerPrefsLoaded } = useChartDisplayPrefs();
  const restoredTicker = useRef(false);
  useEffect(() => {
    if (!tickerPrefsLoaded || restoredTicker.current) return;
    restoredTicker.current = true;
    if (!initialTicker && tickerPrefs.lastChartTicker) openTicker(tickerPrefs.lastChartTicker);
  }, [tickerPrefsLoaded, initialTicker, tickerPrefs.lastChartTicker, openTicker]);
  useEffect(() => {
    if (!restoredTicker.current || !selectedTicker) return;
    if (selectedTicker !== tickerPrefs.lastChartTicker) setTickerPref('lastChartTicker', selectedTicker);
  }, [selectedTicker, tickerPrefs.lastChartTicker, setTickerPref]);

  // Unfollowed anywhere (this toolbar's star, or the ticker sheet's star in
  // TickerDetailSheet — both refresh userORBFollows) → drop it from the
  // ad-hoc slot too, so it actually leaves the list.
  const prevFollowed = useRef<Set<string>>(new Set());
  useEffect(() => {
    const now = new Set((follows ?? []).map(f => f.ticker.toUpperCase()));
    for (const t of prevFollowed.current) {
      if (!now.has(t)) setAdHocTicker(a => (a === t ? null : a));
    }
    prevFollowed.current = now;
  }, [follows]);

  // A searched-for ticker stays viewable and part of the swipe-cycle even
  // though it isn't followed / held / watched.
  const effectiveTickerList = useMemo(
    () => (adHocTicker && !tickerList.includes(adHocTicker) ? [adHocTicker, ...tickerList] : tickerList),
    [adHocTicker, tickerList],
  );
  const activeTicker = selectedTicker && effectiveTickerList.includes(selectedTicker)
    ? selectedTicker
    : effectiveTickerList[0];

  // Open-ended ticker lookup — the wheel's tap target (not limited to the
  // followed + open-position set — a watched-but-not-followed ticker, or
  // any arbitrary symbol, needs to be reachable too).
  const [searchOpen, setSearchOpen] = useState(false);

  // ── Price + chart data for the active ticker ────────────────────────────
  const [period, setPeriod] = useState<PricePeriod>('1D');
  // Shares its persisted value with AdvancedPriceChart's own interval picker
  // via the same React-Query cache key (useChartInterval) — no prop
  // threading needed for the two to stay in sync.
  const { interval: chartInterval, setInterval: setChartInterval, allowed: allowedIntervals } = useChartInterval(period);
  const { data: tickerResponse, isLoading: tickerLoading } = useTickerQuery(activeTicker);
  const stockData = tickerResponse?.success ? tickerResponse.data : undefined;
  // ── Chart engine flag, early: the history source depends on it (lazy
  // backfill is a TVChart-only path; the legacy engine keeps the period
  // fetch). useChartSettings below reuses displayPrefs.
  const { prefs: displayPrefs, loaded: displayPrefsLoaded } = useChartDisplayPrefs();
  const useTVChart = displayPrefs.chartEngine !== 'legacy';

  // Tabs stay mounted when you switch away, so the 30s history poll, 15s
  // technicals refetch and zone queries would otherwise run forever in the
  // background, heating the phone. Keep them alive 30s after blur (in case
  // he's just peeking at another tab), then halt everything until refocus.
  const tabFocused = useIsFocused();
  const [chartLiveTail, setChartLive] = useState(true);
  // Collapsed overlay: halt at once (no 30s tail — it's not a peek).
  const chartLive = chartLiveTail && active;
  useEffect(() => {
    if (tabFocused) {
      setChartLive(true);
      return;
    }
    const t = setTimeout(() => setChartLive(false), 30_000);
    return () => clearTimeout(t);
  }, [tabFocused]);

  // App backgrounding (another app, lock screen) is NOT a tab blur — the tab
  // stays focused, so chartLive never flips, but iOS suspends the JS timers
  // and the 30s tail poll stops. On return the chart sits on stale candles
  // and the gap fills only when the next poll happens to land, up to 30s
  // later (2026-11-10). After 60s away, force an immediate catch-up: the
  // tail poll re-runs at once instead of waiting out the interval. Under
  // 60s the gap is a bar or two and the normal poll covers it.
  const [awayReloadNonce, setAwayReloadNonce] = useState(0);
  // After ANY backgrounding the forming bar is held until a fresh tick
  // arrives (the streams clear their last price on background — see
  // useChartLiveStream / MarketStreamContext — so TVChart has no fresh
  // price to seed it from). The "Updating…" pill stays up until that
  // first fresh tick lands, not just until the history poll does (Dec 7:
  // the pill cleared the moment the poll landed, exactly when the stale
  // $721.69 price re-seeded the forming bar). The 60s threshold above
  // still governs the history catch-up only; the forming-bar hold has no
  // threshold — any backgrounding gets it.
  const [awaitingFreshAfterForeground, setAwaitingFreshAfterForeground] = useState(false);
  const handleStreamFresh = useCallback(() => setAwaitingFreshAfterForeground(false), []);
  const awayAtRef = useRef<number | null>(null);
  useEffect(() => {
    const sub = AppState.addEventListener('change', (st) => {
      if (st === 'active') {
        if (awayAtRef.current != null) {
          if (Date.now() - awayAtRef.current > 60_000) {
            setAwayReloadNonce(n => n + 1);
          }
          setAwaitingFreshAfterForeground(true);
        }
        awayAtRef.current = null;
      } else if (st === 'background' || st === 'inactive') {
        awayAtRef.current ??= Date.now();
      }
    });
    return () => sub.remove();
  }, []);
  // Safety: never leave the pill stuck if the stream never comes back
  // fresh (e.g. a dead connection) — 15s is long past a normal reconnect.
  useEffect(() => {
    if (!awaitingFreshAfterForeground) return;
    const t = setTimeout(() => setAwaitingFreshAfterForeground(false), 15_000);
    return () => clearTimeout(t);
  }, [awaitingFreshAfterForeground]);

  // Legacy engine's data — only when the legacy engine is actually showing.
  // Gated on chartLive alone, it fetched full history (and re-polled every
  // 30s on 1D) behind TVChart's back and threw it away: two /history calls
  // per Charts view (polling audit 2026-10-07, §3.7).
  const { data: legacyHistoryResponse, isLoading: legacyHistoryLoading, isPlaceholderData: legacyHistoryIsStale, refetch: legacyHistoryRefetch } = useTickerHistoryQuery(
    activeTicker, period, period === '1D' ? 30_000 : undefined, chartInterval, displayPrefs.showExtendedHours,
    chartLive && !useTVChart,
  );
  const legacyHistoryData = legacyHistoryResponse?.data;
  // Lazy history for the TV chart: the period is only the initial viewport,
  // older bars backfill as the user pans left.
  const lazyHistory = useLazyTickerHistory({
    ticker: activeTicker,
    period,
    interval: chartInterval,
    // Every intraday bar size, not just the 1D range — the hook ignores it
    // for daily+ bars. Live ticks (streamPrice → TVChart) move the forming
    // candle between polls; the poll brings in real volume/corrections.
    pollMs: 30_000,
    enabled: useTVChart && chartLive,
    extendedHours: displayPrefs.showExtendedHours,
    // Away-gap catch-up: a bump re-runs the tail poll at once (see the
    // AppState effect above).
    refreshNonce: awayReloadNonce,
  });
  // Legacy engine: same away-gap catch-up, via the query's own refetch.
  // The refetch promise settles when the missing candles land, so the
  // "Updating…" pill (below) shows for exactly that window.
  const [legacyCatchingUp, setLegacyCatchingUp] = useState(false);
  useEffect(() => {
    if (awayReloadNonce === 0) return;
    if (!useTVChart && chartLive) {
      setLegacyCatchingUp(true);
      legacyHistoryRefetch().finally(() => setLegacyCatchingUp(false));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [awayReloadNonce]);
  const historyData = useTVChart ? lazyHistory.data : legacyHistoryData;
  const historyLoading = useTVChart ? lazyHistory.isLoading : legacyHistoryLoading;
  const historyIsStale = useTVChart ? false : legacyHistoryIsStale;
  // Staged loading: candles paint first, then the backend technicals (gate
  // strip, zones, walls) fire. One thundering herd on every ticker switch
  // is what made the chart feel strenuous — this staggers it.
  const technicalsGo = chartLive && !!historyData;
  // useTickerHistoryQuery's placeholderData:keepPreviousData is meant for a
  // smooth PERIOD switch within the same ticker (shows the prior period's
  // bars while the new one loads) — but the same masking kicks in on a
  // TICKER switch too, since that also changes the query key. Without this,
  // switching tickers would briefly render the PREVIOUS ticker's candles
  // under the new ticker's header (isPlaceholderData true, isLoading false)
  // — wrong-symbol data, not just a stale zoom. Folding isPlaceholderData
  // into the loading flag passed to the chart keeps the (now Skeleton-
  // animated) loading state up until the new ticker's real data lands.

  // Same ORB-band source PriceChartFullScreen uses: a real orb_ranges row if
  // one exists, else computed client-side from this chart's own 1D bars —
  // so the band shows for any ticker, not just ones an active strategy covers.
  const { data: orbData } = useTickerORBRange(activeTicker);
  const fallbackOrb = !orbData ? computeOrbRangeFromHistory(historyData ?? undefined) : null;
  const effectiveOrb = orbData
    ? { high: orbData.orb_high, low: orbData.orb_low }
    : fallbackOrb
      ? { high: fallbackOrb.orb_high, low: fallbackOrb.orb_low }
      : null;

  // Extended-hours session boundary lines (Pre-Market/Market Close/
  // Post-Market/Overnight) — 1D only, only once each session has actually
  // concluded (see yfinance_service._session_boundary_lines). Reuses the
  // same dashed reference-line rendering AdvancedPriceChart already has for
  // entry/TP/stop levels.
  const sessionReferenceLines: ChartReferenceLine[] | null = useMemo(() => {
    // Intraday views only (1D/1W) — the lines describe today's session.
    if ((period !== '1D' && period !== '1W') || !historyData?.session_lines) return null;
    const sl = historyData.session_lines;
    const lines: ChartReferenceLine[] = [];
    if (sl.pre_market_close != null) {
      lines.push({ label: 'Pre-Market', price: sl.pre_market_close, color: colors.textSecondary, dash: '2,3' });
    }
    if (sl.market_close != null) {
      lines.push({ label: 'Market Close', price: sl.market_close, color: colors.text, dash: '2,3' });
    }
    if (sl.post_market_close != null) {
      lines.push({ label: 'Post-Market', price: sl.post_market_close, color: colors.textSecondary, dash: '2,3' });
    }
    if (sl.overnight_price != null) {
      lines.push({ label: 'Overnight', price: sl.overnight_price, color: colors.accent, dash: '2,3' });
    }
    return lines.length ? lines : null;
  }, [period, historyData?.session_lines, colors.textSecondary, colors.text, colors.accent]);

  // ── Positions panel — collapsed by default, expands on tap. No more
  // Paper/Live toggle: both are always shown together for this ticker, the
  // active mode's trades first, followed by the other account — each
  // already sorted by trade horizon within its own group. Built directly
  // from allLive/allPaper (already fetched, ticker-unfiltered, at the top
  // of this component) rather than a second pair of useLivePositionsData
  // calls, so this is just a re-filter of already-cached data, not a new
  // fetch. ──────────────────────────────────────────────────────────────
  const [expanded, setExpanded] = useState(false);
  const positionsCounts = useMemo(() => ({
    live: allLive.filteredPositions.filter(p => p.ticker.toUpperCase() === activeTicker).length,
    paper: allPaper.filteredPositions.filter(p => p.ticker.toUpperCase() === activeTicker).length,
  }), [allLive.filteredPositions, allPaper.filteredPositions, activeTicker]);
  const totalPositionsForTicker = positionsCounts.live + positionsCounts.paper;

  const { isHidden } = useHiddenPositions();
  const [showHidden, setShowHidden] = useState(false);
  const [liveByStrategy, setLiveByStrategy] = useState<Record<string, LivePriceData>>({});
  const handlePositionLiveUpdate = useCallback((strategyId: string, data: LivePriceData | null) => {
    setLiveByStrategy(prev => {
      if (!data) {
        if (!(strategyId in prev)) return prev;
        const next = { ...prev };
        delete next[strategyId];
        return next;
      }
      if (prev[strategyId] === data) return prev;  // no-op report → no re-render
      return { ...prev, [strategyId]: data };
    });
  }, []);

  const positionsData: UseLivePositionsDataResult = useMemo(() => {
    const forTicker = (list: typeof allLive.filteredPositions) =>
      list.filter(p => p.ticker.toUpperCase() === activeTicker);
    // Active mode's trades first (global account mode, default Paper).
    const first = accountMode === 'paper' ? allPaper : allLive;
    const second = accountMode === 'paper' ? allLive : allPaper;
    const combined = [...forTicker(first.filteredPositions), ...forTicker(second.filteredPositions)];
    const hidden = combined.filter(p => isHidden(positionHideKey(p)));
    const visible = combined.filter(p => !isHidden(positionHideKey(p)));
    return {
      isLoading: allLive.isLoading || allPaper.isLoading,
      filteredPositions: combined,
      displayedPositions: showHidden ? hidden : visible,
      hiddenCount: hidden.length,
      showHidden,
      setShowHidden,
      liveByStrategy,
      handleLiveUpdate: handlePositionLiveUpdate,
    };
  }, [
    allLive.filteredPositions, allPaper.filteredPositions, allLive.isLoading, allPaper.isLoading,
    activeTicker, isHidden, showHidden, liveByStrategy, handlePositionLiveUpdate, accountMode,
  ]);

  // ── Chart trade overlay (Trade Mode) ───────────────────────────────
  // Open trades on this ticker → TP2/TP1/BE/SL lines + a current-price
  // marker on the chart. Reads the SAME shared live sockets the position
  // cards hold (useStrategyLiveValues opens nothing new); useTradeOverlay
  // only redraws every ~15s / on state changes (brief §6). While a trade is
  // drawn, the brief pills and setup lines are hidden — "Brief" peeks them.
  const overlayPositions = useMemo(
    () => positionsData.filteredPositions.filter(p => !isHidden(positionHideKey(p))),
    [positionsData.filteredPositions, isHidden],
  );
  const liveValues = useStrategyLiveValues(useMemo(
    () => (active ? overlayPositions.map(p => p.strategy_id) : []),
    [overlayPositions, active],
  ));
  const receivedAtRef = useRef(new Map<object, number>());
  // The lines' delta comes from the open contract's own snapshot (spec §3.2):
  // refetched every 5 minutes and whenever the trade's state changes; the
  // engine payload's delta is the fallback when the snapshot has none.
  const lineTrade = overlayPositions[overlayPositions.length - 1];
  const lineLive = lineTrade ? liveValues[lineTrade.strategy_id]?.data ?? null : null;
  const deltaNonce = lineLive ? `${lineLive.qty_remaining}:${lineLive.tp1_hit}:${lineLive.tp2_hit}` : '';
  const contractDelta = useContractDelta(lineTrade?.contract, deltaNonce,
                                         !!lineTrade && tickerPrefs.showTradeLines && active, 5 * 60_000);
  const overlayTrades = useMemo<OverlayTradeInput[]>(() => {
    const out: OverlayTradeInput[] = [];
    const seen = new Map<object, number>();
    const cd = contractDelta.data;
    for (const p of overlayPositions) {
      // Shared socket snapshot first; dev-sim positions report via the strip.
      const raw = liveValues[p.strategy_id]?.data ?? liveByStrategy[p.strategy_id] ?? null;
      if (!raw) continue;
      // Stamp each payload once, when it first arrives (stale rule, §3).
      const at = receivedAtRef.current.get(raw) ?? Date.now();
      seen.set(raw, at);
      const live = p === lineTrade && cd?.delta != null
        ? { ...raw, delta: cd.delta, delta_source: 'snapshot', delta_age_s: Math.max(0, (Date.now() - cd.fetchedAt) / 1000) }
        : raw;
      out.push({ strategyId: p.strategy_id, name: p.strategy_name ?? null, live, receivedAt: at });
    }
    receivedAtRef.current = seen;
    return out;
  }, [overlayPositions, liveValues, liveByStrategy, contractDelta.data, lineTrade]);
  const [selectedTradeKey, setSelectedTradeKey] = useState<string | null>(null);
  useEffect(() => { setSelectedTradeKey(null); }, [activeTicker]);
  const overlayFocused = useIsFocused() && active;
  const tradeLinesOn = tickerPrefs.showTradeLines;
  const overlayFrame = useTradeOverlay(tradeLinesOn ? overlayTrades : NO_OVERLAY_TRADES, selectedTradeKey, overlayFocused);
  // Trade Mode engages on an OPEN TRADE (spec 2026-11-10 §3.3), not on a
  // drawn frame: a frame that hasn't arrived yet is shown as an explicit
  // "overlay unavailable" state on the chart instead of leaving the brief
  // pills up as the only (ambiguous) symptom.
  const tradeOpen = tradeLinesOn && overlayPositions.length > 0;
  const tradeMode = tradeOpen;
  const overlayUnavailable = tradeOpen && overlayFrame == null;
  // Side of the trade the lines/strip/header lead with: the selected
  // trade's, else the first open position's.
  const tradeSide = useMemo<'CALL' | 'PUT' | null>(() => {
    const key = overlayFrame?.markers[0]?.key;
    const pos = overlayPositions.find(p => p.strategy_id === key) ?? overlayPositions[0];
    const d = pos?.direction;
    return d === 'CALL' || d === 'PUT' ? d : null;
  }, [overlayFrame, overlayPositions]);
  // An open trade with its lines drawn makes the brief's setup levels
  // (trigger / stop / target) moot — those hide from the chart. The
  // technicals strip above the chart always stays (Kareem 2026-11-10).
  const tradeLinesDrawn = tradeOpen && (overlayFrame?.lines.length ?? 0) > 0;
  const handleTradeMarkerPress = useCallback((key: string) => {
    if (overlayFrame && overlayFrame.markers[0]?.key !== key) {
      setSelectedTradeKey(key);          // switch the lines to that trade
      return;
    }
    // Selected trade → its Trade Detail card. Simulated positions have no
    // trade record, so the tap safely does nothing.
    const pos = overlayPositions.find(p => p.strategy_id === key);
    if (!pos || pos.strategy_id.startsWith('sim-')) return;
    router.push({
      pathname: '/(app)/(tabs)/tradelog',
      params: { paper_mode: String(pos.paper_mode !== false), focus_strategy: pos.strategy_id, focus_contract: pos.contract ?? '' },
    } as never);
  }, [overlayFrame, overlayPositions]);

  const toggleExpanded = useCallback(() => {
    LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut);
    setExpanded(v => !v);
  }, []);

  // ── Chart sizing — measured, not guessed, now that the tab bar is docked
  // and reserves its own space: this flex area IS exactly what's left. ────
  const [chartAreaHeight, setChartAreaHeight] = useState(0);
  // Every chart display option (style, technicals, session lines, watch
  // levels, data points) lives in the chart settings modal — see useChartSettings.
  // "Mark a watch level" drives AdvancedPriceChart's drag-to-mark mode —
  // TVChart has no equivalent yet, so the row only shows on the legacy
  // engine. The Signal & RSI strip renders right below the ticker tape.
  // (displayPrefs/useTVChart were hoisted above the history hooks.)
  // ── Morning Brief levels + trigger alert (Chart settings → Overlays) ──
  // Same levels, colors and alert as the brief's Pick Detail Sheet.
  const briefLevels = useBriefLevels(activeTicker);
  const briefAlert = useBriefTriggerAlert(briefLevels, active);
  const briefToast = useToast();
  const showBriefLevels = tickerPrefs.showBriefLevels;
  const briefRows = useMemo(() => {
    const trig = briefLevels?.trigger;
    const side = briefLevels?.long ? 'above' : 'below';
    return [
      {
        kind: 'toggle' as const, key: 'tradeLines', icon: 'git-commit-outline' as const, label: 'Trade lines',
        description: 'An open trade\'s TP2 / TP1 / BE / SL lines and position marker. While drawn, the Morning Brief trigger, stop and target lines are hidden',
        value: tickerPrefs.showTradeLines, onChange: (v: boolean) => setTickerPref('showTradeLines', v),
      },
      {
        kind: 'toggle' as const, key: 'briefLevels', icon: 'flag-outline' as const, label: 'Morning Brief levels',
        description: briefLevels
          ? `Trigger${trig != null ? ` ${trig.toFixed(2)}` : ''} · stop${briefLevels.stop != null ? ` ${briefLevels.stop.toFixed(2)}` : ''} · target zone${briefLevels.target != null ? ` ${briefLevels.target.toFixed(2)}` : ''}`
          : 'Trigger, stop and target zone — shown when this ticker is in the Morning Brief',
        value: showBriefLevels, onChange: (v: boolean) => setTickerPref('showBriefLevels', v),
      },
      ...(briefLevels && trig != null ? [{
        kind: 'toggle' as const, key: 'briefAlert', icon: 'notifications-outline' as const, label: 'Brief trigger alert',
        description: `Notify on a 1-min close ${side} ${trig.toFixed(2)}, with that bar's volume`,
        value: briefAlert.armed,
        onChange: (v: boolean) => briefAlert.setArmed(v, {
          onSuccess: () => briefToast.success(v
            ? `Alert armed: ${briefLevels.ticker} 1-min close ${side} ${trig.toFixed(2)}`
            : `${briefLevels.ticker} trigger alert off`),
          onError: (e: Error) => briefToast.error(e.message || 'Failed to update the alert'),
        }),
      }] : []),
    ];
  }, [briefLevels, briefAlert, briefToast, showBriefLevels, setTickerPref, tickerPrefs.showTradeLines]);

  const chart = useChartSettings({
    ticker: activeTicker, period, colors,
    extraOverlayRows: briefRows,
    canMarkWatchLevel: displayPrefs.chartEngine === 'legacy',
    technicalsGo,
    // The tape's signal pill reads chart.technicals — with the strip, VWAP
    // and EMA toggles all off (their defaults) the query never ran and the
    // pill silently disappeared.
    needSignal: true,
    hideStripRow: false,
    showDefaults: true,
    showCrosshairRow: displayPrefs.chartEngine === 'legacy',
  });

  // Defaults (Chart settings → Defaults) are both the launch state and a
  // live control: applied once the stored prefs are read, and again the
  // moment either default changes in the sheet. The toolbar chips still
  // switch freely in between — that only lasts until the next change here
  // or the next launch.
  const setIntervalFor = useSetChartIntervalFor();
  useEffect(() => {
    if (!displayPrefsLoaded) return;
    setIntervalFor(chart.defaultPeriod, chart.defaultInterval);
    setPeriod(chart.defaultPeriod);
  }, [displayPrefsLoaded, chart.defaultPeriod, chart.defaultInterval, setIntervalFor]);
  const tvMode = chart.chartSettings.mode ?? (period === '1D' || period === '1W' ? 'candle' : 'line');
  // The date range is only the TV chart's *initial viewport* now that
  // history lazy-loads — frame it in seconds after fit.
  const tvVisibleSeconds = useMemo(() => {
    switch (period) {
      case '1D': return 86_400;
      case '1W': return 7 * 86_400;
      case '1M': return 30 * 86_400;
      case '3M': return 90 * 86_400;
      case 'YTD': {
        const now = new Date();
        return Math.max(86_400, (now.getTime() - new Date(now.getFullYear(), 0, 1).getTime()) / 1000);
      }
      case '1Y': return 365 * 86_400;
      case '5Y': return 5 * 365 * 86_400;
    }
  }, [period]);
  // ZoneEngine's auto-detected support/resistance bands, same as the
  // full-screen chart — fetched only while "Auto-detected zones" is on.
  const { zones: autoZones, context: zoneContext } = useChartAutoZones(activeTicker, chart.showAutoZones && technicalsGo);
  // The ticker's Morning Brief levels, drawn like the Pick Detail Sheet's
  // setup chart: dashed amber trigger, the stop as its support (green, CALL)
  // or resistance (red, PUT) line, and the target as a red-tinted zone with
  // dashed edges (TVChart levelBands; a plain line on the legacy engine).
  const briefOn = showBriefLevels && briefLevels != null && !tradeLinesDrawn;
  // Legacy engine has no overlay layer: trade lines join its reference
  // lines (no marker). TVChart draws them itself via tradeOverlay.
  // Legacy engine: the same overlay, drawn by AdvancedPriceChart itself
  // (lines + pill, tap to select, drag the selected line — §8).
  const legacyTradeLines = useMemo<LegacyTradeLine[]>(() => {
    if (useTVChart || !overlayFrame) return [];
    return overlayFrame.lines.map(l => ({
      key: l.key,
      label: l.label,
      kind: l.kind,
      editable: l.editable,
      title: l.title,
      price: l.price,
      color: l.hit ? colors.success
        : l.muted ? colors.textTertiary : l.kind === 'SL' ? colors.error : l.kind === 'BE' ? colors.textSecondary : colors.success,
      dash: l.style === 'dotted' ? '2,3' : l.style === 'dashed' ? '5,4' : undefined,
      width: l.hit || (l.kind === 'BE' && l.style === 'solid') ? 2 : 1.25,
    }));
  }, [useTVChart, overlayFrame, colors.textTertiary, colors.error, colors.textSecondary, colors.success]);
  const legacyTradeMarker = useMemo<LegacyTradeMarker | null>(() => {
    const m = !useTVChart ? overlayFrame?.markers[0] : null;
    if (!m) return null;
    const color = m.stale ? colors.textTertiary : m.tone === 'up' ? colors.success : m.tone === 'down' ? colors.error : colors.textSecondary;
    return { count: m.count, pnlText: m.pnlText, color: m.runner && !m.stale ? colors.warning : color, summary: m.summary };
  }, [useTVChart, overlayFrame, colors.textTertiary, colors.success, colors.error, colors.textSecondary, colors.warning]);
  const chartReferenceLines = useMemo<ChartReferenceLine[] | null>(() => {
    if (!briefOn || !briefLevels) return chart.referenceLines ?? null;
    const { trigger, stop, target, long } = briefLevels;
    return [
      ...(chart.referenceLines ?? []),
      ...(trigger != null ? [{ label: 'Trigger', price: trigger, color: colors.warning, dash: '5,4' }] : []),
      ...(stop != null ? [{ label: 'Stop', price: stop, color: long ? colors.success : colors.error, dash: '6,4' }] : []),
      ...(!useTVChart && target != null ? [{ label: 'Target', price: target, color: colors.error, dash: '4,3' }] : []),
    ];
  }, [briefOn, briefLevels, chart.referenceLines, colors.warning, colors.success, colors.error, useTVChart]);
  const briefLevelBands = useMemo<ChartLevelBand[] | null>(() => {
    if (!briefOn || !briefLevels?.zone) return null;
    const { zone, target } = briefLevels;
    return [{
      id: 'brief-target', low: zone.low, high: zone.high, color: colors.error,
      tag: target != null ? { price: target, title: 'Target' } : undefined,
    }];
  }, [briefOn, briefLevels, colors.error]);
  const onChartAreaLayout = useCallback((e: LayoutChangeEvent) => {
    setChartAreaHeight(e.nativeEvent.layout.height);
  }, []);

  // ── Chart engine (todo 0f4aaad3) ────────────────────────────────────
  // (zone-tap handlers live below, next to `toast` — TDZ otherwise)
  const { height: screenH } = useWindowDimensions();
  // (useTVChart is hoisted above the history hooks.)
  // TVChart doesn't own its zone sheet the way AdvancedPriceChart does —
  // a tapped auto zone lands here and opens the shared ZoneDetailSheet.
  const [tvZoneSheetZone, setTvZoneSheetZone] = useState<ChartAutoZone | null>(null);

  // ── Watch mode: draw a key price level directly on the chart ───────────
  // Same wiring as PriceChartFullScreen's — see AdvancedPriceChart's Watch
  // toggle. useKeyLevels has no per-ticker filter server-side, so it's
  // scoped down client-side here.
  const { authState: { user } } = useAuth();
  const toast = useToast();

  // ── Follow / unfollow the active ticker (toolbar star) ─────────────────
  // Same write as TickerDetailSheet's star (setTickerORBFollow: flips
  // orb_enabled and stops ORB monitoring), so both stay in sync.
  const queryClient = useQueryClient();
  const isActiveFollowed = useMemo(
    () => (follows ?? []).some(f => f.ticker.toUpperCase() === activeTicker),
    [follows, activeTicker],
  );
  const [followBusy, setFollowBusy] = useState(false);
  const handleToggleFollow = useCallback(() => {
    if (!user?.id || !activeTicker || followBusy) return;
    const t = activeTicker;
    const run = async (follow: boolean) => {
      setFollowBusy(true);
      try {
        await setTickerORBFollow(user.id, t, follow);
        if (!follow) {
          // Move on to the next ticker, unless this one stays listed for
          // another reason (position / watch level / pinned index ETF).
          const st = tickerStatus[t];
          const staysListed = !!(st?.live || st?.paper || st?.watching || st?.pinned);
          if (!staysListed) {
            const idx = effectiveTickerList.indexOf(t);
            const rest = effectiveTickerList.filter(x => x !== t);
            if (rest.length) setSelectedTicker(rest[Math.min(Math.max(idx, 0), rest.length - 1)]);
            setAdHocTicker(a => (a === t ? null : a));
            toast.info(`Unfollowed ${t}`);
          } else {
            toast.info(`Unfollowed ${t} — still listed (open position, watch level, or index ETF)`);
          }
        } else {
          toast.success(`Following ${t}`);
        }
        invalidateORBFollowQueries(queryClient);
      } catch (e) {
        toast.error(e instanceof Error ? e.message : 'Could not update follow');
      } finally {
        setFollowBusy(false);
      }
    };
    if (!isActiveFollowed) {
      run(true);
      return;
    }
    Alert.alert(
      `Unfollow ${t}?`,
      'It will be removed from your chart list and ORB monitoring stops.',
      [
        { text: 'Cancel', style: 'cancel' },
        { text: 'Unfollow', style: 'destructive', onPress: () => run(false) },
      ],
    );
  }, [user?.id, activeTicker, followBusy, isActiveFollowed, tickerStatus, effectiveTickerList, toast, queryClient]);
  // TVChart zone taps (declared here — after `toast` — to avoid a TDZ).
  const handleTVAutoZoneTap = useCallback((z: ChartAutoZone) => setTvZoneSheetZone(z), []);
  const handleTVWatchZoneTap = useCallback((z: ChartWatchZone) => {
    // Tapping an alert line shows the "TICKER Crossing $X.XX" pill with a
    // delete option (TradingView-style) instead of the old toast.
    const level = (allKeyLevels ?? []).find(l => l.id === z.id) ?? null;
    setTappedAlert(level);
  }, [allKeyLevels]);
  const [tappedAlert, setTappedAlert] = useState<WatchedPriceLevel | null>(null);
  // The alert pill is a momentary selection, not a panel (2026-10-13): it
  // closes on a pan/zoom or a tap elsewhere (onChartInteract), on any
  // ticker/timeframe/bar-size switch, on leaving the tab, or after a few
  // idle seconds. Delete takes two taps (trash → red "Delete").
  const [alertDeleteArmed, setAlertDeleteArmed] = useState(false);
  const dismissAlertPill = useCallback(() => setTappedAlert(null), []);
  // A pan, or a tap that missed every line: dismiss the alert pill and any
  // selected trade line.
  const onChartInteract = useCallback(() => {
    setTappedAlert(null);
    setSelectedLineKey(k => (k == null ? k : null));
  }, []);
  useEffect(() => { setAlertDeleteArmed(false); }, [tappedAlert?.id]);
  useEffect(() => { setTappedAlert(null); }, [activeTicker, period, chartInterval]);
  useEffect(() => {
    if (!tappedAlert) return;
    const id = setTimeout(() => setTappedAlert(null), alertDeleteArmed ? 4000 : 5000);
    return () => clearTimeout(id);
  }, [tappedAlert, alertDeleteArmed]);
  useEffect(() => { if (!tabFocused) setTappedAlert(null); }, [tabFocused]);
  // Optimistic alert lines, TradingView-style — the line itself is the
  // confirmation (no toasts): a created alert draws the instant ⊕ is tapped,
  // a deleted one disappears the instant delete is confirmed. Both roll
  // back (with an error toast) if the write fails.
  const [pendingAlerts, setPendingAlerts] = useState<{ id: string; ticker: string; price: number }[]>([]);
  const [deletedAlertIds, setDeletedAlertIds] = useState<Set<string>>(() => new Set());
  const chartWatchZones: ChartWatchZone[] = useMemo(() => {
    const saved = (allKeyLevels ?? [])
      .filter(l => l.ticker === activeTicker && (l.status === 'watching' || l.status === 'confirmed'))
      .filter(l => !deletedAlertIds.has(l.id));
    const zones: ChartWatchZone[] = saved.map(l => ({
      id: l.id, low: l.level_low, high: l.level_high, direction: l.direction,
      status: l.status as 'watching' | 'confirmed', zoneType: l.zone_type ?? 'trade',
    }));
    for (const p of pendingAlerts) {
      if (p.ticker !== activeTicker) continue;
      // Drop the placeholder once the real level has arrived.
      if (saved.some(l => Math.abs(l.level_high - p.price) < 0.005 && Math.abs(l.level_low - p.price) < 0.005)) continue;
      zones.push({ id: p.id, low: p.price, high: p.price, direction: 'either', status: 'watching', zoneType: 'trade' });
    }
    return zones;
  }, [allKeyLevels, activeTicker, deletedAlertIds, pendingAlerts]);
  // Housekeeping: forget placeholders/deletions once the server agrees.
  useEffect(() => {
    const levels = allKeyLevels ?? [];
    setPendingAlerts(prev => {
      const next = prev.filter(p => !levels.some(l => l.ticker === p.ticker
        && Math.abs(l.level_high - p.price) < 0.005 && Math.abs(l.level_low - p.price) < 0.005));
      return next.length === prev.length ? prev : next;
    });
    setDeletedAlertIds(prev => {
      if (!prev.size) return prev;
      const live = new Set(levels.filter(l => l.status === 'watching' || l.status === 'confirmed').map(l => l.id));
      const next = new Set([...prev].filter(id => live.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [allKeyLevels]);

  const { mutateAsync: createKeyLevel } = useCreateKeyLevel();
  // Long-press on the TV chart resolved to a price — create a crossing alert
  // there. Direction 'either' = notify when a 1m bar closes through the
  // level from either side (TradingView's "Crossing" semantics).
  const createAlertAt = useCallback(async (price: number) => {
    if (!user?.id) {
      toast.error('Not authenticated');
      return;
    }
    const rounded = Math.round(price * 100) / 100;
    const pendingId = `pending-${Date.now()}`;
    setPendingAlerts(prev => [...prev, { id: pendingId, ticker: activeTicker, price: rounded }]);
    try {
      await createKeyLevel({
        userId: user.id,
        ticker: activeTicker,
        direction: 'either',
        levelLow: rounded,
        levelHigh: rounded,
        source: 'self',
        zoneType: 'trade',
      });
      // No toast — the line that just appeared is the confirmation.
    } catch (e) {
      setPendingAlerts(prev => prev.filter(p => p.id !== pendingId));
      toast.error(e instanceof Error ? e.message : 'Failed to set the alert');
    }
  }, [user?.id, activeTicker, createKeyLevel, toast]);

  // ── Chart-set exits (inline exit lines spec 2026-11-10) ────────────
  // Long-press → a pending line with + / TP / SL chips (TP and SL only when
  // a contract is open on this ticker); a chip saves at once through the
  // same PATCH /exits the edit sheet used. Tap a set line to select it:
  // × deletes it, dragging moves it and saves on release, and a line dragged
  // across the current price brings the chips back instead of flipping.
  // No sheet anywhere in this path.
  const exitTrades = useMemo(() => overlayTrades
    .filter(t => (t.live?.qty_remaining ?? 0) > 0)
    .map(t => {
      const pos = overlayPositions.find(p => p.strategy_id === t.strategyId);
      return { strategyId: t.strategyId, direction: (pos?.direction === 'PUT' ? 'PUT' : 'CALL') as 'CALL' | 'PUT',
               live: t.live as ExitLive };
    }), [overlayTrades, overlayPositions]);
  // The chips act on the trade whose lines are drawn (§1.1) — the same pick
  // the overlay makes: the selected marker's trade, else the latest one.
  const exitTrade = exitTrades.find(t => t.strategyId === selectedTradeKey) ?? exitTrades[exitTrades.length - 1] ?? null;
  const exitChips = useMemo(() => chipState(exitTrade?.live), [exitTrade?.live]);
  const [selectedLineKey, setSelectedLineKey] = useState<string | null>(null);
  const [pendingExit, setPendingExit] = useState<PendingExitCommand | null>(null);
  const pendingSeqRef = useRef(0);
  // The line dragged across the price, kept in place until a chip or a
  // dismissal decides it (§1.3).
  const pendingOriginRef = useRef<string | null>(null);
  const { mutate: saveExits } = useUpdateStrategyExits();
  useEffect(() => { setSelectedLineKey(null); pendingOriginRef.current = null; }, [activeTicker]);
  const runExitPlan = useCallback((plan: ExitPlan, after: () => void) => {
    if (!exitTrade) return;
    // The chart never invents a guard: anything else is the backend's reason.
    if ('error' in plan) { toast.error(plan.error); after(); return; }
    saveExits({ strategy_id: exitTrade.strategyId, ...plan.body } as any, {
      onSuccess: () => { toast.success(plan.done); after(); },
      onError: (e: Error) => { toast.error(e.message || 'Save failed — nothing changed'); after(); },
    });
  }, [exitTrade, saveExits, toast]);
  // + chip: the alert path, unchanged (the page hides its pending line).
  const handleAddAlertAtPrice = createAlertAt;
  const handleExitChip = useCallback((kind: 'tp' | 'sl', price: number) => {
    if (!exitTrade) return;
    const plan = planChip(kind, price, exitTrade.live, pendingOriginRef.current);
    if ('error' in plan) { toast.error(plan.error); return; }      // pending line stays up
    saveExits({ strategy_id: exitTrade.strategyId, ...plan.body } as any, {
      onSuccess: () => {
        toast.success(plan.done);
        pendingOriginRef.current = null;
        setSelectedLineKey(null);
        setPendingExit({ id: ++pendingSeqRef.current, show: false });
      },
      // A failed save keeps the pending line so the tap can be retried.
      onError: (e: Error) => toast.error(e.message || 'Save failed — nothing changed'),
    });
  }, [exitTrade, saveExits, toast]);
  const handlePendingDismiss = useCallback(() => {
    pendingOriginRef.current = null;
    setSelectedLineKey(null);     // re-sends the overlay: a held line snaps back
  }, []);
  const handleTradeLineTap = useCallback((key: string) => setSelectedLineKey(key), []);
  const lineByKey = (key: string) => overlayFrame?.lines.find(l => l.key === key) ?? null;
  const handleTradeLineDrag = useCallback((key: string, price: number, phase: 'move' | 'end', legacy = false) => {
    if (phase !== 'end' || !exitTrade) return;
    const line = overlayFrame?.lines.find(l => l.key === key);
    if (!line) { setSelectedLineKey(null); return; }
    if (crossesPrice(line.kind, price, overlayFrame?.stock ?? null, exitTrade.direction)) {
      setSelectedLineKey(null);   // the line goes back where it was…
      if (legacy) {
        toast.info('Switching a line between TP and SL is done on the TradingView chart');
        return;
      }
      // …and the chips come back at the dragged price.
      pendingOriginRef.current = key;
      setPendingExit({ id: ++pendingSeqRef.current, show: true, price: Math.round(price * 100) / 100 });
      return;
    }
    runExitPlan(planMove(key, line.kind, price, exitTrade.live, overlayFrame?.quote ?? null), () => setSelectedLineKey(null));
  }, [exitTrade, overlayFrame, runExitPlan, toast]);
  const handleTradeLineDelete = useCallback((key: string) => {
    const line = lineByKey(key);
    if (!line || !exitTrade) return;
    runExitPlan(planDelete(key, line.kind, exitTrade.live), () => setSelectedLineKey(null));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [exitTrade, overlayFrame, runExitPlan]);
  const handleWatchConfirm = async (draft: ChartWatchDraft): Promise<boolean> => {
    if (!user?.id) {
      toast.error('Not authenticated');
      return false;
    }
    try {
      await createKeyLevel({
        userId: user.id,
        ticker: activeTicker,
        direction: draft.direction,
        levelLow: draft.low,
        levelHigh: draft.high,
        source: 'self',
        zoneType: draft.zoneType,
      });
      toast.success(
        draft.high - draft.low < 0.005
          ? `${draft.zoneType === 'investment' ? 'Investment zone' : 'Watching'} ${activeTicker} $${draft.high.toFixed(2)}`
          : `${draft.zoneType === 'investment' ? 'Investment zone' : 'Watching'} ${activeTicker} $${draft.low.toFixed(2)}–$${draft.high.toFixed(2)}`,
      );
      return true;
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to save the watch level');
      return false;
    }
  };

  // Delete a watch zone straight from the chart — AdvancedPriceChart already
  // confirmed with the user via its own Alert; this just does the actual
  // cancel (same soft-delete useCancelKeyLevel/KeyLevelsList.tsx uses).
  const { mutate: cancelKeyLevel } = useCancelKeyLevel();
  const handleDeleteWatchZone = (zoneId: string) => {
    cancelKeyLevel(zoneId, {
      onSuccess: () => toast.info('Watch zone removed'),
      onError: (e: Error) => toast.error(e.message || 'Failed to remove the watch level'),
    });
  };

  const { mutateAsync: updateKeyLevel } = useUpdateKeyLevel();
  const handleUpdateWatchZone = async (zoneId: string, draft: ChartWatchDraft): Promise<boolean> => {
    if (!user?.id) {
      toast.error('Not authenticated');
      return false;
    }
    try {
      await updateKeyLevel({
        levelId: zoneId,
        userId: user.id,
        direction: draft.direction,
        levelLow: draft.low,
        levelHigh: draft.high,
        zoneType: draft.zoneType,
      });
      toast.success('Watch zone updated');
      return true;
    } catch (e) {
      toast.error(e instanceof Error ? e.message : 'Failed to update the watch level');
      return false;
    }
  };

  // ── Ticker tape headline — the old identity header (ticker, price,
  // day change) is gone; that info now lives in the global TickerTape via
  // ChartTapeContext while this tab is mounted. ──────────────────────────
  const { setInfo: setTapeInfo } = useChartTape();
  const tapeSignal = chart.technicals.data?.signal ?? null;
  // Header pill = the same lens the strip leads with (spec §2.2): the open
  // trade's side, else the derived intraday side — just direction + score
  // ("CALL +4"). The lens names and the other lens live in the Technicals
  // sheet; no second pill (0.8 device feedback).
  const tapeLens = useMemo<ChartTapeLens | null>(() => {
    const v = resolveLens(chart.technicals.data, tradeSide);
    if (!v) return null;
    if (v.comp) return { side: v.side, text: `${v.side} ${fmtScore(v.comp.total)}`, other: null };
    // No composite for the lens side — the higher side, like the strip. The
    // pill's side (its color) follows the side named in the text.
    const call = v.call?.total ?? 0;
    const put = v.put?.total ?? 0;
    const side: 'CALL' | 'PUT' = put > call ? 'PUT' : 'CALL';
    return { side, text: `${side} ${fmtScore(side === 'PUT' ? put : call)}`, other: null };
  }, [chart.technicals.data, tradeSide]);
  const openContracts = useCallback(() => setContractsModalOpen(true), []);

  // Composite technicals: the strip (score badge + chips) opens its sheet,
  // and Review Entry leaves the sheet for the contract chain (→ trade sheet
  // → confirm).
  const [technicalsOpen, setTechnicalsOpen] = useState(false);
  const openTechnicalsSheet = useCallback(() => setTechnicalsOpen(true), []);
  const reviewEntryFromTechnicals = useCallback(() => {
    // The bottom sheet is a native Modal — let it dismiss before the
    // contracts modal presents (iOS drops a modal opened mid-dismiss).
    setTechnicalsOpen(false);
    setTimeout(() => setContractsModalOpen(true), 350);
  }, []);
  const openSearch = useCallback(() => setSearchOpen(true), []);
  // The tape itself is published by ChartLivePane (it needs the live
  // price); this only feeds it the non-price fields.
  const isFocused = useIsFocused();

  // Top inset as padding; the BOTTOM inset is handed to the last element
  // (toolbar, or the positions pager when open) as its own padding, so its
  // background runs to the screen edge — a SafeAreaView left an empty band
  // under the toolbar, and that height now goes to the chart instead.
  const safeInsets = useSafeAreaInsets();
  // Mostly reclaimed: the bottom-most element (the live account strip) sits
  // just above the home indicator instead of leaving the full ~34px inset as
  // an empty band. The strip itself gives the ticker wheel thumb room above
  // the screen edge so vertical drags don't slide off.
  const bottomInset = Math.max(safeInsets.bottom - 26, 2);

  return (
    <View style={{ flex: 1, backgroundColor: colors.background, paddingTop: topInset ?? safeInsets.top }}>
      {/* Technicals strip — right below the global ticker tape, toggleable
          in Chart settings. */}
      {/* Trade status row: only when something about the overlay needs
          saying — SIM, lines that can't be drawn (and why), or a frame that
          hasn't arrived. A missing line always explains itself (§3.3). */}
      {tradeMode && (overlayFrame?.sim || overlayUnavailable || overlayFrame?.linesNote) ? (
        <View style={{ flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', paddingHorizontal: 12, paddingRight: headerRightInset || 12, paddingTop: 4, gap: 8 }}>
          {overlayFrame?.sim && (
            <Text style={{ color: '#111', backgroundColor: colors.warning, fontSize: 10, fontWeight: '800', paddingHorizontal: 5, borderRadius: 4, overflow: 'hidden' }}>SIM</Text>
          )}
          {overlayUnavailable ? (
            <Text style={{ color: colors.warning, fontSize: 11, fontWeight: '600' }}>
              Trade overlay unavailable — no live price for the open trade yet
            </Text>
          ) : overlayFrame?.linesNote ? (
            <Text style={{ color: colors.warning, fontSize: 11, fontWeight: '600' }}>{overlayFrame.linesNote}</Text>
          ) : null}
        </View>
      ) : null}
      {chart.showStrip && (
        <View style={{ paddingHorizontal: 12, paddingRight: headerRightInset || 12, paddingTop: 4 }}>
          <ChartTechnicalsStrip
            check={chart.technicals.data}
            isLoading={chart.technicals.isLoading}
            colors={colors}
            onPress={openTechnicalsSheet}
            tradeSide={tradeSide}
          />
        </View>
      )}
      {/* Chart — fills everything above the toolbar now that the identity
          header, ticker chips, and chrome rows are gone. Keyed on the
          ticker so switching fully remounts it (see the old comment). */}
      {/* paddingBottom keeps the plot (time axis, newest candles) above the
          floating pills; the area's background still runs under them. */}
      <View style={{ flex: 1, minHeight: screenH * 0.5, paddingHorizontal: 12, paddingTop: 8, paddingBottom: CHART_PILLS_CLEARANCE }} onLayout={onChartAreaLayout}>
        {chartAreaHeight > 0 && (
          <ChartLivePane
            ticker={activeTicker}
            stockData={stockData}
            tapeActive={isFocused && active}
            streamActive={active}
            tapeSignal={tapeSignal}
            tapeLens={tapeLens}
            tapeLoading={tickerLoading && !stockData}
            onSignalPress={openContracts}
            onTickerPress={openSearch}
            setTapeInfo={setTapeInfo}
            isBrief={briefTickers.has(activeTicker)}
            onStreamFresh={handleStreamFresh}
            renderChart={({ streamPrice, streamPriceAt, resolvedLivePrice, displayPositive }) => (
              useTVChart ? (
                <TVChart
                  key={activeTicker}
                  style={{ flex: 1 }}
                  data={historyData}
                  isLoading={historyLoading || historyIsStale}
                  autoZones={autoZones}
                  watchZones={chartWatchZones}
                  orbRange={effectiveOrb}
                  showOrbRange={chart.showOrb && (period === '1D' || period === '1W')}
                  sessionReferenceLines={sessionReferenceLines}
                  showSessionLines={chart.chartSettings.showSessionLines}
                  // Includes the ticker's Morning Brief trigger / stop (+ target on legacy).
                  referenceLines={chartReferenceLines}
                  levelBands={briefLevelBands}
                  livePrice={streamPrice}
                  livePriceAt={streamPriceAt}
                  onAutoZoneTap={handleTVAutoZoneTap}
                  onWatchZoneTap={handleTVWatchZoneTap}
                  selectedWatchZoneId={tappedAlert?.id ?? null}
                  onChartInteract={onChartInteract}
                  resetKey={`${activeTicker}:${period}:${chartInterval}`}
                  emas={chart.emaOverlays}
                  mode={tvMode}
                  // Always on, like TradingView: press-and-hold shows the
                  // crosshair with its price + date/time labels. ("Data points"
                  // only applies to the legacy engine.)
                  crosshair
                  visibleSeconds={tvVisibleSeconds}
                  onRequestMoreHistory={lazyHistory.loadMore}
                  historyExhausted={lazyHistory.exhausted}
                  onAddAlertAtPrice={handleAddAlertAtPrice}
                  tradeOverlay={overlayFrame}
                  onTradeMarkerPress={handleTradeMarkerPress}
                  selectedTradeLineKey={selectedLineKey}
                  onTradeLineTap={handleTradeLineTap}
                  onTradeLineDrag={handleTradeLineDrag}
                  tradeDirection={exitTrade?.direction ?? null}
                  exitChips={exitChips}
                  pendingExit={pendingExit}
                  onExitChip={handleExitChip}
                  onPendingDismiss={handlePendingDismiss}
                  onTradeLineDelete={handleTradeLineDelete}
                />
              ) : (
                <AdvancedPriceChart
                  key={activeTicker}
                  data={historyData ?? undefined}
                  isLoading={historyLoading || historyIsStale}
                  period={period}
                  onPeriodChange={setPeriod}
                  positive={displayPositive}
                  // onLayout measures the padded box — take the pill
                  // clearance back off so the plot ends above the pills.
                  height={Math.max(220, chartAreaHeight - CHART_PILLS_CLEARANCE)}
                  orbRange={effectiveOrb}
                  showOrbRange={chart.showOrb}
                  livePrice={resolvedLivePrice ?? null}
                  watchZones={chartWatchZones}
                  autoZones={autoZones}
                  zoneContext={zoneContext}
                  onWatchConfirm={handleWatchConfirm}
                  onDeleteWatchZone={handleDeleteWatchZone}
                  onUpdateWatchZone={handleUpdateWatchZone}
                  resetKey={activeTicker}
                  sessionReferenceLines={sessionReferenceLines}
                  // Includes the ticker's Morning Brief trigger / stop (+ target on legacy).
                  referenceLines={chartReferenceLines}
                  settings={chart.chartSettings}
                  tradeLines={legacyTradeLines}
                  tradeMarker={legacyTradeMarker}
                  selectedTradeLineKey={selectedLineKey}
                  onTradeLineTap={handleTradeLineTap}
                  onTradeLineDragEnd={(key, price) => handleTradeLineDrag(key, price, 'end', true)}
                  tradeQuote={overlayFrame?.quote ?? null}
                />
              )
            )}
          />
        )}
        {/* Away catch-up in flight (Fix D): the missing candles are being
            fetched right now. A small pill, not a skeleton — the existing
            candles are still valid, this only says the newest ones are
            being drawn. Drops down when the alert pill is showing so the
            two never stack. */}
        {(lazyHistory.catchingUp || legacyCatchingUp || awaitingFreshAfterForeground) && (
          <View style={{ position: 'absolute', top: tappedAlert ? 64 : 16, left: 0, right: 0, alignItems: 'center' }} pointerEvents="none">
            <View style={{ flexDirection: 'row', alignItems: 'center', backgroundColor: colors.card, borderRadius: 10, borderWidth: 1, borderColor: colors.border, paddingVertical: 6, paddingHorizontal: 12, gap: 8 }}>
              <ActivityIndicator size="small" color={colors.textSecondary} />
              <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }}>Updating…</Text>
            </View>
          </View>
        )}
        {/* Tapped alert line → TradingView-style pill with delete. */}
        {tappedAlert && (
          <View style={{ position: 'absolute', top: 16, left: 0, right: 0, alignItems: 'center' }} pointerEvents="box-none">
            <View style={{ flexDirection: 'row', alignItems: 'center', backgroundColor: colors.card, borderRadius: 10, borderWidth: 1, borderColor: colors.border, paddingVertical: 8, paddingHorizontal: 14, gap: 10, shadowColor: '#000', shadowOpacity: 0.3, shadowRadius: 8, elevation: 6 }}>
              <Text style={{ color: colors.text, fontSize: 14, fontWeight: '600' }}>
                {tappedAlert.ticker} Crossing {tappedAlert.level_high.toFixed(2)}
              </Text>
              <View style={{ width: 1, alignSelf: 'stretch', backgroundColor: colors.border }} />
              <Pressable
                onPress={() => {
                  // First tap arms (red "Delete"); the second deletes.
                  if (!alertDeleteArmed) { setAlertDeleteArmed(true); return; }
                  const id = tappedAlert.id;
                  setTappedAlert(null);
                  // Line disappears right away — that's the confirmation.
                  setDeletedAlertIds(prev => new Set(prev).add(id));
                  cancelKeyLevel(id, {
                    onError: (e: Error) => {
                      setDeletedAlertIds(prev => { const n = new Set(prev); n.delete(id); return n; });
                      toast.error(e.message || 'Failed to delete the alert');
                    },
                  });
                }}
                hitSlop={10}
                accessibilityLabel={alertDeleteArmed ? 'Confirm delete alert' : 'Delete alert'}
                style={alertDeleteArmed ? { flexDirection: 'row', alignItems: 'center', gap: 4, backgroundColor: colors.error, borderRadius: 7, paddingHorizontal: 9, paddingVertical: 4 } : undefined}
              >
                <Ionicons name="trash-outline" size={alertDeleteArmed ? 15 : 18} color={alertDeleteArmed ? '#fff' : colors.text} />
                {alertDeleteArmed && <Text style={{ color: '#fff', fontSize: 13, fontWeight: '800' }}>Delete</Text>}
              </Pressable>
              <Pressable onPress={() => setTappedAlert(null)} hitSlop={10} accessibilityLabel="Dismiss">
                <Ionicons name="close" size={16} color={colors.textSecondary} />
              </Pressable>
            </View>
          </View>
        )}
        {/* Bottom toolbar — two floating pills (ticker + interval wheels |
            tools) over the bottom of the chart, which runs under them. */}
        <ChartBottomToolbar
          tickers={effectiveTickerList}
          activeTicker={activeTicker}
          onSelectTicker={setSelectedTicker}
          onSearchPress={() => setSearchOpen(true)}
          isFollowed={isActiveFollowed}
          onToggleFollow={handleToggleFollow}
          period={period}
          onPeriodChange={setPeriod}
          interval={chartInterval}
          allowedIntervals={allowedIntervals}
          onIntervalChange={setChartInterval}
          technicalsContent={
            <TechnicalsSheet
              check={chart.technicals.data}
              isLoading={chart.technicals.isLoading}
              error={chart.technicals.error}
              onReviewEntry={reviewEntryFromTechnicals}
              tradeSide={tradeSide}
            />
          }
          technicalsOpen={technicalsOpen}
          onTechnicalsOpenChange={setTechnicalsOpen}
          positioningContent={<OptionsPositioningPanel ticker={activeTicker} />}
          settingsSections={chart.sections}
          onPositionsPress={toggleExpanded}
          openPositionCount={totalPositionsForTicker}
          tickerStatus={tickerStatus}
        />
      </View>

      {/* Bottom slot, position-aware: the live account summary when this
          ticker has no open position (not tappable), else a compact
          position strip pager that expands in place into the full cards
          (pushing the chart up — it keeps its min-height guard). The
          toolbar's positions button drives the same expanded state. */}
      {/* Collapsed: unmounted — its rows each hold a live-price socket. */}
      {active && <ChartPositionStrip
        data={positionsData}
        ticker={activeTicker}
        expanded={expanded}
        onExpandedChange={setExpanded}
        onLiveUpdate={handlePositionLiveUpdate}
        bottomInset={bottomInset}
      />}

      <SearchBottomSheet
        visible={searchOpen}
        onClose={() => setSearchOpen(false)}
        onSelectTicker={openTicker}
      />

      <TickerContractsModal
        ticker={activeTicker}
        visible={contractsModalOpen}
        onClose={() => setContractsModalOpen(false)}
        hasOptions={stockData?.has_options}
      />

      {/* Auto zone tapped in the TV chart — the legacy chart opens its
          own sheet internally; TVChart reports up here instead. */}
      <ZoneDetailSheet
        zone={tvZoneSheetZone}
        context={zoneContext}
        onClose={() => setTvZoneSheetZone(null)}
      />
    </View>
  );
}


/** Live values the chart engine needs — see ChartLivePane. */
interface ChartLiveValues {
  /** Streamed only (Alpaca, else /ws/prices) — never the REST snapshot,
   *  which can be minutes old and would paint a stale forming candle. */
  streamPrice: number | null;
  /** Wall-clock ms of the last tick behind `streamPrice` (from whichever
   *  stream source is in use), or null before the first tick. TVChart
   *  gates its forming bar on it — a tick older than
   *  FORMING_BAR_FRESH_MS is stale and never seeds the bar. */
  streamPriceAt: number | null;
  /** Streamed, else the REST snapshot (legacy engine + tape). */
  resolvedLivePrice: number | null;
  displayPositive: boolean;
}

const TAPE_PUBLISH_MS = 1_000;

/**
 * Owns the live price for the active ticker and renders the chart engine
 * through `renderChart`. Kept out of ChartsContent so a price update re-
 * renders only this pane and the engine — not the whole screen (toolbar,
 * positions, settings sections). Also publishes the global ticker tape,
 * with the price throttled to once a second.
 *
 * Price source: the real-time per-ticker Alpaca stream when selected in
 * Profile (useChartPriceSource), falling back to the shared /ws/prices feed
 * (useMarketStream — stays subscribed regardless of source, so a bad
 * Alpaca connection falls back instantly) or the last REST snapshot.
 */
function ChartLivePane({
  ticker, stockData, tapeActive, streamActive = true, tapeSignal, tapeLens, tapeLoading, onSignalPress, onTickerPress, setTapeInfo, renderChart,
  isBrief = false, onStreamFresh,
}: {
  ticker: string;
  /** In the Morning Brief — the tape shows an "MB" tag by the symbol. */
  isBrief?: boolean;
  stockData: { current_price?: number | null; price_change?: number | null; price_change_percent?: number | null } | undefined;
  tapeActive: boolean;
  /** Live price subscriptions on (off while the chart overlay is collapsed). */
  streamActive?: boolean;
  tapeSignal: ChartTapeInfo['signal'];
  tapeLens: ChartTapeLens | null;
  tapeLoading: boolean;
  onSignalPress: () => void;
  onTickerPress: () => void;
  setTapeInfo: (info: ChartTapeInfo | null) => void;
  renderChart: (live: ChartLiveValues) => React.ReactNode;
  /** Called the moment the stream price is fresh again — lets the parent
   *  clear the post-foreground "Updating…" hold (see
   *  awaitingFreshAfterForeground). */
  onStreamFresh?: () => void;
}) {
  const { source: chartPriceSource } = useChartPriceSource();
  const useAlpacaStream = chartPriceSource === 'alpaca';
  const chartStream = useChartLiveStream(ticker, useAlpacaStream && streamActive);
  const { livePrices, livePricesAt } = useMarketStream([ticker], { enabled: streamActive });
  const alpacaUsable = useAlpacaStream && !chartStream.error && chartStream.price != null;
  const streamPrice = alpacaUsable ? chartStream.price! : livePrices[ticker] ?? null;
  const streamPriceAt = alpacaUsable ? chartStream.priceAt : livePricesAt[ticker] ?? null;
  const resolvedLivePrice = streamPrice ?? stockData?.current_price ?? null;

  // Report the first fresh tick after a foreground (or any reconnect) so
  // the parent can drop its "Updating…" hold — the forming bar is only
  // re-seeded from a fresh tick, so this is also the moment the latest
  // candle becomes trustworthy again.
  useEffect(() => {
    if (streamPriceAt != null && Date.now() - streamPriceAt <= FORMING_BAR_FRESH_MS) {
      onStreamFresh?.();
    }
  }, [streamPriceAt, onStreamFresh]);

  const dayRefPrice = (stockData?.current_price != null && stockData?.price_change != null)
    ? stockData.current_price - stockData.price_change
    : undefined;
  const liveChange = (resolvedLivePrice != null && dayRefPrice != null)
    ? resolvedLivePrice - dayRefPrice
    : stockData?.price_change ?? null;
  const liveChangePercent = dayRefPrice
    ? ((liveChange ?? 0) / dayRefPrice) * 100
    : stockData?.price_change_percent ?? null;
  const displayPositive = (liveChange ?? 0) >= 0;

  // Tape price, throttled: the tape re-renders app-wide, so it gets at most
  // one price a second (trailing edge — the latest price always lands).
  const [tapePrice, setTapePrice] = useState<{ price: number | null; change: number | null; pct: number | null }>(
    { price: resolvedLivePrice, change: liveChange, pct: liveChangePercent },
  );
  const lastTapeAt = useRef(0);
  useEffect(() => {
    const next = { price: resolvedLivePrice, change: liveChange, pct: liveChangePercent };
    const wait = TAPE_PUBLISH_MS - (Date.now() - lastTapeAt.current);
    if (wait <= 0) {
      lastTapeAt.current = Date.now();
      setTapePrice(next);
      return;
    }
    const t = setTimeout(() => { lastTapeAt.current = Date.now(); setTapePrice(next); }, wait);
    return () => clearTimeout(t);
  }, [resolvedLivePrice, liveChange, liveChangePercent]);

  // Tabs stay mounted when you switch away, so unmount cleanup alone never
  // ran — the tape kept showing this chart's ticker on every other screen.
  // Publish only while focused; clear the moment it blurs.
  useEffect(() => {
    if (!tapeActive) {
      setTapeInfo(null);
      return;
    }
    setTapeInfo({
      ticker,
      price: tapePrice.price,
      change: tapePrice.change,
      changePct: tapePrice.pct,
      signal: tapeSignal,
      lens: tapeLens,
      loading: tapeLoading,
      brief: isBrief,
      onSignalPress,
      onTickerPress,
    });
    return () => setTapeInfo(null);
  }, [tapeActive, ticker, tapePrice, tapeSignal, tapeLens, tapeLoading, isBrief, onSignalPress, onTickerPress, setTapeInfo]);

  return <>{renderChart({ streamPrice, streamPriceAt, resolvedLivePrice, displayPositive })}</>;
}

/** Route wrapper — feeds ?ticker= deep links into ChartsContent. */
export default function ChartsScreen() {
  const { ticker: tickerParam } = useLocalSearchParams<{ ticker?: string }>();
  return <ChartsContent initialTicker={tickerParam ?? null} />;
}
