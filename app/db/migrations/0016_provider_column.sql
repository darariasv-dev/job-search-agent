-- Router extension (2026-09-13): every ledger row records WHICH provider answered
-- (claude_cli | ollama | <hosted name>) alongside the model id, so per-provider usage and
-- per-provider demotion rates can be reported. Provider NAME only -- never a key or URL.
ALTER TABLE headless_calls ADD COLUMN provider TEXT;
