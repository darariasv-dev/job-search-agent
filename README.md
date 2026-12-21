# job-search-agent

A local-first job-search assistant. It finds openings on public job boards, checks them against
your real experience, drafts a tailored resume from facts you approved, and can fill and submit
an application after you approve the exact package. Your data stays in files on your machine.

## What it does

| Step | How | Model calls |
|---|---|---|
| Search | Reads public Greenhouse, Lever, Ashby and Workday boards, then screens by title, location, salary, age and clearance | 0 |
| Assess | Scores one posting requirement by requirement. A "supported" claim must cite one of your approved facts or it is demoted in code | 1 per posting, cached |
| Draft | Picks and orders your approved facts as resume bullets, then runs fabrication, confidentiality and style checks. A failing bullet blocks the draft | 0 |
| Translate (optional) | Rewords bullets toward the posting. Every number and name must trace to the source fact | 1 per posting |
| Fill | Fills the form in a visible browser. Stops at a CAPTCHA or login wall and at any question that is yours to answer | 0 or 1 |
| Submit | One attempt, only for a package you approved. Any change to the content cancels the approval | 0 |

Model calls use the Claude Code CLI (`claude -p`) on your own subscription, through
[harness-core](https://github.com/darariasv-dev/harness-core), which routes, caches and logs
each one. No API key is needed.

## Setup

You need Python 3.9 or newer (CI runs 3.9) and git. Live assessments also need the
[Claude Code CLI](https://code.claude.com/docs), signed in. Attended form filling checks that
the screen is unlocked, and that check supports macOS only.

```
git clone <this repo> && cd job-search-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium    # only for form filling
pytest                                   # offline: no network, no model calls
```

Try the pipeline on made-up postings:

```
python scripts/run_pipeline.py --offline
```

## Configure it for you

The shipped values are examples. Change these first.

| File | What to put there |
|---|---|
| `data/candidate_profile.json` | Your resume text, state and office-day limit. Start from `examples/candidate_profile.example.json` |
| `data/approved_experience_facts.json` | Each true statement you are willing to put on a resume. Start from `examples/approved_experience_facts.example.json` |
| `data/boards.yaml` | The employers' job boards to read. The shipped entries are placeholders, so `search` finds nothing until you add real ones |
| `policy/locations.yaml` | Your target metros and their suburbs |
| `policy/search_filters.yaml` | Default search filters |
| `policy/resume_style.v1.yaml` | Style rules, plus internal names from past employers that must never appear |
| `app/tools/role_taxonomy.py`, `app/tools/title_matching.py` | The target roles. As shipped: early-career AI product and solutions roles |

```
cp examples/candidate_profile.example.json data/candidate_profile.json
cp examples/approved_experience_facts.example.json data/approved_experience_facts.json
cp .env.example .env
set -a; source .env; set +a              # .env is not loaded automatically
```

Everything in `data/` except `boards.yaml` is gitignored. Keep it that way.

### Opinions still in the code

The project began as one person's tool, so a few preferences are code, not configuration:

- Metro names also appear in `app/tools/policy_files.py`, `app/pipeline/onsite_areas.py`,
  `app/web/feed.py`, `app/tools/web_sourcing.py` and `scripts/run_pipeline.py`. Change them
  together with `policy/locations.yaml`.
- `app/pipeline/stages.py` drops roles tied to a US territory outside the East Coast.
- `app/pipeline/years_gate.py` treats a requirement of 4 or more years as out of reach.
- Non-US postings are screened out.

## Use it

```
scripts/jobs search                      # find and screen, no model calls
export AGENT_USE_LIVE_CLAUDE=1           # allow real model calls (off by default)
scripts/jobs assess <link>
scripts/jobs draft <link>
scripts/jobs apply <link>
scripts/jobs fill <link>                 # visible browser, never submits
scripts/jobs package <link>
scripts/jobs approve-package <link>
scripts/jobs submit <link>
scripts/jobs status
```

Web UI:

```
uvicorn app.web.main:app --host 127.0.0.1 --port 8000
```

**The web UI has no login.** Keep it on `127.0.0.1`.

## Safety rules, enforced in code

- Submitting needs a fresh approval tied to a hash of the exact package.
- The first submission also needs an approved, attended fill for that employer.
- CAPTCHAs are never solved or bypassed. Accounts are never created.
- A bullet with a number, tool or employer that isn't in its source fact is rejected.
- Site passwords go to the OS keychain, never to the database or `.env`.

You are responsible for the accuracy of what you submit and for following each site's terms.

## Docs

[Architecture](docs/architecture.md) · [Security](docs/security.md) ·
[Submission policy](docs/submission_policy.md) · [Resume style](docs/resume_style.md) ·
[Budget policy](docs/budget-policy.md) · [Evaluation](docs/evaluation.md) ·
[Runbook](docs/runbook.md)

## License

MIT. See [LICENSE](LICENSE).
