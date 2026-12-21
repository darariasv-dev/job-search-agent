-- Ledger parity with harness-core's newer ledger (2026-09-28): harness_core.ledger's
-- record_call_finished writes `num_turns` (the provider's own count of model turns inside
-- ONE call -- structured-output validation retries show up as extra turns). This project's
-- own headless_calls table (0001_init.sql + later ALTERs) is the one the harness writes to
-- here, so it needs the column too; NULL when a harness version doesn't report it.
ALTER TABLE headless_calls ADD COLUMN num_turns INTEGER;
