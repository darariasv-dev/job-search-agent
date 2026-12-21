-- Adds relative call-size accounting to the headless-call ledger (2026-09-10). This is NOT a dollar or subscription-quota figure -- no such figure
-- is obtainable on a subscription plan (see docs/budget-policy.md's "honest limitation").
-- It is an internal, relative measurement (characters, estimated as chars/4 for tokens) used
-- only to compare this project's own call sizes/counts before and after cost-reduction work.
ALTER TABLE headless_calls ADD COLUMN model TEXT;
ALTER TABLE headless_calls ADD COLUMN prompt_chars INTEGER;
ALTER TABLE headless_calls ADD COLUMN response_chars INTEGER;
