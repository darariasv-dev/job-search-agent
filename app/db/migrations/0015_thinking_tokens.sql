-- Section G0.1 (2026-09-12): a traced call showed the
-- envelope's usage object carries usage.output_tokens_details.thinking_tokens as a real,
-- separate figure NOT previously parsed by _extract_usage -- of that call's 5,351
-- output_tokens, 2,496 were extended-thinking tokens, not the structured answer itself. It
-- must never be blended into output_tokens.
ALTER TABLE headless_calls ADD COLUMN thinking_tokens INTEGER;
