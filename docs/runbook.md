# Runbook

**Start:** `uvicorn app.web.main:app --host 127.0.0.1 --port 8000`. On macOS you can double-click
`Jobs.command`.

**Stop:** Ctrl-C. If `Jobs.command` started the server, stop that `uvicorn` process.

**Back up:** stop the app and copy `data/`. Keychain passwords are not in it.

**Restore:** stop the app and put the copy back.

**Schedule (optional):** `scripts/run_daily_search.sh` can be run by launchd or cron. macOS blocks
background jobs from iCloud Drive folders, so keep the checkout outside iCloud if you do this.

## Troubleshooting

- **Quota or rate-limit error:** the task waits. Run it again later.
- **"Refusing to make a real model call":** set `AGENT_USE_LIVE_CLAUDE=1`.
- **Browser not found:** run `python -m playwright install chromium`.
- **Database locked:** stop the second process that is writing.
