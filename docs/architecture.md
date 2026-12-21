# Architecture

One Python process, one SQLite file, one local web UI. Plain code decides what happens; a model
is called only for bounded, single-purpose steps.

```
boards.yaml -> search -> screen -> assess -> score -> draft -> package -> approve -> submit
               (code)    (code)    (model)   (code)   (code)   (code)     (you)      (code)
```

## Modules

| Path | Owns |
|---|---|
| `app/pipeline/` | Search, screening, assessment, scoring, drafting, and the model router and cache wrappers |
| `app/tasks/` | Task state machine and approval gates |
| `app/workers/` | One bounded job each: sourcing, fit, tailoring, form filling, submission, verification, outreach drafts |
| `app/tools/` | Job-board readers, browser automation, keychain access, redaction and fabrication checks |
| `app/accounting/` | Ledger of every model call |
| `app/orchestrator/` | Deterministic scheduling |
| `app/web/` | FastAPI UI |
| `app/db/` | SQLite schema and versioned SQL migrations |
| `policy/` | Versioned, content-hashed settings. A change invalidates only the cached results it affects |

## Approval boundary

These actions need a recorded user approval, which is consumed once used: submit an application,
send a message, create an account, publish or change a profile, disclose confidential
information, negotiate pay, book an interview, delete or withdraw an application, pay a fee.
See `app/tasks/approval_gates.py`.

## Graduated trust for form filling

Filling a form starts supervised. After enough user-approved supervised fills on known platforms
(`AGENT_FORM_FILL_SUPERVISED_THRESHOLD`, default 30), filling may run unattended. Submission
never graduates.

## Application submission

`app/workers/submission.py::submit_application` is the only caller of
`browser_automation.submit_form`. It re-checks that the job is still open, checks the approval
against the package hash, clicks once, and records either a confirmation or "unknown". It never
retries. See `submission_policy.md`.

## Listing verification

`app/workers/verification.py` checks, without a model, that a posting is still live and recent
before it is assessed or submitted.

## Pre-submission pattern-recognition pass

`scripts/run_recon_batch.py` opens real application forms read-only and records what they ask.
It never types or submits.
