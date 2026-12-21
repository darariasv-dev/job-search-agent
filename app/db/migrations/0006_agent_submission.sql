-- Agent-performed submission, gated on a fresh, package-specific, hash-verified approval
-- every time -- never blanket/autonomous. See docs/architecture.md's "Application submission"
-- section and CLAUDE.md's non-negotiable-boundaries entry for the policy this implements.

-- Migrate existing status values to the new vocabulary (app/workers/applications.py).
-- 'draft' was dead code in practice (nothing ever transitioned into it); mapped for safety.
UPDATE application_records SET status = 'prepared'            WHERE status = 'draft';
UPDATE application_records SET status = 'awaiting_approval'   WHERE status = 'review';
UPDATE application_records SET status = 'submitted_confirmed' WHERE status = 'submitted';

ALTER TABLE application_records ADD COLUMN approved_package_id TEXT;
ALTER TABLE application_records ADD COLUMN approved_package_hash TEXT;
ALTER TABLE application_records ADD COLUMN submitted_evidence TEXT;  -- JSON

-- Early application-requirements inspection, keyed by listing so a stable listing is never
-- redundantly re-inspected (cache key mirrors fit_assessments.listing_content_hash).
CREATE TABLE IF NOT EXISTS requirement_discovery (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    application_link TEXT NOT NULL,
    listing_content_hash TEXT NOT NULL,
    submission_method_supported INTEGER NOT NULL,
    required_documents_json TEXT NOT NULL DEFAULT '[]',
    required_fields_json TEXT NOT NULL DEFAULT '[]',
    requires_account INTEGER,
    requires_captcha INTEGER,
    has_assessment_or_declaration INTEGER,
    referral_instructions_text TEXT,
    application_deadline_observed TEXT,
    blocked_reason TEXT,
    screenshot_path TEXT,
    discovered_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_requirement_discovery_listing
    ON requirement_discovery(listing_id, discovered_at DESC);

-- Provenance-tracked, meaning-keyed reusable answer library (app/workers/answer_library.py's
-- fixed QUESTION_MEANING_* enum -- deliberately excludes anything EEO/demographic/consent/
-- signature-shaped, since those can never be pre-answered). Never overwritten -- a new row
-- supersedes the old one via superseded_by, same "new row per version" convention as
-- fit_assessments/form_fill_records/resume_versions.
CREATE TABLE IF NOT EXISTS approved_answers (
    id TEXT PRIMARY KEY,
    question_meaning TEXT NOT NULL,
    answer_value TEXT NOT NULL,
    source TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    effective_date TEXT,
    expires_at TEXT,
    notes TEXT,
    superseded_by TEXT REFERENCES approved_answers(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approved_answers_meaning ON approved_answers(question_meaning, approved_at DESC);

-- Fields the user named explicitly as needing to stay distinct from current residence
-- (city/state, already existing) and from earliest_start_date (already existing, reused for
-- availability) -- never conflate planned-residence/move-date with current-residence just
-- because the words are similar.
ALTER TABLE application_identity ADD COLUMN planned_residence_city TEXT;
ALTER TABLE application_identity ADD COLUMN planned_residence_state TEXT;
ALTER TABLE application_identity ADD COLUMN planned_move_date TEXT;

-- Versioned, hash-bound review package -- what approval is actually bound to. A new row per
-- build (audit trail), never mutated. package_hash is computed over a canonical dict that
-- deliberately excludes raw page HTML/screenshots/timestamps, so an irrelevant page-layout
-- change never invalidates approval but a different answer/destination/consent always does
-- (app/workers/submission.py's compute_package_hash).
CREATE TABLE IF NOT EXISTS application_packages (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application_records(id),
    listing_id TEXT NOT NULL REFERENCES listings(id),
    package_hash TEXT NOT NULL,
    destination_url TEXT NOT NULL,
    resume_version_id TEXT,
    cover_letter_version TEXT,
    answers_json TEXT NOT NULL DEFAULT '[]',
    disclosures_json TEXT NOT NULL DEFAULT '[]',
    consents_json TEXT NOT NULL DEFAULT '[]',
    fit_summary_json TEXT NOT NULL DEFAULT '{}',
    unresolved_items_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'built',  -- built | approved | superseded
    built_at TEXT NOT NULL,
    approved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_application_packages_app ON application_packages(application_id, built_at DESC);
CREATE INDEX IF NOT EXISTS idx_application_packages_hash ON application_packages(package_hash);

-- Duplicate-submission prevention and restart reconciliation. The partial unique index is the
-- actual concurrency guard: a second concurrent submit attempt for the same requisition raises
-- sqlite3.IntegrityError, caught explicitly by app/workers/submission.py and turned into
-- {"status": "already_in_progress"} rather than a crash.
CREATE TABLE IF NOT EXISTS submission_attempts (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application_records(id),
    package_id TEXT NOT NULL REFERENCES application_packages(id),
    requisition_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'in_progress',  -- in_progress | confirmed | failed | outcome_unknown
    started_at TEXT NOT NULL,
    finished_at TEXT,
    pid INTEGER,
    evidence_json TEXT,
    screenshot_path TEXT,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_submission_attempts_one_in_progress
    ON submission_attempts(requisition_key) WHERE status = 'in_progress';
CREATE INDEX IF NOT EXISTS idx_submission_attempts_application
    ON submission_attempts(application_id, started_at DESC);
