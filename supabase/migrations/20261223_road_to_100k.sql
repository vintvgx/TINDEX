-- Road to $100K (0.8.19) — allocation segment display in Your Book.
-- Kareem's requirement (Dec 17, 2026): never show the blended $100K-goal
-- total without the split — liquid Robinhood visually distinct from
-- locked, heavier-tax retirement money, every slice dated so a stale
-- 401(k) figure can't masquerade as current.
--
-- Robinhood liquid auto-snapshots once per business day after the
-- close (source='robinhood_daily', sum of both brokerage accounts via
-- robin_stocks /accounts/?default_to_all_accounts=true). The Roth IRA
-- is not reachable through robin_stocks (/accounts/ never returns IRA
-- accounts) and there is no Voya / T. Rowe feed, so those three slices
-- are manual: edited in-app, or updated by Bandit via the Muse API
-- when Kareem sends a screenshot (his standing instruction, Dec 23,
-- 2026). `source` records which path wrote a row.
--
-- Apply with: supabase db push (or paste into the Supabase SQL editor).
-- The API read falls back to the seed values below until this is
-- applied; writes fail loudly until the table exists.
--
-- RLS: enabled with owner-only policies from day one (the briefing_*
-- tables shipped without it — issue #140; do not repeat that). The API
-- backend uses the service-role key, which bypasses RLS; the policies
-- govern any direct anon/authenticated access. Seed rows carry
-- user_id NULL (no owner UUID is hardcoded here), so they are visible
-- only through the service-role backend until claimed by an owner row.

BEGIN;

CREATE TABLE IF NOT EXISTS public.goal_balances (
    account_key text PRIMARY KEY
                CHECK (account_key IN ('robinhood_liquid', 'robinhood_roth',
                                       'voya_401k', 'trowe_401k')),
    user_id     uuid REFERENCES auth.users (id) ON DELETE CASCADE,
    label       text NOT NULL,
    liquidity   text NOT NULL CHECK (liquidity IN ('liquid', 'locked')),
    amount      numeric NOT NULL CHECK (amount >= 0),
    as_of_date  date NOT NULL,
    source      text NOT NULL DEFAULT 'manual'
                CHECK (source IN ('screenshot', 'manual', 'seed', 'robinhood_daily')),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.goal_balances ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS goal_balances_owner_select ON public.goal_balances;
CREATE POLICY goal_balances_owner_select ON public.goal_balances
    FOR SELECT USING (auth.uid() = user_id);

DROP POLICY IF EXISTS goal_balances_owner_insert ON public.goal_balances;
CREATE POLICY goal_balances_owner_insert ON public.goal_balances
    FOR INSERT WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS goal_balances_owner_update ON public.goal_balances;
CREATE POLICY goal_balances_owner_update ON public.goal_balances
    FOR UPDATE USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS goal_balances_owner_delete ON public.goal_balances;
CREATE POLICY goal_balances_owner_delete ON public.goal_balances
    FOR DELETE USING (auth.uid() = user_id);

-- Seed: the Dec 23, 2026 approved mock. Robinhood figures are the
-- Dec 17, 2026 Plaid pull (liquid brokerage $16,458 + Roth IRA $545);
-- both 401(k)s are Oct 1, 2026 screenshots and STALE until Kareem
-- sends fresh ones — the as_of_date is what makes that visible.
INSERT INTO public.goal_balances
    (account_key, label, liquidity, amount, as_of_date, source) VALUES
    ('robinhood_liquid', 'Robinhood',        'liquid', 16458, '2026-12-17', 'seed'),
    ('robinhood_roth',   'RH Roth IRA',      'locked',   545, '2026-12-17', 'seed'),
    ('voya_401k',        'COMPASS / Voya',   'locked', 32530, '2026-10-01', 'seed'),
    ('trowe_401k',       'T. Rowe (DEKA)',   'locked', 10181, '2026-10-01', 'seed')
ON CONFLICT (account_key) DO NOTHING;

COMMIT;
