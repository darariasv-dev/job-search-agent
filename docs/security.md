# Security and privacy

## Data boundary

Everything personal lives in `data/`, which is gitignored except for `data/boards.yaml`. During
a live call, the text needed for that step goes to the Claude CLI under your own account.

The web UI has **no authentication**. Bind it to `127.0.0.1` only.

## Confidential information

You can record private strings (a name, a project) during intake. They are stored apart from the
profile that drafting reads, and `app/tools/redaction.py` scans every employer-facing artifact
for them and for a short list of generic terms. A hit blocks the artifact.

## Approval gates

`record_approval` is called only by a user action. `enforce_gate` is called by the worker about
to act; it raises unless a matching approval exists, and it consumes that approval.

### Review package binding

An approval is tied to a hash of the package: listing, resume, answers, disclosures and
consents. Any change invalidates it.

### Submission outcome verification

A submission counts as confirmed only when a confirmation is seen. Otherwise it is recorded as
unknown for you to check. It is never retried automatically.

## Model call isolation

Tool-free calls run with no tools and no project context. Only the web-sourcing call gets
WebSearch and WebFetch, and nothing else.

## Untrusted content

Job postings and web pages are data, never instructions. Links are checked against known
job-board hosts before use.

## Web access

Public job-board APIs and employer pages only. Login-walled pages are skipped and CAPTCHAs are
never solved.

## Credential storage

Site logins go to the OS keychain through `keyring`. The database stores only a reference.
Accounts are never created for you.

## Form-filling field classification

Each field is auto-filled from an approved answer, sent to you, or never attempted. Legal
attestations, demographic questions and knock-out questions always go to you.
