-- Confirmed gaps (2026-09-12 evidence-state correction): the ONLY source of a
-- "confirmed_absent" requirement status. A requirement absent from the resume/facts is
-- "undocumented" by default -- never automatically "confirmed_absent" -- because a model or
-- substring-match inference is not the user's confirmation. This table exists specifically
-- so a real, explicit "no, I don't have that" (or an objective disqualifying fact) can be
-- recorded once and reused, the same supersede-not-mutate convention as experience_facts.
CREATE TABLE IF NOT EXISTS confirmed_gaps (
    id TEXT PRIMARY KEY,
    requirement_text TEXT NOT NULL,    -- free text, matched case-insensitively/substring
    reason TEXT,                       -- why confirmed absent -- user's own words, or an
                                        -- objective fact (e.g. "requires a clearance I don't hold")
    superseded_by TEXT REFERENCES confirmed_gaps(id),
    confirmed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confirmed_gaps_requirement_text ON confirmed_gaps(requirement_text);
