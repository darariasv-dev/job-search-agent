-- Adds storage needed for real (live web-search) sourcing (docs/architecture.md, Phase 3):
--  - raw_json: the full listing dict as ingested, populated at ingest time for BOTH the
--    fixture path and the live path. Replaces the Phase-2-only hack in
--    app/workers/sourcing.get_listing_raw_requirements, which re-scanned the fixture file by
--    content hash -- that approach doesn't work once listings come from a live search.
--  - source_confidence: the code-enforced domain-trust tier from
--    app/workers/source_trust.classify_source (verified_ats / employer_domain_unverified).
--    A rejected_aggregator listing is excluded at ingest and never inserted, so this column
--    never holds that value in practice.
ALTER TABLE listings ADD COLUMN raw_json TEXT;
ALTER TABLE listings ADD COLUMN source_confidence TEXT NOT NULL DEFAULT 'employer_domain_unverified';
