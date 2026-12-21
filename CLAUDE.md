# CLAUDE.md

Rules for working on this repo. `README.md` covers setup; `docs/` has the detail.

## Boundaries

- **No personal data in git.** Resume content, facts, salary target and the application tracker
  live in `data/` (gitignored).
- **Site credentials live only in the OS keychain** (`app/tools/credentials.py`).
- **No paid API path.** Tool-free model calls go through `app.pipeline.router.call_model`. The
  one exception is `app.tools.claude_headless.call_headless_web`, which needs web tools.
  `tests/unit/test_no_bypass_harness.py` guards this.
- **Approval gates are code, not prompts** (`app/tasks/approval_gates.py`).
- **Confidential information never reaches an employer-facing artifact.** `app/tools/redaction.py`
  scans every one and fails closed.
- **No resume fabrication.** Tailoring may reorder, reword and emphasize. It never invents or
  inflates titles, dates, employers, tools or results.
- **A failing style check blocks the draft.** Fix the wording, never the rule
  (`docs/resume_style.md`).
- **Every submission needs a fresh approval** of the exact, hash-bound package. This never
  becomes unattended, whatever the volume (`docs/submission_policy.md`).

## Commands

```
source .venv/bin/activate
pytest                                   # offline only
python scripts/run_pipeline.py --offline
uvicorn app.web.main:app --reload --host 127.0.0.1 --port 8000
```

## Testing

Unit and integration tests run fully offline: no live network and no live model calls.
