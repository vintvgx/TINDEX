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

-- Seed: holdings Kareem owns/buys.
INSERT INTO public.briefing_tracked_names (ticker, kind) VALUES
    ('IREN', 'holding'), ('NBIS', 'holding'), ('ONDS', 'holding'),
    ('OCGN', 'holding'), ('DRAM', 'holding'), ('NCLD', 'holding'),
    ('JEPQ', 'holding'), ('VOO',  'holding'), ('NVDA', 'holding'),
    ('SPCX', 'holding'), ('JNJ',  'holding')
ON CONFLICT (ticker, kind) DO NOTHING;

-- Seed: Swap Watch — five replacement candidates tracked alongside the
-- holdings they would replace. Evidence accumulation, not sell orders.
INSERT INTO public.briefing_tracked_names (ticker, kind, replaces_ticker, reasoning) VALUES
    ('SLS', 'swap_candidate', 'OCGN',
     'OCGN still sub-$1 fighting the Nasdaq cure clock with a dilutive share-authorization vote Dec 22. SLS already won its binary: Phase 3 REGAL (Nov 17) median OS 24.0 vs 14.7 months, HR 0.59, p=0.035; BLA submission planned H1 2027. Caveat: +770% in 12 months, tripled on the data — quality catalyst, not cheap.'),
    ('AAPL', 'swap_candidate', 'NVDA',
     'His conviction was Jensen, and Jensen became the risk (resignation, material weaknesses, $1 salary, SEC probe). AAPL is the boring house: Services $123B at 76% gross margin, $136B FCF, $86B buybacks. Caveat: ~38x earnings, full price; GOOGL (~16x) is the cheaper house alternative.'),
    ('AVAV', 'swap_candidate', 'ONDS',
     'ONDS grows by acquisition with margins unproven, underwater vs $9.72 basis. AVAV: record $549.5M quarter (Dec 8), $2.0B funded backlog (+80% YoY), raised FY27 guidance, profitable. Caveat: +34% in a week, FCF negative.'),
    ('VST', 'swap_candidate', 'IREN',
     'IREN proof pending, horizons slipping. VST owns operating generation selling into the same AI power demand: Q3 adj. EBITDA $2.38B, 2027 guide $7.7–8.5B, ~15x earnings, buybacks. Own the power, not the promise. Caveat: −20% YTD, power prices cyclical.'),
    ('MU', 'swap_candidate', 'DRAM',
     'DRAM charges 0.65%/yr for a wrapper that is ~74% three stocks (MU/Samsung/SK hynix) with swap structure for the Korean names. MU direct at ~11x earnings, HBM leader, earnings Dec 17. Caveat: +170% YTD, beta 2.4, memory cycle.')
ON CONFLICT (ticker, kind) DO NOTHING;

COMMIT;
