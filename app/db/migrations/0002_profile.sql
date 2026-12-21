-- Experience profile (employer-facing source of truth) and private preferences
-- (never read by anything that generates employer-facing text). Single-row tables
-- keyed by a fixed id — this is a single-user system, not multi-tenant.

CREATE TABLE IF NOT EXISTS experience_profile (
    id TEXT PRIMARY KEY DEFAULT 'default',
    resume_text TEXT,
    target_titles TEXT,
    industries TEXT,
    seniority TEXT,
    roles_to_avoid TEXT,
    employment_type TEXT,
    state_of_residence TEXT,
    commute_tolerance_miles TEXT,
    max_office_days_per_week TEXT,
    relocation_possible TEXT,
    availability_hours TEXT,
    travel_overtime_oncall_tolerance TEXT,
    work_authorization TEXT,
    search_frequency_and_volume TEXT,
    updated_at TEXT NOT NULL
);

-- Never joined against or read by app/workers/tailoring.py or any employer-facing
-- generation path. See docs/security.md.
CREATE TABLE IF NOT EXISTS private_preferences (
    id TEXT PRIMARY KEY DEFAULT 'default',
    confidential_note TEXT,
    updated_at TEXT NOT NULL
);

ALTER TABLE listings ADD COLUMN office_days_per_week INTEGER;

CREATE TABLE IF NOT EXISTS resume_versions (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    version_label TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
