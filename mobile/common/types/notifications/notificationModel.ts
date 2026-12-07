export interface Notification {
  id: string;
  user_id: string;
  title: string;
  body: string;
  type: string;
  data: {
    screen: string;
    watchlistType?: string;
    subscribedWatchlists?: string[];
    sentAt: string;
    ticker?: string;
    // ORB breakout notification data
    type?: "orb_breakout" | "orb_breakout_confirmed" | "orb_breakout_invalidated";
    breakout_type?: "above" | "below";
    price?: number;
    timestamp?: string;
    breakout_analysis?: {
      signal: "BULLISH" | "BEARISH";
      score: number;
      confidence: "HIGH" | "MEDIUM" | "LOW";
      reasons: string[];
      rvol: number;
      vwap_aligned: boolean;
      entry_price: number;
      stop_loss: number;
      risk_per_share: number;
    };
    orb_high?: number;
    orb_low?: number;
    confidence?: "HIGH" | "MEDIUM" | "LOW";
    score?: number;
    reasons?: string[];
    entry_price?: number;
    stop_loss?: number;
    risk_per_share?: number;
    rvol?: number;
    vwap_aligned?: boolean;
    // Gap & prior-day trend context (ORB notification payload)
    gap_percent?: number | null;
    gap_points?: number | null;
    gap_direction?: "up" | "down" | "flat" | null;
    prior_day_trend?: "bullish" | "bearish" | "flat" | null;
    trend_continuation?: boolean | null;
    breakout_aligns_gap?: boolean | null;
  };
  is_read: boolean;
  read_at: string | null;
  created_at: string;
  expires_at: string | null;
}
export type NotificationRecord = Notification;
export interface NotificationPreferences {
  enabled: boolean;
  sound: boolean;
  badge: boolean;
  feed_updates: boolean;
  messages: boolean;
  mentions: boolean;
  orb_alerts: boolean;
  /** Contract call-outs scraped from watched X/Twitter accounts (@OptionsBuffett, @FL0WG0D). */
  flow_signals: boolean;
  /** A push every time Muse (the external AI assistant) creates or removes something in the app. */
  muse_activity: boolean;
  /**
   * Notification tiers (0.8.09). GENERAL covers session/gate/retest/
   * level/capital/stream alerts; INFO covers reviews, digests, theses
   * and other non-trading updates. Either can be turned off in the
   * Notifications tab. CRITICAL (buys, sells, stops, profit,
   * confirmation prompts) has no key — it can never be turned off, and
   * the backend ignores any "critical": false value. Missing keys
   * default to on.
   */
  general: boolean;
  info: boolean;
//   market_news: boolean;
//   price_alerts: boolean;
//   daily_summary: boolean;
//   portfolio_updates: boolean;
}

export interface NotificationData {
  title: string;
  body: string;
  data?: Record<string, any>;
  sound?: boolean;
  badge?: number;
}

export interface ScheduledNotificationOptions extends NotificationData {
  triggerDate?: Date;
  seconds?: number;
  repeats?: boolean;
}


