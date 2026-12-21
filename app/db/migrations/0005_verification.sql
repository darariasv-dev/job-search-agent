-- Adds a real verification status alongside the existing last_verified_at column.
-- last_verified_at (0001_init.sql) previously meant "ingest time" (set unconditionally in
-- app/workers/sourcing.ingest_listings) -- this migration repurposes it to its literal
-- meaning, last time app/workers/verification.verify_listing actually ran against this
-- listing, and the ingest-time write to it is removed in the same change.
ALTER TABLE listings ADD COLUMN last_verified_status TEXT;
