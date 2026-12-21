-- Structured, fact-level experience corpus (2026-09-10 repair). Before this table, fit
-- scoring and resume tailoring worked against exactly one free-text blob
-- (experience_profile.resume_text) via substring matching or a single unconstrained LLM
-- call. Each fact here is one verifiable, user-approved statement with a stable display_id
-- that tailoring must cite per bullet (see app/tools/fabrication_lint.py) -- additive:
-- resume_text is NOT deprecated, it remains the fallback when no facts exist yet.
CREATE TABLE IF NOT EXISTS experience_facts (
    id TEXT PRIMARY KEY,
    display_id TEXT UNIQUE NOT NULL,   -- human-legible, e.g. 'EXP-001', monotonically assigned
    fact_type TEXT NOT NULL,           -- 'responsibility' | 'tool' | 'outcome' | 'credential' | 'education'
    employer TEXT,
    role TEXT,
    start_date TEXT,
    end_date TEXT,
    statement TEXT NOT NULL,           -- one verifiable sentence, user-approved
    evidence TEXT,                     -- corroboration pointer (free text)
    tags_json TEXT NOT NULL DEFAULT '[]',
    approved INTEGER NOT NULL DEFAULT 0,  -- false excludes this fact from generation entirely
    superseded_by TEXT REFERENCES experience_facts(id),  -- supersede-not-mutate, same
                                                          -- convention as approved_answers
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_experience_facts_approved ON experience_facts(approved, fact_type);
