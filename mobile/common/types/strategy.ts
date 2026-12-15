import type { TradeLogV2 } from './tradeLogV2';
export type ProfileKey =
  | 'BULL_DOG' | 'THUNDER_CAT' | 'WOLF' | 'TREND_RIDER' | 'RETESTER' | 'REVERSAL' | 'CUSTOM'
  // Immediate trade profiles (conviction / manual entries)
  | 'SCALPER' | 'SCALPER_SMALL' | 'SCALPER_LARGE' | 'SCALPER_XL'
  | 'PRECISION' | 'MOMENTUM' | 'CONVICTION' | 'ALL_IN'
  // OTM-specific profiles (auto-selected for cheap out-of-money contracts)
  | 'OTM_RUNNER' | 'OTM_CONVICTION'
  // Sub-$0.50 stop-loss grace-timer profiles — auto-selected server-side at
  // entry for any fill under $0.50 (see orb_engine.py's _execute_entry),
  // also directly selectable. SL_5 = $0.25-$0.50 band (5-min grace), SL_10 =
  // sub-$0.25 band (10-min grace). See exit_manager.py's sl_grace_* fields.
  | 'SL_5' | 'SL_10'
  | 'MANUAL' | 'NO_STOP_LOSS';

export type TradeType = 'STRATEGY' | 'IMMEDIATE';

export interface CustomThresholds {
  qty_contracts:           number;
  max_loss_pct:            number;
  tp1_mult:                number;
  tp2_mult:                number;
  tp1_close_pct:           number;
  tp2_close_pct:           number;
  runner_trail_pct:        number;
  /** "trail" (high-water-mark trailing stop), "be_hold" (breakeven floor,
   *  rides to TP2/EOD, no trail), or "none" (original pre-TP1 hard stop —
   *  no BE floor, no trail; exits only via TP2/cascade/EOD/manual). See
   *  exit_manager.py's runner_mode handling. */
  runner_mode:              'trail' | 'be_hold' | 'none';
  /** Consecutive against-the-trade underlying ticks that trigger a cascade
   *  partial-sell (of non-runner contracts only — see exit_manager.py's
   *  qty_remaining > 1 gate, which makes a 1-contract entry cascade-exempt). */
  cascade_ticks:           number;
  /** Fraction of sellable (non-runner) contracts a cascade event closes. */
  cascade_close_pct:       number;
  volume_exit:             boolean;
  volume_exit_threshold:   number;
  strike_offset_min:       number;
  strike_offset_max:       number;
  target_delta_min:        number;
  target_delta_max:        number;
  eod_buffer_minutes:      number;
  breakout_time_limit_min: number;
  vix_max_override:        number;
  /** Time stop: close a pre-TP1 trade whose best premium never came
   *  time_stop_progress of the way to TP1 within this many minutes.
   *  0/undefined = off (backend exit_manager.py, TODO bfdeabc2). */
  time_stop_minutes?:      number;
  time_stop_progress?:     number;
  /** Runner Strategy (2026-10-27): post-TP1 technical invalidation exit —
   *  sells every remaining contract on a structure break + second signal,
   *  or a close back inside the opening range. Off unless set. */
  runner_exit_enabled?:    boolean;
  /** Buffer beyond each level, in percent of the underlying (0.05 = 0.05%). */
  runner_exit_buffer_pct?: number;
  /** Bar size the exit judges closes on. */
  runner_exit_bar?:        '1m' | '5m';
  /** Post-TP1 stop at entry × (1 + pct) instead of entry. null/undefined = breakeven. */
  runner_floor_pct?:       number | null;
}

export interface ProfileThresholds {
  qty_contracts: number;
  max_loss_pct: number;
  tp1_mult: number;
  tp2_mult: number;
  tp1_close_pct: number;
  tp2_close_pct: number;
  runner_trail_pct: number;
  runner_mode?: 'trail' | 'be_hold' | 'none';
  cascade_ticks?: number;
  cascade_close_pct?: number;
  volume_exit: boolean;
  volume_exit_threshold: number;
  strike_offset_min: number;
  strike_offset_max: number;
  target_delta_min: number;
  target_delta_max: number;
  eod_buffer_minutes: number;
  breakout_time_limit_min: number;
  vix_max_override: number;
  /** Stop-timer default for the profile (api/services/strategy/profiles.py):
   * sl_grace_enabled + sl_grace_seconds — the Edit Strategy modal reads
   * these to seed the per-strategy timer. Absent = Hard Stop. */
  sl_grace_enabled?: boolean;
  sl_grace_seconds?: number;
}

export interface StrategyProfile {
  key: ProfileKey;
  display_name: string;
  emoji: string;
  contracts: number;
  max_loss_pct: number;   // integer percent, e.g. 35
  tp1_pct: number;        // integer percent, e.g. 50
  tp2_pct: number;        // integer percent, e.g. 100
  runner: boolean;
  use_tp2: boolean;
  /** "trail" (high-water-mark trailing stop), "be_hold" (rides to TP2/
   *  breakeven-stop/EOD, no trail), or "none" (original pre-TP1 hard stop,
   *  no BE floor) — see profiles.py's describe_profile(). */
  runner_mode?: 'trail' | 'be_hold' | 'none';
  risk_level: 'Low' | 'Medium' | 'High' | 'Medium-High' | 'Custom';
  vix_max: number;
  breakout_limit_min: number;
  thresholds: ProfileThresholds;
  entry_mode?: 'BREAK' | 'RETEST';
}

export type OtmFibLevel = '1.0' | '1.618' | '2.618';

export interface ExitOverrides {
  volume_exit: boolean;
  /** Stop timer for this strategy, in minutes (null = Hard Stop: sell the
   * moment the stop is hit). 5/10/15 arms the matching grace window —
   * the backend translates it via profiles.grace_fields_for_minutes
   * (see orb_engine.reload_config). Absent = the profile's default
   * (5 min everywhere since 2026-11-10, 10 for SL_10). */
  sl_grace_minutes?: number | null;
}

/** Pre-entry technicals an automated strategy requires — see
 *  api/services/entry_check_service.py evaluate_gate. */
export type TechnicalsFactor = 'trend' | 'trend_intraday' | 'rsi' | 'vwap' | 'orb' | 'sector';

/** How trend + RSI are judged — entry_check_service.GATE_MODES. Missing =
 *  'daily' (the original gate; existing strategies are never switched). */
export type TechnicalsGateMode = 'daily' | 'intraday' | 'and' | 'composite';

export interface TechnicalsGate {
  enabled: boolean;
  /** Every factor listed must match or the entry signal is blocked
   *  (ignored in 'composite' mode — the score decides). */
  required: TechnicalsFactor[];
  mode?: TechnicalsGateMode;
  /** Blocked breakout → watch: re-check the gate each 1-min close and enter
   *  the first time it passes (backend gate_watch.py). Missing = off. */
  watch?: boolean;
}

/** A live blocked-breakout watch — GET /strategy/gate-watches. */
export interface GateWatch {
  id: string;
  strategy_id: string;
  ticker: string;
  /** 'reversal' = a blocked REVERSAL signal (30-min watch, enters only
   *  while the reversal scorer's trigger still holds). Older API: absent. */
  kind?: 'breakout' | 'reversal';
  /** Reversal watches: is the scorer's reversal trigger present right now? */
  reversal_trigger?: boolean | null;
  /** Reversal watches: did the last re-check pass the gate (VWAP aligned)? */
  gate_ok?: boolean;
  direction: 'CALL' | 'PUT';
  trigger_price: number;
  level: number | null;
  mode: TechnicalsGateMode;
  /** '2/4' (factor gate) or '+3/14' (composite); '?' until the first re-check after a restart. */
  score: string;
  failed: string[];
  summary: string;
  created_at: string;
  expires_at: string;
  expiry_reason: string;
  checks: number;
}

export interface StrategyConfig {
  id: string;
  strategy_name: string;
  ticker: string;
  paper_mode: boolean;
  active: boolean;
  profile: ProfileKey;
  trade_days: number[];
  capital_limit: number | null;
  bypass_breakout_window: boolean;
  custom_thresholds: CustomThresholds | null;
  exit_overrides: ExitOverrides | null;
  budget_otm_mode: boolean;
  otm_fib_level: OtmFibLevel;
  smart_contracts: boolean;
  debug_mode: boolean;
  confirm_entry: boolean;
  // Explicit link to this strategy's paper/live counterpart (symmetric —
  // kept in sync both ways by the backend). When set, a signal for this
  // ticker/direction won't pause-for-confirmation against the paired
  // sibling; see ORBEngine._find_ticker_conflict.
  paired_strategy_id?: string | null;
  has_position?: boolean;
  qty_remaining?: number | null;
  // True when the bulk pause-all kill switch (not a manual per-strategy
  // toggle) is the reason this config is inactive — lets "resume" bring
  // back only what the switch itself paused. See POST /strategy/configs/pause-all.
  paused_by_kill_switch?: boolean;
  technicals_gate?: TechnicalsGate | null;
}

export type PendingConfirmationStatus = 'PENDING' | 'APPROVED' | 'SKIPPED' | 'EXPIRED';

export interface PendingConfirmation {
  id: string;
  strategy_id: string;
  ticker: string;
  profile: ProfileKey;
  direction: 'CALL' | 'PUT';
  contract_symbol: string;
  strike: number;
  qty: number;
  /** This strategy's OWN account mode — distinct from
   *  conflict_context.paper_mode below, which describes a DIFFERENT
   *  (conflicting) position's mode. */
  paper_mode: boolean;
  trigger_price: number;
  entry_estimate: number;
  confidence: number;   // 0-100
  confidence_breakdown: {
    breakout_strength: number;
    vwap_alignment: number;
    volume_surge: number;
    weights: { breakout_strength: number; vwap_alignment: number; volume_surge: number };
  } | null;
  hard_stop: number;
  tp1: number;
  tp2: number | null;
  status: PendingConfirmationStatus;
  expires_at: string;
  created_at: string;
  resolved_at: string | null;
  /** Set only when this pause was triggered by another engine already
   *  holding the same ticker+direction open (not the opt-in confirm_entry
   *  toggle) — describes that other position so the modal can explain why. */
  conflict_context: {
    ticker: string;
    direction: 'CALL' | 'PUT';
    profile: ProfileKey;
    strategy_id: string | null;
    strategy_name: string | null;
    paper_mode: boolean;
    entry_premium: number | null;
    entry_time: string | null;
  } | null;
  /** Resolved profile snapshot captured when the confirmation was created —
   *  carries the strategy's own floor/grace defaults so the exit-plan
   *  preview can show the effective floor when the user leaves the floor
   *  choice on Default (matching what the backend arms on approval). */
  effective_profile: {
    sl_outer_floor_pct?: number | null;
    sl_floor_enabled?: boolean;
    be_grace_seconds?: number;
  } | null;
}

/** Live price message shape pushed over /ws/strategy/<id>/live while a
 *  confirmation is pending (distinct from the post-entry "price_update" type). */
export interface PendingPriceUpdate {
  type: 'pending_price_update';
  pending_id: string;
  contract: string;
  mid_price: number;
  hard_stop_preview: number;
  tp1_preview: number;
  tp2_preview: number | null;
}

export type DebugLevel = 'DEBUG' | 'INFO' | 'WARN' | 'ERROR' | 'SUCCESS';

export interface DebugLogEntry {
  id: string;   // UUID from Supabase
  ts: string;
  level: DebugLevel;
  message: string;
  data: Record<string, unknown> | null;
  strategy_id: string | null;
  ticker: string | null;
  strategy_name: string | null;
}

export interface DebugLogsResponse {
  debug_enabled: boolean;
  logs: DebugLogEntry[];
}

/** Ticker-based immediate trade (not tied to a saved strategy). */
export interface ImmediateTradeByTickerRequest {
  ticker: string;
  direction: 'CALL' | 'PUT';
  contract_symbol: string;
  qty?: number;
  profile?: ProfileKey;
  paper_mode: boolean;
  volume_exit?: boolean;
  max_loss_pct?: number; // MANUAL profile: decimal (e.g. 0.30 = 30% SL)
  /** Stop type — null/omitted means Hard Stop, 5|10 arms the matching
   *  grace-timer window (see exit_manager.py's sl_grace_* fields). */
  sl_grace_minutes?: 5 | 10 | null;
  /** Blind Entry confirmation — set true on retry after a "stream_unavailable"
   *  response to skip the backend's 8s websocket-tick wait and enter off the
   *  last REST-polled quote the user already confirmed. */
  bypass_stream_check?: boolean;
  /** Enable/disable the hard stop-loss and TP1/TP2 exits for this trade.
   *  Both default to enabled server-side when omitted. */
  sl_enabled?: boolean;
  tp_enabled?: boolean;
  /** Worst-case floor chosen at entry, as a loss fraction of the fill
   *  (0.5 = sell no matter what at −50%). Omitted = the stop type's default
   *  (SL timers carry one, Hard Stop doesn't). */
  sl_outer_floor_pct?: number;
  /** Post-TP1 breakeven grace in seconds (0 = off, max 120). */
  be_grace_seconds?: number;
  /** Trade sheet v2 exit ladder, layered onto the SCALPER profile — see
   *  ExitLadder.tsx and the route's _ladder_fields. */
  ladder?: { tp2_mult?: number; tp1_close_pct?: number; tp2_close_pct?: number };
}

/** An open position from a ticker-based immediate trade engine. */
export interface ImmediatePosition {
  strategy_id: string;
  ticker: string;
  paper_mode: boolean;
  direction: 'CALL' | 'PUT';
  contract: string;
  profile: ProfileKey;
  qty_remaining: number;
  entry_premium: number | null;
  mid_price: number | null;
  pnl: number | null;
  pnl_pct: number | null;
  tp1_hit: boolean;
  tp2_hit: boolean;
}

export interface FibLevels {
  'up_1.0': number;
  'up_1.618': number;
  'up_2.618': number;
  'dn_1.0': number;
  'dn_1.618': number;
  'dn_2.618': number;
  mid: number;
  orh: number;
  orl: number;
}

export interface StrategyPosition {
  active: boolean;
  paper_mode: boolean;
  ticker: string;
  profile: ProfileKey;
  direction?: 'CALL' | 'PUT';
  contract?: string;
  qty_remaining?: number;
  qty_total?: number;
  entry_premium?: number;
  current_price?: number;
  unrealized_pnl?: number;
  unrealized_pnl_pct?: number;
  hard_stop?: number;
  tp1?: number;
  tp2?: number;
  tp1_hit?: boolean;
  tp2_hit?: boolean;
  be_stop_active?: boolean;
  runner_trail?: number;
  runner_mode?: 'trail' | 'be_hold' | 'none';
  fib_levels?: FibLevels;
  /** False for a 1-contract entry regardless of profile — TP2 is never
   *  reachable (TP1 always closes the sole contract in full). See
   *  ExitManager.__init__ / _engine_position_response. */
  use_tp2?: boolean;
  /** Current stop-type configuration — see ExitManager.to_dict(). */
  sl_grace_enabled?: boolean;
  sl_grace_minutes?: number | null;
  /** Whether the hard stop-loss / TP1+TP2 exits are active for this
   *  position — see ExitManager.to_dict(). Defaults true when absent. */
  sl_enabled?: boolean;
  tp_enabled?: boolean;
  /** Worst-case floor price + on/off, breakeven grace config/countdown,
   *  cascade — all returned by /strategy/positions (see
   *  _engine_position_response). Without these the card had no floor to
   *  show until the live WS pushed, and an edit looked unsaved. */
  sl_outer_floor?: number | null;
  sl_floor_enabled?: boolean;
  be_grace_seconds?: number | null;
  be_grace_active?: boolean;
  be_grace_deadline?: string | null;
  cascade_enabled?: boolean;
  runner_hold_eod?: boolean;
  /** Limit sell ladder: contracts resting in working limit sells / still free. */
  qty_working?: number;
  qty_available?: number;
}

export interface ExitStage {
  reason: string;   // "TP1" | "TP2" | "HARD_STOP" | "RUNNER_TRAIL_STOP" | "EOD_CLOSE" | etc.
  qty: number;
  premium: number;
  pnl: number;      // dollar P&L for this partial close
  time: string;     // ISO timestamp
}

export interface ORBTrade {
  id: string;
  strategy_id: string | null;
  trade_date: string;
  ticker: string;
  profile: ProfileKey;
  direction: 'CALL' | 'PUT';
  contract_symbol: string;
  strike: number;
  expiry: string;
  entry_premium: number;
  exit_premium: number | null;
  qty_entered: number;
  qty_exited: number;
  pnl: number | null;
  pnl_pct: number | null;
  entry_time: string;
  exit_time: string | null;
  exit_reason: string | null;
  orh: number;
  orl: number;
  vix_at_entry: number | null;
  underlying_price_entry: number | null;
  underlying_price_exit: number | null;
  flow_confirmed: boolean;
  fib_targets?: Record<string, number> | null;
  paper_mode?: boolean;
  trade_type?: TradeType;
  // ── Per-stage exit detail (populated as each partial close fires) ──────────
  tp1_premium?: number | null;
  tp1_qty?: number | null;
  tp1_pnl?: number | null;
  tp2_premium?: number | null;
  tp2_qty?: number | null;
  tp2_pnl?: number | null;
  exit_stages?: ExitStage[] | null;
  // ── Account-level snapshot (only populated for trades logged going forward) ─
  account_balance_before?: number | null;
  account_balance_after?: number | null;
  account_balance_change?: number | null;
  // ── Live unrealized P&L — only present while the row is still open
  //    (exit_time is null). Computed at response time from a live quote,
  //    never written to the DB, and distinct from pnl/pnl_pct above (which
  //    stay null until a real exit/partial-close event). See
  //    api/routes/strategy_routes.py's _enrich_open_trades_with_live_pnl.
  live_price?: number;
  live_pnl?: number;
  live_pnl_pct?: number;
  // ── Levels as armed at entry (orb_trades columns; null on older rows) ──────
  hard_stop_price?: number | null;
  tp1_price?: number | null;
  tp2_price?: number | null;
  // ── Trade Logging v2 record — absent on every row logged before v2. See
  //    common/types/tradeLogV2.ts; lib/tradeLogV2.ts renders absent → MISSING.
  log_v2?: TradeLogV2 | null;
}

export interface StrategyStats {
  total_trades: number;
  wins: number;
  losses: number;
  win_rate_pct: number;
  total_pnl: number;
  avg_winner: number;
  avg_loser: number;
  profile?: ProfileKey;
}

/** One entry-hour bucket (ET) from GET /strategy/stats/by-hour — a manual
 *  analytics breakdown, not read by any live entry decision. */
export interface StrategyStatsByHour extends StrategyStats {
  hour: number;
  hour_label: string;
}

export interface RatingBreakdownItem {
  score: number;
  max: number;
  value: number;
  label: string;
}

export interface RatingResult {
  score: number;
  grade: string;
  label: string;
  profit_factor: number;
  breakdown: Record<string, RatingBreakdownItem>;
}

export interface StrategyRating extends StrategyStats, RatingResult {}

export interface StrategyPerformance {
  overall: StrategyRating;
  by_strategy: Array<StrategyRating & {
    strategy_id: string;
    strategy_name: string;
    ticker: string;
    profile: ProfileKey;
  }>;
  by_profile: Array<StrategyRating & { profile: ProfileKey }>;
}

export interface LiveOptionPrice {
  contract:      string;
  mid_price:     number;
  entry_premium: number;
  pnl:           number;
  pnl_pct:       number;
  qty_remaining: number;
  market_value:  number;
  tp1_hit:       boolean;
  tp2_hit:       boolean;
  hard_stop:     number;
  tp1:           number;
  tp2:           number;
}

export interface AlpacaAccount {
  equity: number;
  /** Start-of-day equity baseline — lets the client recompute today's P&L
   *  against a live-derived equity instead of only this endpoint's own. */
  last_equity?: number;
  cash: number;
  buying_power: number;
  day_trade_count: number;
  pnl_today: number;
  pnl_today_pct: number;
  paper_mode: boolean;
  /** Non-marginable buying power — the account's actual unlevered spending
   *  power, distinct from buying_power (which reflects margin). */
  available_balance?: number;
  options_buying_power?: number;
  long_market_value?: number;
  short_market_value?: number;
}

export interface ORBSession {
  date: string;
  ticker: string;
  profile: ProfileKey;
  trade_days: number[];
  paper_mode: boolean;
  orh: number | null;
  orl: number | null;
  orb_range: number | null;
  fib_levels: FibLevels | null;
  trade_taken: boolean;
  skip_reason: string | null;
  position: 'CALL' | 'PUT' | null;
  contract: string | null;
  exit_state: {
    entry_premium: number;
    hard_stop: number;
    tp1: number;
    tp2: number;
    runner_trail: number;
    tp1_hit: boolean;
    tp2_hit: boolean;
    be_stop_active: boolean;
    qty: number;
    qty_remaining: number;
  } | null;
}

/** One resting DAY limit SELL in a position's ladder (limit-sell-ladder spec).
 *  Mirrors api/services/strategy/limit_order_tracker.py's record. */
export interface WorkingLimitOrder {
  order_id: string;
  qty: number;
  limit_price: number;
  filled_qty: number;
  filled_avg_price: number | null;
  status: 'working' | 'partially_filled' | 'filled' | 'canceled' | 'expired' | 'rejected';
  placed_at: string;
  contract_symbol?: string;
}

/** GET /strategy/positions/<id>/limit-orders */
export interface LimitOrdersResponse {
  orders: WorkingLimitOrder[];
  qty_held: number;
  qty_working: number;
  qty_available: number;
  contract: string | null;
}
