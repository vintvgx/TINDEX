-- Briefing v2 "Your Book" (0.8.16) — holdings Daily + pertinence-scored
-- news watcher, replacing the retired options-plays morning brief.
-- Score >= threshold (default 7) pushes immediately (9-10 CRITICAL,
-- 7-8 GENERAL); below threshold it becomes a note in the next Daily.
-- Apply with: supabase db push (or paste into the Supabase SQL editor).
-- The API degrades to defaults/empty reads until this is applied.

BEGIN;

CREATE TABLE IF NOT EXISTS public.briefing_settings (
    id                   int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    pertinence_threshold int  NOT NULL DEFAULT 7 CHECK (pertinence_threshold BETWEEN 1 AND 10),
    quiet_hours_start    time NOT NULL DEFAULT '22:00',
    quiet_hours_end      time NOT NULL DEFAULT '07:00',
    daily_time           time NOT NULL DEFAULT '08:00',
    updated_at           timestamptz NOT NULL DEFAULT now()
);

INSERT INTO public.briefing_settings (id) VALUES (1)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.briefing_tracked_names (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticker          text NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('holding', 'swap_candidate')),
    replaces_ticker text,
    reasoning       text,
    -- Swap scoreboard baseline (Dec 14, 2026 for the seeded pairs).
    start_price     numeric CHECK (start_price IS NULL OR start_price > 0),
    start_date      date,
    active          boolean NOT NULL DEFAULT true,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ticker, kind)
);

CREATE TABLE IF NOT EXISTS public.briefing_news_items (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    ticker       text NOT NULL,
    headline     text NOT NULL,
    source       text,
    url          text,
    score        int  NOT NULL CHECK (score BETWEEN 1 AND 10),
    kind         text NOT NULL DEFAULT 'news'
                 CHECK (kind IN ('news', 'price_move')),
    rationale    text,
    notified     boolean NOT NULL DEFAULT false,
    held         boolean NOT NULL DEFAULT false,
    in_daily     boolean NOT NULL DEFAULT false,
    dedupe_key   text NOT NULL UNIQUE,
    published_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS briefing_news_items_created_at_idx
    ON public.briefing_news_items (created_at DESC);
CREATE INDEX IF NOT EXISTS briefing_news_items_ticker_idx
    ON public.briefing_news_items (ticker, created_at DESC);

CREATE TABLE IF NOT EXISTS public.briefing_dailies (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    date         date NOT NULL UNIQUE,
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
    published_at timestamptz NOT NULL DEFAULT now()
);

-- Seed: holdings Kareem owns/buys. The five Swap Watch holdings carry
-- Dec 14, 2026 start prices (ALETHIA ~15:34 ET) for the scoreboard.
INSERT INTO public.briefing_tracked_names
    (ticker, kind, start_price, start_date) VALUES
    ('IREN', 'holding', 11.62,  '2026-12-14'),
    ('NBIS', 'holding', NULL,   NULL),
    ('ONDS', 'holding', 3.7345, '2026-12-14'),
    ('OCGN', 'holding', 0.8088, '2026-12-14'),
    ('DRAM', 'holding', 40.215, '2026-12-14'),
    ('NCLD', 'holding', NULL,   NULL),
    ('JEPQ', 'holding', NULL,   NULL),
    ('VOO',  'holding', NULL,   NULL),
    ('NVDA', 'holding', 125.19, '2026-12-14'),
    ('SPCX', 'holding', NULL,   NULL),
    ('JNJ',  'holding', NULL,   NULL)
ON CONFLICT (ticker, kind) DO NOTHING;

-- Seed: Swap Watch — five replacement candidates tracked alongside the
-- holdings they would replace. Evidence accumulation, not sell orders.
INSERT INTO public.briefing_tracked_names
    (ticker, kind, replaces_ticker, reasoning, start_price, start_date) VALUES
    ('SLS', 'swap_candidate', 'OCGN',
     'OCGN still sub-$1 fighting the Nasdaq cure clock with a dilutive share-authorization vote Dec 22. SLS already won its binary: Phase 3 REGAL (Nov 17) median OS 24.0 vs 14.7 months, HR 0.59, p=0.035; BLA submission planned H1 2027. Caveat: +770% in 12 months, tripled on the data — quality catalyst, not cheap.', 14.105, '2026-12-14'),
    ('AAPL', 'swap_candidate', 'NVDA',
     'His conviction was Jensen, and Jensen became the risk (resignation, material weaknesses, $1 salary, SEC probe). AAPL is the boring house: Services $123B at 76% gross margin, $136B FCF, $86B buybacks. Caveat: ~38x earnings, full price; GOOGL (~16x) is the cheaper house alternative.', 331.47, '2026-12-14'),
    ('AVAV', 'swap_candidate', 'ONDS',
     'ONDS grows by acquisition with margins unproven, underwater vs $9.72 basis. AVAV: record $549.5M quarter (Dec 8), $2.0B funded backlog (+80% YoY), raised FY27 guidance, profitable. Caveat: +34% in a week, FCF negative.', 132.31, '2026-12-14'),
    ('VST', 'swap_candidate', 'IREN',
     'IREN proof pending, horizons slipping. VST owns operating generation selling into the same AI power demand: Q3 adj. EBITDA $2.38B, 2027 guide $7.7–8.5B, ~15x earnings, buybacks. Own the power, not the promise. Caveat: −20% YTD, power prices cyclical.', 129.09, '2026-12-14'),
    ('MU', 'swap_candidate', 'DRAM',
     'DRAM charges 0.65%/yr for a wrapper that is ~74% three stocks (MU/Samsung/SK hynix) with swap structure for the Korean names. MU direct at ~11x earnings, HBM leader, earnings Dec 17. Caveat: +170% YTD, beta 2.4, memory cycle.', 769.00, '2026-12-14')
ON CONFLICT (ticker, kind) DO NOTHING;

COMMIT;
