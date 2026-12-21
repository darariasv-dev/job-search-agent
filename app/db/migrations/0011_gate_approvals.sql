-- The real enforcement primitive behind app/tasks/approval_gates.py (2026-09-10 repair).
-- Before this table, only submit_application had genuine enforcement (via
-- application_records' own state machine); the other 8 gated actions had no code path
-- checking approval_gates.py at all. A single generic table, generalized across all 9
-- actions, mirrors application_packages' versioned/hash-bound approval-unit template.
CREATE TABLE IF NOT EXISTS gate_approvals (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,             -- one of approval_gates.APPROVAL_GATED_ACTIONS
    scope_type TEXT NOT NULL,         -- 'application' | 'listing' | 'global'
    scope_id TEXT,                    -- e.g. application_records.id; NULL for scope_type='global'
    content_hash TEXT,                -- NULL for actions with no bound content (delete/withdraw);
                                       -- set for actions with content (message text, negotiation
                                       -- terms) using the same sha256(json.dumps(dict, sort_keys=True))
                                       -- convention as submission.compute_package_hash
    approved_by TEXT NOT NULL,        -- 'user' (single-user system; kept for future auditability)
    approved_at TEXT NOT NULL,
    consumed_at TEXT                  -- set once the approval is actually used, so a stale
                                       -- approval can never silently cover a second, later
                                       -- instance of the same action
);
CREATE INDEX IF NOT EXISTS idx_gate_approvals_lookup
    ON gate_approvals(action, scope_type, scope_id, content_hash);
