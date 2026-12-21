-- Outreach workflow MVP (2026-09-11): rank a contact, draft a message, require local
-- approval bound to the exact recipient/channel/message, simulate sending, track a response.
-- Four tables, one per stage, mirroring how application_records / application_packages /
-- submission_attempts already split the application pipeline. No changes to gate_approvals,
-- experience_facts, fit_assessments, or listings -- all reused as-is.

CREATE TABLE IF NOT EXISTS outreach_contacts (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    person_key TEXT NOT NULL,              -- normalized "name|employer", detects the SAME
                                            -- real person recurring across different listings
    name TEXT NOT NULL,
    role TEXT,
    employer TEXT NOT NULL,
    profile_reference TEXT,                -- free-text pointer, never a live-fetched URL
    category TEXT NOT NULL,                -- existing_connection|recruiter|hiring_manager|teammate
    relationship_evidence TEXT,            -- WHY this category/relationship is believed true
    employment_verified_at TEXT,
    employment_confidence TEXT NOT NULL DEFAULT 'unknown',  -- confirmed|likely|uncertain|unknown
    personally_known INTEGER NOT NULL DEFAULT 0,
    do_not_contact INTEGER NOT NULL DEFAULT 0,
    do_not_contact_reason TEXT,
    is_fixture INTEGER NOT NULL DEFAULT 1, -- always 1 in this phase; never a live-scraped contact
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_contacts_listing ON outreach_contacts(listing_id);
CREATE INDEX IF NOT EXISTS idx_outreach_contacts_person_key ON outreach_contacts(person_key);

CREATE TABLE IF NOT EXISTS outreach_selections (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    selected_contact_id TEXT REFERENCES outreach_contacts(id),  -- NULL = insufficient evidence
    selection_rationale TEXT NOT NULL,
    selection_purpose TEXT,
    rejected_json TEXT NOT NULL DEFAULT '[]',   -- [{contact_id, name, category, score, reason}]
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_selections_listing ON outreach_selections(listing_id);

CREATE TABLE IF NOT EXISTS outreach_messages (
    id TEXT PRIMARY KEY,
    listing_id TEXT NOT NULL REFERENCES listings(id),
    contact_id TEXT NOT NULL REFERENCES outreach_contacts(id),
    channel TEXT NOT NULL,
    draft_text TEXT NOT NULL,
    cited_fact_ids_json TEXT NOT NULL DEFAULT '[]',
    cited_opportunity_fields_json TEXT NOT NULL DEFAULT '[]',
    clarification_questions_json TEXT NOT NULL DEFAULT '[]',
    content_hash TEXT NOT NULL,            -- sha256 of {contact_id, channel, draft_text}
    status TEXT NOT NULL DEFAULT 'drafted',-- drafted|simulated_sent|superseded
    superseded_by TEXT REFERENCES outreach_messages(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_messages_contact ON outreach_messages(contact_id);
CREATE INDEX IF NOT EXISTS idx_outreach_messages_listing ON outreach_messages(listing_id);

CREATE TABLE IF NOT EXISTS outreach_events (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES outreach_messages(id),
    event_type TEXT NOT NULL,   -- simulated_sent|response_positive|response_negative|
                                -- response_uncertain|followup_suggested|reconciled
    event_at TEXT NOT NULL,     -- the injected/explicit clock value, not wall-clock time
    detail TEXT,
    next_action TEXT,
    is_simulated INTEGER NOT NULL DEFAULT 1,  -- structurally distinguishes this from any
                                               -- future real-send record type
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_events_message ON outreach_events(message_id, event_at);
-- Duplicate-send prevention: same partial-unique-index technique as submission_attempts.
CREATE UNIQUE INDEX IF NOT EXISTS idx_outreach_one_send_per_message
    ON outreach_events(message_id) WHERE event_type = 'simulated_sent';
