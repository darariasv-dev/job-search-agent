-- Confidentiality denylist: the shipped, non-personal half of the redaction scanner
-- (app/tools/redaction.py). Only generic English terms are seeded here. Your own private
-- strings live in private_preferences (added below), never in git-tracked code.
CREATE TABLE IF NOT EXISTS confidentiality_denylist (
    id TEXT PRIMARY KEY,
    term TEXT NOT NULL,           -- literal string OR a regex, per is_regex
    is_regex INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL,       -- 'confidential_name' | 'confidential_project' | 'generic_pattern'
    added_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_confidentiality_denylist_term ON confidentiality_denylist(term);

INSERT OR IGNORE INTO confidentiality_denylist (id, term, is_regex, category, added_at) VALUES
    ('seed-under-nda', 'under nda', 0, 'generic_pattern', '2026-01-01T00:00:00+00:00'),
    ('seed-unannounced', 'unannounced', 0, 'generic_pattern', '2026-01-01T00:00:00+00:00'),
    ('seed-stealth-project', 'stealth project', 0, 'generic_pattern', '2026-01-01T00:00:00+00:00'),
    ('seed-internal-only', 'internal use only', 0, 'generic_pattern', '2026-01-01T00:00:00+00:00'),
    ('seed-project-code', '\bPRJ[- ]?\d{3,4}', 1, 'generic_pattern', '2026-01-01T00:00:00+00:00');

-- The user's own private strings, if they choose to record any. Never seeded, never
-- git-tracked; populated only through the intake flow (app/workers/intake.py).
ALTER TABLE private_preferences ADD COLUMN confidential_name TEXT;
ALTER TABLE private_preferences ADD COLUMN confidential_project TEXT;
