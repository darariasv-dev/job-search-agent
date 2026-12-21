-- Captures the claude CLI's OWN provider-reported usage from its --output-format json
-- envelope (confirmed live 2026-09-09/2026-09-10: the envelope carries a `usage` object with
-- input_tokens/output_tokens/cache_read_input_tokens, plus top-level total_cost_usd and
-- duration_api_ms), instead of only the chars/4 estimate added in 0007. `usage_source`
-- distinguishes 'measured' (the envelope's own usage object was present) from 'estimated'
-- (fell back to chars/4 because the envelope was missing/malformed) -- these are never
-- summed together as if they were the same kind of number.
ALTER TABLE headless_calls ADD COLUMN input_tokens INTEGER;
ALTER TABLE headless_calls ADD COLUMN output_tokens INTEGER;
ALTER TABLE headless_calls ADD COLUMN cache_creation_input_tokens INTEGER;
ALTER TABLE headless_calls ADD COLUMN cache_read_input_tokens INTEGER;
ALTER TABLE headless_calls ADD COLUMN total_cost_usd REAL;
ALTER TABLE headless_calls ADD COLUMN duration_api_ms INTEGER;
ALTER TABLE headless_calls ADD COLUMN usage_source TEXT;
