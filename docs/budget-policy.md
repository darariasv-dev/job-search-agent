# Budget policy

A Claude subscription has no programmatic quota reading, so this project never shows a quota
percentage. It keeps usage low instead:

1. Plain-code filters run before any model call.
2. Results are cached by content, facts, taxonomy, scoring policy and model. Unchanged inputs
   cost nothing.
3. Each task uses the cheapest tier that measured well enough (`policy/model_routing.v1.yaml`).
   Text an employer will read stays on the strong tier, in code.
4. Every call is logged with its token counts. CLI cost figures are estimates, not charges.
5. A rate-limit or quota error stops the run. It is never retried into, and there is no fallback
   to a paid API key.

Live calls are off unless `AGENT_USE_LIVE_CLAUDE=1`.
