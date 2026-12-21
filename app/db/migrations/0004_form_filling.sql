-- Structured application-identity data for form-filling. All fields here are entered
-- directly by the user through a form (app/workers/profile_builder.py's identity section),
-- never inferred by an LLM from resume_text. This table deliberately does NOT include any
-- EEO/demographic/disability/veteran-status/legal-declaration field -- per
-- CLAUDE.md section 7 ("never infer... ask when required"), those are asked
-- per-instance by app/workers/form_filler.py, never pre-collected or stored ahead of time.
-- This is a design constraint, not an oversight.
CREATE TABLE IF NOT EXISTS application_identity (
    id TEXT PRIMARY KEY DEFAULT 'default',
    legal_first_name TEXT,
    legal_last_name TEXT,
    preferred_name TEXT,
    email TEXT,
    phone TEXT,
    address_line1 TEXT,
    address_line2 TEXT,
    city TEXT,
    state TEXT,
    postal_code TEXT,
    country TEXT,
    linkedin_url TEXT,
    portfolio_url TEXT,
    github_url TEXT,
    other_url TEXT,
    work_authorized_us INTEGER,       -- 0/1/NULL, user-entered only, never LLM-inferred
    requires_sponsorship INTEGER,     -- 0/1/NULL, user-entered only
    desired_salary_amount INTEGER,    -- distinct from TARGET_SALARY_MIN/MAX_USD (the
                                       -- fit-filter range); this is the exact figure the user
                                       -- has pre-approved to disclose verbatim, if they choose
                                       -- to pre-approve one -- NULL means "always ask me"
    desired_salary_currency TEXT NOT NULL DEFAULT 'USD',
    earliest_start_date TEXT,         -- ISO date, user-entered
    relocation_willing INTEGER,       -- 0/1/NULL
    notice_period_days INTEGER,
    updated_at TEXT NOT NULL
);

-- Structured work history, one row per job -- replaces relying on the single resume_text
-- blob for form-filling. `source`/`confirmed` implement the draft-then-confirm workflow:
-- app/workers/profile_builder.py's LLM extraction inserts confirmed=0 rows; the user edits
-- and confirms them via the UI before app/workers/form_filler.py will ever read them.
CREATE TABLE IF NOT EXISTS work_history_entries (
    id TEXT PRIMARY KEY,
    employer TEXT,
    job_title TEXT,
    location TEXT,
    start_date TEXT,
    end_date TEXT,
    is_current INTEGER NOT NULL DEFAULT 0,
    description TEXT,
    source TEXT NOT NULL DEFAULT 'draft_from_resume',  -- draft_from_resume | user_entered
    confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS education_history_entries (
    id TEXT PRIMARY KEY,
    institution TEXT,
    degree TEXT,
    field_of_study TEXT,
    start_date TEXT,
    end_date TEXT,
    is_current INTEGER NOT NULL DEFAULT 0,
    gpa TEXT,
    description TEXT,
    source TEXT NOT NULL DEFAULT 'draft_from_resume',
    confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Credential REFERENCES only -- no secret material. The actual password lives in the OS
-- keychain via the `keyring` package (app/tools/credentials.py); this row only stores enough
-- to look it up at fill time. platform_domain is the exact host Playwright saw a login wall
-- on, matched via the same suffix logic as app/workers/source_trust.py's classify_source.
CREATE TABLE IF NOT EXISTS site_credentials (
    id TEXT PRIMARY KEY,
    platform_domain TEXT NOT NULL UNIQUE,
    identifier_hint TEXT,             -- e.g. masked/display form of the login email, for the UI
    keyring_service_name TEXT NOT NULL,
    keyring_username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per fill attempt. listing_source_confidence is a snapshot copied from
-- listings.source_confidence at creation time (same denormalize-for-a-stable-cache-key
-- pattern as fit_assessments.listing_content_hash) so should_run_unattended's graduation
-- count never has to join listings and never drifts if source_confidence is reclassified
-- later.
CREATE TABLE IF NOT EXISTS form_fill_records (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL REFERENCES application_records(id),
    listing_id TEXT NOT NULL REFERENCES listings(id),
    platform_domain TEXT NOT NULL,
    listing_source_confidence TEXT NOT NULL,   -- snapshot of listings.source_confidence
    mode TEXT NOT NULL,                        -- supervised | unattended
    status TEXT NOT NULL DEFAULT 'pending_review',
        -- pending_review | approved | rejected | blocked_login_required | blocked_captcha | failed
    filled_fields TEXT NOT NULL DEFAULT '{}',      -- JSON: {field_label: value}
    unresolved_fields TEXT NOT NULL DEFAULT '[]',  -- JSON: [{field_name, field_label,
                                                    --        reason_category, question}]
    screenshot_path TEXT,               -- path under data/screenshots/ (gitignored; NOT a
                                         -- DB blob)
    error TEXT,                         -- set when status is blocked_*/failed
    created_at TEXT NOT NULL,
    approved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_form_fill_application ON form_fill_records(application_id);
CREATE INDEX IF NOT EXISTS idx_form_fill_graduation
    ON form_fill_records(mode, status, listing_source_confidence);
