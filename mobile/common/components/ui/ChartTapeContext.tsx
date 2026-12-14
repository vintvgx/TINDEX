import React, { createContext, useContext, useState, useCallback } from 'react';

/**
 * ChartTapeContext — lets the Charts tab publish its active ticker's
 * headline info (ticker, price, day change, gate signal) up to the global
 * TickerTape, which swaps its market marquee for that info while the Charts
 * tab is mounted. Unmounting the tab clears it and the marquee returns.
 */
export type ChartTapeSignal = 'CALL' | 'PUT' | 'WAIT' | 'NA' | null;

export interface ChartTapeLens {
  side: 'CALL' | 'PUT' | 'WAIT';
  /** e.g. "CALL +5", "IN CALL +5", "WAIT". */
  text: string;
  /** The other lens, labelled — e.g. "Daily: PUT (verdict ENTER)". */
  other: string | null;
}

export interface ChartTapeInfo {
  ticker: string;
  price: number | null;
  change: number | null;
  changePct: number | null;
  signal: ChartTapeSignal;
  /** The derived read (spec 2026-11-10 §2.2) — when present the pill shows
   *  it instead of the raw daily verdict `signal`, with the other lens as a
   *  labelled second pill whenever the two disagree. */
  lens?: ChartTapeLens | null;
  /** Price still loading — the tape shows a skeleton for the price.
   *  Distinct from `updating`: this is about the headline number, not
   *  the candles. */
  loading: boolean;
  /** Chart catch-up in flight (away-gap candles being fetched, the
   *  post-foreground hold until the first fresh tick, or a stale-
   *  recovery reload). The tape's live dot becomes a spinner while
   *  this is true and settles back into the solid dot when it clears —
   *  the chart is live and accurate. */
  updating?: boolean;
  /** Bars no longer match the market (tail poll failing or source
   *  lagging during market hours) and recovery isn't actively healing
   *  them. The tape's live dot goes amber and pulses instead of green:
   *  green must mean the candles on screen are the market (Dec 14,
   *  2026: bars froze ~25 min under a green dot). Spinner (`updating`)
   *  outranks this while a recovery reload is in flight. */
  stale?: boolean;
  /** In the Morning Brief — the tape shows an "MB" tag by the symbol. */
  brief?: boolean;
  /** Tapping the signal pill — the Charts tab opens that ticker's contracts. */
  onSignalPress?: () => void;
  /** Tapping the ticker symbol — the Charts tab opens ticker search. */
  onTickerPress?: () => void;
}

interface Ctx {
  info: ChartTapeInfo | null;
  setInfo: (info: ChartTapeInfo | null) => void;
}

const ChartTapeContext = createContext<Ctx>({ info: null, setInfo: () => {} });

export function ChartTapeProvider({ children }: { children: React.ReactNode }) {
  const [info, setInfoState] = useState<ChartTapeInfo | null>(null);
  const setInfo = useCallback((i: ChartTapeInfo | null) => setInfoState(i), []);
  return (
    <ChartTapeContext.Provider value={{ info, setInfo }}>
      {children}
    </ChartTapeContext.Provider>
  );
}

export function useChartTape() {
  return useContext(ChartTapeContext);
}
