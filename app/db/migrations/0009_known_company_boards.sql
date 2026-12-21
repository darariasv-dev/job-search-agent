-- Persists company ATS-board slugs discovered once (via search, capped and paced, or added
-- manually) so future sourcing polls each company's OWN public JSON board API directly --
-- reliable, zero bot-detection risk, zero Claude cost -- instead of re-searching for the same
-- companies repeatedly. 2026-09-11: direct replacement for the unreliable/opaque
-- claude-tool-loop web search, after a real batch spent ~10 minutes and 11,316 output tokens
-- and returned nothing, and a live check showed DuckDuckGo bot-detects after a handful of
-- rapid automated queries.
CREATE TABLE IF NOT EXISTS known_company_boards (
    id TEXT PRIMARY KEY,
    ats_platform TEXT NOT NULL,        -- 'greenhouse' | 'lever'
    company_slug TEXT NOT NULL,
    discovered_via TEXT NOT NULL,      -- 'search' | 'manual'
    added_at TEXT NOT NULL,
    last_polled_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_known_company_boards_unique ON known_company_boards(ats_platform, company_slug);
