-- Ledger parity with harness-core 0.6.0 (2026-11-23): harness_core.ledger's record_call_started
-- now writes `image_count` and `image_bytes` (number and total raw size of images attached to a
-- call). This project's own headless_calls table is the one the harness writes to here, so
-- without these columns every harness call from agent-system fails with
-- "table headless_calls has no column named image_count". NULL/0 for text-only calls.
ALTER TABLE headless_calls ADD COLUMN image_count INTEGER;
ALTER TABLE headless_calls ADD COLUMN image_bytes INTEGER;
