-- Initial schema. Plain versioned SQL, applied in order by app/db/connection.py.
-- Single-writer SQLite: one worker process + one web process, WAL mode enabled
-- by the connection helper to let reads and the writer coexist safely.

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    goal TEXT NOT NULL,
    expected_deliverable TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,       -- JSON array of strings
    priority INTEGER NOT NULL DEFAULT 0,
    deadline TEXT,                            -- ISO 8601, nullable
    dependencies TEXT NOT NULL DEFAULT '[]',  -- JSON array of task ids
    estimated_calls INTEGER NOT NULL DEFAULT 0,
    max_approved_calls INTEGER,
    permitted_actions TEXT NOT NULL DEFAULT '[]', -- JSON array
    sources TEXT NOT NULL DEFAULT '[]',       -- JSON array of source refs
    state TEXT NOT NULL DEFAULT 'queued',
    repair_cycles INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    message_type TEXT NOT NULL,               -- request/finding/proposed_action/review_feedback/question/completion
    content TEXT NOT NULL,
    artifact_refs TEXT NOT NULL DEFAULT '[]', -- JSON array
    correlation_key TEXT,
    idempotency_key TEXT UNIQUE,
    delivered INTEGER NOT NULL DEFAULT 0,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS headless_calls (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    purpose TEXT NOT NULL,
    success INTEGER,                          -- NULL until known
    error TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,
    employer TEXT NOT NULL,
    title TEXT NOT NULL,
    requisition_id TEXT,
    application_link TEXT NOT NULL,
    location TEXT,
    remote_eligible_locations TEXT NOT NULL DEFAULT '[]', -- JSON array
    arrangement TEXT,                         -- remote/hybrid/on-site
    core_hours TEXT,
    time_zone TEXT,
    travel_required TEXT,
    overtime_expected TEXT,
    on_call_required TEXT,
    salary_min INTEGER,
    salary_max INTEGER,
    compensation_status TEXT NOT NULL DEFAULT 'unverified', -- unverified/confirmed
    posted_at TEXT,
    last_verified_at TEXT,
    application_deadline TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fit_assessments (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    listing_content_hash TEXT NOT NULL,       -- cache key; re-assess only if this changes
    mandatory_requirements TEXT NOT NULL,     -- JSON: [{requirement, evidence, status}]
    preferred_requirements TEXT NOT NULL,     -- JSON, same shape
    experience_fit TEXT NOT NULL,             -- JSON: {status, notes}
    work_arrangement_fit TEXT NOT NULL,       -- JSON
    schedule_fit TEXT NOT NULL,               -- JSON
    compensation_fit TEXT NOT NULL,           -- JSON
    bucket TEXT NOT NULL,                     -- application_ready/needs_clarification/excluded
    open_questions TEXT NOT NULL DEFAULT '[]',-- JSON array
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_records (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    status TEXT NOT NULL DEFAULT 'draft',     -- draft/review/approved/submitted/withdrawn
    resume_version TEXT,
    cover_letter_version TEXT,
    submitted_at TEXT,
    next_action TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id);
CREATE INDEX IF NOT EXISTS idx_fit_listing ON fit_assessments(listing_id);
CREATE INDEX IF NOT EXISTS idx_application_listing ON application_records(listing_id);
