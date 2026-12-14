/**
 * TickerTape — thin dark auto-scrolling market strip pinned to the very top of
 * the app, above the AppHeader (CollectPure-style).
 *
 * Tap anywhere on the tape to cycle the data source:
 *   Market Stream → Trending → Gainers → Losers → Active → (loop)
 *
 * On each tap the current marquee fades out, the new mode's title fades in at the
 * center, then — once that mode's data is ready — the title fades out and the new
 * marquee fades in. "Market Stream" is the live websocket feed; the rest come
 * from the Yahoo watchlists endpoint.
 *
 * Coloring:
 *   • Market Stream — a ticker's price is green above its ORB high, red below its
 *     ORB low, and the default color while inside the range or outside market
 *     hours (no ORB levels set).
 *   • Movers modes — price colored green/red by the day's percent change.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { View, Text, Animated, Easing, StyleSheet, Pressable, ActivityIndicator } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { router } from 'expo-router';
import { Ionicons } from '@expo/vector-icons';
import { useThemeColors } from '@/lib/useColorScheme';
import { useMarketStream } from '@/hooks/useMarketStream';
import { useWatchlists } from '@/hooks/queries/watchlist/useWatchlist';
import { useORBMonitoringState } from '@/hooks/queries/orb/useORBMonitoringState';
import { useOrbHubHealth } from '@/hooks/queries/orb/useOrbHubHealth';
import { usePendingConfirmations } from '@/hooks/queries/strategy/usePendingConfirmations';
import { useStrategyLivePrice } from '@/hooks/queries/strategy/useStrategyLivePrice';
import { useAccountValueDisplay } from '@/hooks/queries/strategy/useAccountValueDisplay';
import { useSellStatus, type SellStatus } from '@/hooks/useSellStatus';
import { useOptionStreamReconnectEvent } from '@/hooks/queries/strategy/useOptionStreamReconnectEvent';
import { Skeleton } from '@/common/components/ui/Skeleton';
import { useChartTape } from '@/common/components/ui/ChartTapeContext';
import { signalMeta } from '@/common/components/ticker/ChartTechnicals';
import type { WatchlistStock } from '@/common/types/watchlist';

// Live-stream symbols (SPY arrives on its own field; the rest via livePrices).
const STREAM_TICKERS = ['SPY', 'QQQ', 'IWM', 'AAPL', 'TSLA', 'NVDA', 'MSFT', 'AMZN'];
const SCROLL_SPEED_PX_PER_SEC = 45;

type ModeKey = 'stream' | 'trending' | 'gainers' | 'losers' | 'most_active';
const MODES: { key: ModeKey; label: string }[] = [
  { key: 'stream', label: 'Market Stream' },
  { key: 'trending', label: 'Trending' },
  { key: 'gainers', label: 'Gainers' },
  { key: 'losers', label: 'Losers' },
  { key: 'most_active', label: 'Active' },
];

interface TapeItem {
  symbol: string;
  value: string;
  valueColor?: string;
}

const fmtPct = (c: number | null | undefined): string => {
  if (c == null) return '';
  return c >= 0 ? `+${c.toFixed(2)}%` : `${c.toFixed(2)}%`;
};

const fmtMoney = (v: number): string =>
  `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function TapeRow({
  items,
  onWidth,
  colors,
}: {
  items: TapeItem[];
  onWidth?: (w: number) => void;
  colors: ReturnType<typeof useThemeColors>;
}) {
  return (
    <View
      style={styles.row}
      onLayout={onWidth ? e => onWidth(e.nativeEvent.layout.width) : undefined}
    >
      {items.map((item, i) => (
        <View key={`${item.symbol}-${i}`} style={styles.item}>
          <Text style={[styles.symbol, { color: colors.tapeText }]}>${item.symbol}</Text>
          <Text style={[styles.value, { color: item.valueColor ?? colors.tapeText }]}>
            {item.value}
          </Text>
          <Text style={[styles.dot, { color: colors.tapeMuted }]}>•</Text>
        </View>
      ))}
    </View>
  );
}

/**
 * One "Selling…" / "Sold…" line in the sell-status takeover (see the
 * `sellStatuses.length > 0` branch below). Split out from TickerTape itself
 * because it needs its own useStrategyLivePrice subscription while selling —
 * a hook can't be called conditionally per array item inline in the parent.
 */
function SellStatusLine({ status, colors }: { status: SellStatus; colors: ReturnType<typeof useThemeColors> }) {
  const { data } = useStrategyLivePrice(status.strategyId, status.phase === 'selling');
  const livePrice = data?.mid_price ?? null;

  const pnlSuffix = status.pnl != null
    ? ` (${status.pnl >= 0 ? '+' : '-'}$${Math.abs(status.pnl).toFixed(2)})`
    : '';
  const label = status.phase === 'selling'
    ? `Selling ${status.qty} ${status.contractLabel}${livePrice != null ? ` ($${livePrice.toFixed(2)})` : ''}`
    : `Sold ${status.qty} ${status.contractLabel} at $${(status.price ?? 0).toFixed(2)}${pnlSuffix}`;
  // Reflect win/loss once it's known, same green/red convention as PnL
  // everywhere else in the app — not just a flat "sold" green regardless of
  // whether this particular sell actually made money.
  const color = status.phase === 'selling'
    ? colors.warning
    : status.pnl != null && status.pnl < 0
      ? colors.error
      : colors.success;

  // Same PAPER/LIVE color convention as PendingConfirmationCard's account
  // badge — real money selling reads as more urgent than paper.
  const modeTag = status.paperMode ? 'PAPER' : 'LIVE';
  const modeColor = status.paperMode ? '#FF9F0A' : colors.error;

  return (
    <View style={styles.item}>
      <Text style={[styles.confirmText, { color }]} numberOfLines={1}>
        <Text style={{ color: modeColor, fontWeight: '800' }}>[{modeTag}] </Text>
        {label}
      </Text>
      <Text style={[styles.dot, { color: colors.tapeMuted }]}>•</Text>
    </View>
  );
}

/**
 * The tape's live dot in chart mode. Three states, in priority order:
 *  - updating: a spinner while the chart catches up (away-gap candles
 *    fetching, the post-foreground hold until the first fresh tick, or
 *    a stale-recovery reload). When it clears, the spinner contracts
 *    and fades as the solid dot grows through it — one object settling
 *    into "live and accurate", not a swap.
 *  - stale: bars no longer match the market and recovery isn't
 *    actively healing them — a solid amber dot with a slow pulse.
 *    Green must mean the candles on screen are the market (Dec 14,
 *    2026: bars froze ~25 min under a green dot).
 *  - settled: the solid dot. It (and the spinner) keep orbDotColor,
 *    so the ORB hub health meaning is continuous through the morph.
 *
 * The layout box is exactly styles.liveDot in every state — the
 * spinner is centered on it and overflows visually — so the symbol
 * and price never shift when it toggles.
 */
function LiveDotIndicator({ updating, stale, dotColor, staleColor }: {
  updating: boolean;
  stale: boolean;
  dotColor: string;
  staleColor: string;
}) {
  // 0 = spinner (updating), 1 = settled dot. Starts at the correct end
  // so mounting mid-state doesn't animate.
  const settle = useRef(new Animated.Value(updating ? 0 : 1)).current;
  // The spinner keeps spinning through the settle morph and only stops
  // once the dot has fully formed.
  const [spinning, setSpinning] = useState(updating);
  const firstRender = useRef(true);
  useEffect(() => {
    if (firstRender.current) { firstRender.current = false; return; }
    if (updating) setSpinning(true);
    const anim = Animated.timing(settle, {
      toValue: updating ? 0 : 1,
      // Settling into the dot is the deliberate, slower morph; spinning
      // back up is quick so a new catch-up reads immediately.
      duration: updating ? 200 : 550,
      easing: updating ? Easing.out(Easing.quad) : Easing.out(Easing.cubic),
      useNativeDriver: true,
    });
    anim.start(({ finished }) => {
      if (finished && !updating) setSpinning(false);
    });
    // A rapid re-flip stops this run mid-flight; the next effect run
    // animates from wherever the value sits to the new target, so the
    // final state always matches `updating`.
    return () => anim.stop();
  }, [updating, settle]);

  // Amber only shows once the spinner is done — while a recovery reload
  // runs, `updating` outranks `stale` and the dot spins. The crossfade
  // (green layer out, amber layer in) keeps heal/stale flips from
  // popping; the pulse is a slow scale breathing, ~1.6s cycle.
  const showStale = stale && !updating;
  const staleFade = useRef(new Animated.Value(showStale ? 1 : 0)).current;
  const pulse = useRef(new Animated.Value(1)).current;
  useEffect(() => {
    const fade = Animated.timing(staleFade, {
      toValue: showStale ? 1 : 0,
      duration: 350,
      easing: Easing.out(Easing.quad),
      useNativeDriver: true,
    });
    fade.start();
    if (!showStale) return () => fade.stop();
    const loop = Animated.loop(Animated.sequence([
      Animated.timing(pulse, {
        toValue: 0.82, duration: 800, easing: Easing.inOut(Easing.quad), useNativeDriver: true,
      }),
      Animated.timing(pulse, {
        toValue: 1, duration: 800, easing: Easing.inOut(Easing.quad), useNativeDriver: true,
      }),
    ]));
    loop.start();
    return () => { fade.stop(); loop.stop(); };
  }, [showStale, staleFade, pulse]);

  const spinnerOpacity = settle.interpolate({ inputRange: [0, 0.6], outputRange: [1, 0], extrapolate: 'clamp' });
  const spinnerScale = settle.interpolate({ inputRange: [0, 1], outputRange: [0.7, 0.4] });
  const dotOpacity = settle.interpolate({ inputRange: [0.35, 1], outputRange: [0, 1], extrapolate: 'clamp' });
  const dotScale = settle.interpolate({ inputRange: [0, 0.7, 1], outputRange: [0.3, 1.12, 1] });
  const settledOpacity = Animated.multiply(dotOpacity, Animated.subtract(1, staleFade));
  const staleOpacity = Animated.multiply(dotOpacity, staleFade);
  const staleScale = Animated.multiply(dotScale, pulse);

  return (
    <View
      style={styles.liveDot}
      accessibilityLabel={updating ? 'Chart updating' : stale ? 'Chart data stale' : 'Chart live'}
    >
      <Animated.View
        pointerEvents="none"
        style={[styles.liveDotSpinner, { opacity: spinnerOpacity, transform: [{ scale: spinnerScale }] }]}
      >
        <ActivityIndicator size="small" color={dotColor} animating={spinning} hidesWhenStopped={false} />
      </Animated.View>
      <Animated.View
        pointerEvents="none"
        style={[styles.liveDotSolid, { backgroundColor: dotColor, opacity: settledOpacity, transform: [{ scale: dotScale }] }]}
      />
      <Animated.View
        pointerEvents="none"
        style={[styles.liveDotSolid, { backgroundColor: staleColor, opacity: staleOpacity, transform: [{ scale: staleScale }] }]}
      />
    </View>
  );
}

export function TickerTape() {
  const colors = useThemeColors();
  const insets = useSafeAreaInsets();

  const [modeIndex, setModeIndex] = useState(0);
  const mode = MODES[modeIndex];

  // ── Trade confirmations pending — takes over the whole tape (see the early
  // return below) until every one is resolved. Polls independently of
  // PendingConfirmationProvider/Dashboard so this stays accurate even when
  // neither of those is mounted/focused. ────────────────────────────────────
  const { data: pendingList } = usePendingConfirmations();
  const pendingCount = pendingList?.length ?? 0;

  // ── Manual sell in flight / just filled — see ExitTradeModal, which closes
  // itself immediately on submit instead of blocking on the sell, and
  // useSellStatus for the "Selling…" → "Sold…" (15s) lifecycle. Checked below
  // pendingCount so an awaiting-confirmation takeover (action-required) is
  // never hidden behind a transient sell status.
  const { statuses: sellStatuses } = useSellStatus();
  const hasSellStatus = pendingCount === 0 && sellStatuses.length > 0;

  // Crossfades the sell-status overlay in/out over the (never-unmounted,
  // see the 2026-08-10 fix above) marquee, instead of it just popping in
  // and snapping back to the tracked tickers. sellOverlayMounted stays true
  // slightly longer than hasSellStatus — long enough for the fade-out to
  // finish — so the overlay isn't yanked off-screen mid-animation; nothing
  // else needs to change since the marquee underneath was already scrolling
  // the whole time and just becomes visible again as this fades to 0.
  const [sellOverlayMounted, setSellOverlayMounted] = useState(false);
  const sellOverlayOpacity = useRef(new Animated.Value(0)).current;
  useEffect(() => {
    if (hasSellStatus) {
      setSellOverlayMounted(true);
      Animated.timing(sellOverlayOpacity, {
        toValue: 1, duration: 500, easing: Easing.out(Easing.quad), useNativeDriver: true,
      }).start();
    } else if (sellOverlayMounted) {
      Animated.timing(sellOverlayOpacity, {
        toValue: 0, duration: 500, easing: Easing.in(Easing.quad), useNativeDriver: true,
      }).start(() => setSellOverlayMounted(false));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasSellStatus]);
  // sellStatuses itself is already empty by the time hasSellStatus flips
  // false and the fade-out starts — hold on to the last non-empty list so
  // the overlay keeps showing real content while it fades away instead of
  // flashing blank first.
  const lastSellStatusesRef = useRef(sellStatuses);
  if (hasSellStatus) lastSellStatusesRef.current = sellStatuses;

  // ── Option price-stream reconnect notice — see
  // useOptionStreamReconnectEvent's doc comment for what this actually is
  // (a polled, up-to-15s-late event, not a push) and why. Same
  // mounted/opacity crossfade pattern as the sell-status overlay above,
  // ranked just below it: action-in-progress still wins, but this is more
  // worth seeing than a long-press account peek.
  const { visible: showReconnectNotice } = useOptionStreamReconnectEvent();
  const hasReconnectNotice = pendingCount === 0 && !hasSellStatus && showReconnectNotice;
  const [reconnectOverlayMounted, setReconnectOverlayMounted] = useState(false);
  const reconnectOverlayOpacity = useRef(new Animated.Value(0)).current;
  useEffect(() => {
    if (hasReconnectNotice) {
      setReconnectOverlayMounted(true);
      Animated.timing(reconnectOverlayOpacity, {
        toValue: 1, duration: 500, easing: Easing.out(Easing.quad), useNativeDriver: true,
      }).start();
    } else if (reconnectOverlayMounted) {
      Animated.timing(reconnectOverlayOpacity, {
        toValue: 0, duration: 500, easing: Easing.in(Easing.quad), useNativeDriver: true,
      }).start(() => setReconnectOverlayMounted(false));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasReconnectNotice]);

  // ── Long-press peek: Live Equity / Day PnL / Options BP — LIVE account
  // only (no paper), see docs/todos/2026-09-17.md. Shown only while held
  // (onPressOut hides it) and only when neither takeover above is active —
  // those already occlude the base Pressable's touch, but this guard keeps
  // it explicit rather than relying solely on z-order.
  const { live: liveAccount, resyncing: accountResyncing } = useAccountValueDisplay();
  const [showAccountOverlay, setShowAccountOverlay] = useState(false);
  const handleTapeLongPress = () => {
    if (pendingCount > 0 || sellOverlayMounted || reconnectOverlayMounted) return;
    setShowAccountOverlay(true);
  };
  const handleTapePressOut = () => setShowAccountOverlay(false);

  // ── Data sources ──────────────────────────────────────────────────────────
  const { livePrices, spy, vix, sentiment } = useMarketStream(STREAM_TICKERS);
  const { data: watchlists, isLoading: watchlistsLoading } = useWatchlists();
  const { data: orbData } = useORBMonitoringState(false, false);
  // This dot used to reflect the price-stream websocket (`connected`), which
  // is trivially green whenever the backend process is up — it said nothing
  // about whether the ORB breakout-detection hub was actually alive, which is
  // exactly what silently died on 2026-07-09 while this dot stayed green all
  // day. Wired to the same health check as the Strategies screen's banner.
  const { data: orbHealth } = useOrbHubHealth();
  const orbDotColor = !orbHealth ? colors.tapeMuted
    : !orbHealth.market_hours ? '#F59E0B'   // outside hours — informational, not a fault
    : orbHealth.healthy       ? colors.tapeUp
    :                           colors.tapeDown;

  const orbMap = useMemo(() => {
    const m = new Map<string, { high: number | null; low: number | null }>();
    for (const item of (orbData ?? [])) {
      m.set(item.ticker, { high: item.orb_high ?? null, low: item.orb_low ?? null });
    }
    return m;
  }, [orbData]);

  const streamColor = (ticker: string, price: number | null): string => {
    const orb = orbMap.get(ticker);
    if (!orb || price == null || (orb.high == null && orb.low == null)) return colors.tapeText;
    if (orb.high != null && price > orb.high) return colors.tapeUp;
    if (orb.low != null && price < orb.low) return colors.tapeDown;
    return colors.tapeText; // inside range — leave as-is
  };

  // Items for the active mode.
  const items = useMemo<TapeItem[]>(() => {
    if (mode.key === 'stream') {
      const out: TapeItem[] = [];
      if (vix != null) out.push({ symbol: 'VIX', value: vix.toFixed(2), valueColor: colors.tapeMuted });
      for (const sym of STREAM_TICKERS) {
        const price = sym === 'SPY' ? spy : livePrices[sym];
        if (price != null) out.push({ symbol: sym, value: `$${price.toFixed(2)}`, valueColor: streamColor(sym, price) });
      }
      if (sentiment?.label) out.push({ symbol: 'MOOD', value: sentiment.label, valueColor: colors.tapeMuted });
      return out;
    }
    const list: WatchlistStock[] = (watchlists?.watchlists?.[mode.key]?.data as WatchlistStock[]) ?? [];
    return list.map(s => {
      const chg = s.change_percent ?? s.change ?? null;
      const color = chg == null ? colors.tapeText : chg >= 0 ? colors.tapeUp : colors.tapeDown;
      const price = s.price != null ? `$${s.price.toFixed(2)}` : '—';
      const pct = fmtPct(chg);
      return { symbol: s.ticker, value: pct ? `${price} ${pct}` : price, valueColor: color };
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode.key, livePrices, spy, vix, sentiment, watchlists, orbMap, colors]);

  const currentLoading = mode.key !== 'stream'
    && (watchlistsLoading || ((watchlists?.watchlists?.[mode.key]?.data?.length ?? 0) === 0));

  // Placeholder so the tape is never empty.
  const display = items.length > 0
    ? items
    : STREAM_TICKERS.map(s => ({ symbol: s, value: '—' as string }));

  // ── First-load skeleton ─────────────────────────────────────────────────────
  // Only gates the very first reveal (cold start before any stream tick has
  // landed) — mode-cycle loading already has its own title-overlay transition
  // below, so this never re-triggers on a later mode switch. Stays mounted
  // (with fading opacity) until the crossfade finishes, then unmounts.
  const everReady = items.length > 0;
  const [skeletonVisible, setSkeletonVisible] = useState(true);
  const skeletonOpacity = useRef(new Animated.Value(1)).current;
  useEffect(() => {
    if (everReady && skeletonVisible) {
      Animated.timing(skeletonOpacity, {
        toValue: 0,
        duration: 700,
        easing: Easing.out(Easing.quad),
        useNativeDriver: true,
      }).start(() => setSkeletonVisible(false));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [everReady]);
  const marqueeVisibility = skeletonOpacity.interpolate({ inputRange: [0, 1], outputRange: [1, 0] });

  // Charts-tab headline (see below) — declared up here because the marquee
  // loop depends on it.
  const { info: chartInfo } = useChartTape();
  const showChartInfo = chartInfo != null && pendingCount === 0;

  // ── Marquee scroll ──────────────────────────────────────────────────────────
  const translateX = useRef(new Animated.Value(0)).current;
  const [rowWidth, setRowWidth] = useState(0);

  // Paused while the Charts headline replaces the marquee, and restarted
  // from the top the moment it's visible again: iOS drops a native loop
  // running on a display:none'd view, so leaving the Charts tab used to
  // bring the list back frozen.
  useEffect(() => {
    if (rowWidth <= 0 || showChartInfo) return;
    translateX.setValue(0);
    const duration = (rowWidth / SCROLL_SPEED_PX_PER_SEC) * 1000;
    const anim = Animated.loop(
      Animated.timing(translateX, {
        toValue: -rowWidth,
        duration,
        easing: Easing.linear,
        useNativeDriver: true,
      }),
    );
    anim.start();
    return () => anim.stop();
  }, [rowWidth, translateX, showChartInfo]);

  const handleWidth = (w: number) => {
    // A display:none'd marquee (Charts headline showing) can report 0 —
    // keep the last real width so the loop resumes intact.
    if (w <= 0) return;
    // Ignore sub-pixel jitter from live price digit changes to avoid scroll resets.
    setRowWidth(prev => (Math.abs(prev - w) > 2 ? w : prev));
  };

  // ── Mode-switch transition ───────────────────────────────────────────────────
  const contentOpacity = useRef(new Animated.Value(1)).current;
  const titleOpacity = useRef(new Animated.Value(0)).current;
  const [titleText, setTitleText] = useState('');
  const [awaitingReveal, setAwaitingReveal] = useState(false);
  const [forceReveal, setForceReveal] = useState(false);
  const transitioningRef = useRef(false);
  const maxWaitRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const cycle = () => {
    if (transitioningRef.current) return;
    transitioningRef.current = true;
    const next = (modeIndex + 1) % MODES.length;
    setTitleText(MODES[next].label);
    setForceReveal(false);
    Animated.parallel([
      Animated.timing(contentOpacity, { toValue: 0, duration: 220, easing: Easing.out(Easing.quad), useNativeDriver: true }),
      Animated.timing(titleOpacity, { toValue: 1, duration: 260, easing: Easing.out(Easing.quad), useNativeDriver: true }),
    ]).start(() => {
      setModeIndex(next);       // swap data while the marquee is hidden
      setAwaitingReveal(true);
      // Safety: reveal even if the data never finishes loading.
      maxWaitRef.current = setTimeout(() => setForceReveal(true), 2500);
    });
  };

  // Reveal the new marquee once its data is ready (or after the safety timeout).
  useEffect(() => {
    if (!awaitingReveal) return;
    if (currentLoading && !forceReveal) return;
    const t = setTimeout(() => {
      Animated.parallel([
        Animated.timing(titleOpacity, { toValue: 0, duration: 240, easing: Easing.in(Easing.quad), useNativeDriver: true }),
        Animated.timing(contentOpacity, { toValue: 1, duration: 320, easing: Easing.out(Easing.quad), useNativeDriver: true }),
      ]).start(() => {
        setAwaitingReveal(false);
        transitioningRef.current = false;
      });
    }, 280); // hold the title briefly so it reads
    return () => clearTimeout(t);
  }, [awaitingReveal, currentLoading, forceReveal, titleOpacity, contentOpacity]);

  useEffect(() => () => { if (maxWaitRef.current) clearTimeout(maxWaitRef.current); }, []);

  // ── Charts-tab ticker info — replaces the market marquee while the
  // Charts tab is mounted (it publishes via ChartTapeContext). Takeovers
  // below still win over this. Crossfades on ticker change; shows a
  // skeleton for the price while the new ticker loads. ──────────────────
  const chartInfoOpacity = useRef(new Animated.Value(1)).current;
  const prevChartTicker = useRef<string | null>(null);
  useEffect(() => {
    if (!chartInfo) { prevChartTicker.current = null; return; }
    if (prevChartTicker.current !== chartInfo.ticker) {
      prevChartTicker.current = chartInfo.ticker;
      chartInfoOpacity.stopAnimation();
      chartInfoOpacity.setValue(0);
      // JS-driven on purpose: this row mounts/unmounts as the Charts tab
      // gains/loses focus and on takeovers, and a native-driven value
      // doesn't reliably reattach to a freshly mounted view (see the
      // 2026-08-10 note below) — it could stay stuck at opacity 0, leaving
      // the tape black after a ticker switch. One 350ms opacity fade on the
      // JS thread is negligible.
      Animated.timing(chartInfoOpacity, {
        toValue: 1, duration: 350, easing: Easing.out(Easing.quad), useNativeDriver: false,
      }).start(({ finished }) => {
        if (!finished) chartInfoOpacity.setValue(1);
      });
    }
  }, [chartInfo?.ticker]); // eslint-disable-line react-hooks/exhaustive-deps
  const chartLens = chartInfo?.lens ?? null;
  const chartSignal = chartInfo
    ? (chartLens
        ? { label: chartLens.text, color: chartLens.side === 'CALL' ? colors.success : chartLens.side === 'PUT' ? colors.error : colors.warning }
        : signalMeta(chartInfo.signal ?? undefined, colors))
    : null;
  //
  // 2026-08-10: this (and the sell-status takeover below it) used to be a
  // full early `return` swapping in a completely different tree — which
  // meant the marquee's Animated.View got unmounted every time a takeover
  // started and freshly remounted when it cleared. A native-driven
  // (useNativeDriver: true) Animated.Value's connection to a specific host
  // view doesn't reliably reattach to a brand-new view just because a later
  // effect calls .start() again on the same JS-side value — the scroll loop
  // came back "started" but never visibly moved. Fixed by never unmounting
  // the marquee at all: both takeovers now render as an opaque overlay
  // ON TOP of it instead of replacing it, so there's nothing to reconnect.
  return (
    <View style={{ backgroundColor: colors.tape, paddingTop: insets.top }}>
      <Pressable
        style={styles.tape}
        onPress={showChartInfo ? undefined : cycle}
        onLongPress={handleTapeLongPress}
        onPressOut={handleTapePressOut}
        delayLongPress={350}
        accessibilityRole="button"
        accessibilityLabel={showChartInfo ? `Ticker tape: ${chartInfo?.ticker}` : `Ticker tape: ${mode.label}. Tap to change, hold for live account summary.`}
      >
        {showChartInfo ? (
          /* Chart mode: the dot doubles as the chart-accuracy indicator
             — it spins while the chart updates/recovers, pulses amber
             while bars are stale, and settles green only when the
             candles are the market. Marquee mode keeps the plain
             health dot. */
          <LiveDotIndicator
            updating={chartInfo?.updating ?? false}
            stale={chartInfo?.stale ?? false}
            dotColor={orbDotColor}
            staleColor={colors.warning}
          />
        ) : (
          <View style={[styles.liveDot, { backgroundColor: orbDotColor }]} />
        )}

        {showChartInfo && chartInfo ? (
          /* Charts-tab headline — ticker left, price/change/signal right */
          <Animated.View style={[styles.chartInfoRow, { opacity: chartInfoOpacity }]}>
            <Pressable
              onPress={chartInfo.onTickerPress}
              disabled={!chartInfo.onTickerPress}
              hitSlop={{ top: 8, bottom: 8, left: 8, right: 12 }}
              accessibilityRole="button"
              accessibilityLabel={`${chartInfo.ticker} — search for another ticker`}
            >
              <Text style={[styles.symbol, { color: colors.tapeText, fontSize: 15, fontWeight: '800' }]}>
                ${chartInfo.ticker}
              </Text>
            </Pressable>
            {chartInfo.brief ? (
              // Morning Brief ticker — amber, the brief trigger color.
              <View
                accessibilityLabel="Morning Brief ticker"
                style={[styles.briefTag, { backgroundColor: colors.warning + '22', borderColor: colors.warning }]}
              >
                <Text style={[styles.briefTagText, { color: colors.warning }]}>MB</Text>
              </View>
            ) : null}
            <View style={{ flex: 1 }} />
            {chartInfo.loading || chartInfo.price == null ? (
              <Skeleton width={64} height={10} borderRadius={4} />
            ) : (
              <Text style={[styles.value, { color: colors.tapeText }]}>
                ${chartInfo.price.toFixed(2)}
              </Text>
            )}
            {chartInfo.change != null && chartInfo.changePct != null && !chartInfo.loading ? (
              <Text style={[
                styles.value,
                { color: chartInfo.change >= 0 ? colors.tapeUp : colors.tapeDown, marginLeft: 8 },
              ]}>
                {chartInfo.change >= 0 ? '+' : ''}{chartInfo.change.toFixed(2)} ({chartInfo.changePct.toFixed(2)}%)
              </Text>
            ) : null}
            {chartSignal && (chartInfo.signal || chartLens) ? (
              // Unstyled tap wrapper — the pill itself renders exactly as before.
              <Pressable
                onPress={chartInfo.onSignalPress}
                disabled={!chartInfo.onSignalPress}
                hitSlop={8}
                accessibilityRole="button"
                accessibilityLabel={`${chartSignal.label} — open ${chartInfo.ticker} contracts`}
              >
                <View style={[styles.signalPill, { backgroundColor: chartSignal.color + '22', borderColor: chartSignal.color }]}>
                  <Text style={[styles.signalText, { color: chartSignal.color }]}>{chartSignal.label}</Text>
                </View>
              </Pressable>
            ) : null}
            {chartLens?.other ? (
              // The other lens, labelled — never silently overwritten (§2.2.4).
              <View
                accessibilityLabel={chartLens.other}
                style={[styles.signalPill, { borderColor: colors.tapeText + '55', borderStyle: 'dashed', maxWidth: 140 }]}
              >
                <Text style={[styles.signalText, { color: colors.tapeText, opacity: 0.75 }]} numberOfLines={1}>
                  {chartLens.other.replace(/^Daily: (\w+) \(verdict ([^)]+)\)/, 'Daily: $1 $2')}
                </Text>
              </View>
            ) : null}
          </Animated.View>
        ) : null}
        {/* Marquee — hidden (opacity 0) under the skeleton until the first
            batch of data ever arrives, then crossfades in. Stays MOUNTED
            while the Charts headline shows (display:none only) — unmounting
            it detached its native-driven scroll/opacity values, the same
            failure the 2026-08-10 note describes. */}
        <View style={[styles.track, showChartInfo && { display: 'none' }]}>
        <Animated.View style={[styles.track, { opacity: Animated.multiply(contentOpacity, marqueeVisibility), transform: [{ translateX }] }]}>
          <TapeRow items={display} onWidth={handleWidth} colors={colors} />
          <TapeRow items={display} colors={colors} />
        </Animated.View>
        </View>

        {/* First-load skeleton — crossfades out once real data lands */}
        {/* Not over the Charts headline — that row has its own price skeleton. */}
        {skeletonVisible && !showChartInfo && (
          <Animated.View style={[styles.skeletonRow, { opacity: skeletonOpacity }]} pointerEvents="none">
            {[42, 34, 46, 38, 50, 36].map((w, i) => (
              <View key={i} style={styles.skeletonItem}>
                <Skeleton width={w} height={10} borderRadius={4} />
              </View>
            ))}
          </Animated.View>
        )}

        {/* Centered mode title (during a transition) */}
        <Animated.View style={[styles.titleOverlay, { opacity: titleOpacity }]} pointerEvents="none">
          <Text style={[styles.titleText, { color: colors.tapeText }]}>{titleText}</Text>
        </Animated.View>

        {/* Tap affordance — hidden in chart-info mode (tap does nothing there) */}
        {!showChartInfo && (
        <View style={[styles.cycleHint, { backgroundColor: colors.tape }]} pointerEvents="none">
          <Ionicons name="swap-horizontal" size={13} color={colors.tapeMuted} />
        </View>
        )}
      </Pressable>

      {/* Opaque overlay, positioned to exactly cover the Pressable above
          (not StyleSheet.absoluteFillObject — that would also cover the
          paddingTop safe-area inset). Fully covers + is rendered after the
          marquee, so it naturally swallows taps meant for the cycle
          Pressable underneath — no pointerEvents juggling needed. */}
      {pendingCount > 0 && (
        <Pressable
          style={[styles.tape, styles.confirmTape, styles.overlay, { top: insets.top, backgroundColor: colors.warningBg }]}
          onPress={() => router.push('/(app)/(tabs)/dashboard')}
          accessibilityRole="button"
          accessibilityLabel={`${pendingCount} trade confirmation(s) awaiting review. Tap to open Dashboard.`}
        >
          <Ionicons name="warning" size={13} color={colors.warning} style={{ marginLeft: 12, marginRight: 6 }} />
          <Text style={[styles.confirmText, { color: colors.warning }]} numberOfLines={1}>
            Awaiting Confirmation
          </Text>
        </Pressable>
      )}

      {pendingCount === 0 && sellOverlayMounted && (
        <Animated.View
          style={[styles.tape, styles.confirmTape, styles.overlay, { top: insets.top, backgroundColor: colors.tape, opacity: sellOverlayOpacity }]}
        >
          <View style={[styles.row, { paddingLeft: 12 }]}>
            {lastSellStatusesRef.current.map(s => <SellStatusLine key={s.id} status={s} colors={colors} />)}
          </View>
        </Animated.View>
      )}

      {/* Option price-stream just reconnected — see
          useOptionStreamReconnectEvent. Auto-hides itself after 15s
          (that hook's own timer), so no dismiss affordance needed here. */}
      {pendingCount === 0 && !sellOverlayMounted && reconnectOverlayMounted && (
        <Animated.View
          style={[styles.tape, styles.confirmTape, styles.overlay, { top: insets.top, backgroundColor: colors.tape, opacity: reconnectOverlayOpacity }]}
        >
          <View style={[styles.row, { paddingLeft: 12 }]}>
            <Ionicons name="sync" size={13} color={colors.tapeUp} style={{ marginRight: 6 }} />
            <Text style={[styles.confirmText, { color: colors.tapeUp }]} numberOfLines={1}>
              Live option price feed reconnected
            </Text>
          </View>
        </Animated.View>
      )}

      {pendingCount === 0 && !sellOverlayMounted && !reconnectOverlayMounted && showAccountOverlay && (
        <View
          style={[styles.tape, styles.confirmTape, styles.overlay, { top: insets.top, backgroundColor: colors.tape }]}
          pointerEvents="none"
        >
          <View style={[styles.row, { paddingLeft: 12 }]}>
            {liveAccount ? (
              <>
                <View style={styles.item}>
                  <Text style={[styles.symbol, { color: colors.tapeText }]}>Equity</Text>
                  <Text style={[styles.value, { color: colors.tapeText }]}>{accountResyncing ? '…' : fmtMoney(liveAccount.equity)}</Text>
                  <Text style={[styles.dot, { color: colors.tapeMuted }]}>•</Text>
                </View>
                <View style={styles.item}>
                  <Text style={[styles.symbol, { color: colors.tapeText }]}>PnL Today</Text>
                  <Text style={[styles.value, { color: liveAccount.pnl_today >= 0 ? colors.tapeUp : colors.tapeDown }]}>
                    {liveAccount.pnl_today >= 0 ? '+' : '-'}{fmtMoney(Math.abs(liveAccount.pnl_today))} ({fmtPct(liveAccount.pnl_today_pct)})
                  </Text>
                  <Text style={[styles.dot, { color: colors.tapeMuted }]}>•</Text>
                </View>
                <View style={styles.item}>
                  <Text style={[styles.symbol, { color: colors.tapeText }]}>Options BP</Text>
                  <Text style={[styles.value, { color: colors.tapeText }]}>{fmtMoney(liveAccount.options_buying_power)}</Text>
                </View>
              </>
            ) : (
              <Text style={[styles.confirmText, { color: colors.tapeMuted }]} numberOfLines={1}>
                Live account unavailable
              </Text>
            )}
          </View>
        </View>
      )}
    </View>
  );
}

const styles = StyleSheet.create({
  tape: {
    height: 30,
    flexDirection: 'row',
    alignItems: 'center',
    overflow: 'hidden',
  },
  confirmTape: {
    justifyContent: 'flex-start',
  },
  // `top` is set inline (to insets.top) rather than baked in here, since it
  // depends on the device's safe-area inset. Deliberately not
  // StyleSheet.absoluteFillObject — that anchors to the OUTER container
  // (which already has paddingTop: insets.top applied), so it would also
  // cover the safe-area padding above the tape row, not just the row itself.
  overlay: {
    position: 'absolute',
    left: 0,
    right: 0,
  },
  confirmText: {
    fontSize: 12,
    fontWeight: '700',
    letterSpacing: 0.3,
  },
  liveDot: {
    width: 6,
    height: 6,
    borderRadius: 3,
    marginLeft: 12,
    marginRight: 4,
    zIndex: 2,
  },
  // LiveDotIndicator layers, centered on the 6px dot box above. The
  // spinner's layout box is 20px (ActivityIndicator "small"); the -7
  // offsets center it on the dot, and its scale animation brings the
  // visual size down to ~14px so it sits in the dot's footprint
  // without moving the symbol. No overflow:hidden on the parent —
  // the spinner must be allowed to paint outside the 6px box.
  liveDotSpinner: {
    position: 'absolute',
    left: -7,
    top: -7,
    width: 20,
    height: 20,
    alignItems: 'center',
    justifyContent: 'center',
  },
  liveDotSolid: {
    position: 'absolute',
    left: 0,
    top: 0,
    width: 6,
    height: 6,
    borderRadius: 3,
  },
  skeletonRow: {
    ...StyleSheet.absoluteFillObject,
    flexDirection: 'row',
    alignItems: 'center',
    paddingLeft: 24,
  },
  skeletonItem: {
    marginRight: 18,
  },
  chartInfoRow: {
    flex: 1,
    flexDirection: 'row',
    alignItems: 'center',
    paddingRight: 12,
  },
  briefTag: {
    marginLeft: 6,
    paddingHorizontal: 4,
    paddingVertical: 1,
    borderRadius: 4,
    borderWidth: 1,
  },
  briefTagText: {
    fontSize: 9,
    fontWeight: '800',
    letterSpacing: 0.5,
  },
  signalPill: {
    marginLeft: 8,
    paddingHorizontal: 8,
    paddingVertical: 2,
    borderRadius: 9,
    borderWidth: 1,
  },
  signalText: {
    fontSize: 10,
    fontWeight: '800',
    letterSpacing: 0.4,
  },
  track: {
    flexDirection: 'row',
  },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingLeft: 8,
  },
  item: {
    flexDirection: 'row',
    alignItems: 'center',
  },
  symbol: {
    fontSize: 11,
    fontWeight: '700',
    letterSpacing: 0.3,
    marginRight: 5,
  },
  value: {
    fontSize: 11,
    fontWeight: '500',
  },
  dot: {
    fontSize: 11,
    marginHorizontal: 10,
  },
  titleOverlay: {
    ...StyleSheet.absoluteFillObject,
    alignItems: 'center',
    justifyContent: 'center',
  },
  titleText: {
    fontSize: 12,
    fontWeight: '700',
    letterSpacing: 1.2,
    textTransform: 'uppercase',
  },
  cycleHint: {
    position: 'absolute',
    right: 0,
    top: 0,
    bottom: 0,
    paddingHorizontal: 10,
    alignItems: 'center',
    justifyContent: 'center',
    zIndex: 2,
  },
});
