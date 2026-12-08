-- Notification delivery attempts (0.8.09, PR: notification reliability).
-- One row per CRITICAL delivery attempt (trade entry, any trade-exit
-- leg, confirm-entry prompt, trade-closed summary), so a dropped trade
-- push is diagnosable from data instead of inference. Dec 7 SPY 720P:
-- the entry, TP1, CASCADE and first trail pushes were all silently
-- lost (no retry, no record) and only the final leg (+$10) arrived.
--
-- NOTE: this migration must be applied in Supabase for the rows to
-- land. The code is resilient either way — _record_delivery wraps the
-- insert in try/except, so a missing table can never break delivery;
-- the failure is logged as a warning instead. Apply with:
--   supabase db push   (or paste into the Supabase SQL editor)

CREATE TABLE IF NOT EXISTS public.notification_deliveries (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type   text NOT NULL,
    tier         text NOT NULL,
    title        text,
    trade_id     uuid,
    strategy_id  uuid,
    attempted_at timestamptz NOT NULL DEFAULT now(),
    status       text NOT NULL, -- 'sent' | 'failed'
    error        text,
    attempts     int NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS notification_deliveries_trade_id_idx
    ON public.notification_deliveries (trade_id);
CREATE INDEX IF NOT EXISTS notification_deliveries_attempted_at_idx
    ON public.notification_deliveries (attempted_at DESC);
