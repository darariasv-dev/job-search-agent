# Submission policy

1. **Every submission needs your approval** of the exact, hash-bound package. No volume of past
   submissions changes that.
2. **The first submission also needs evidence.** Until one application is confirmed, one of
   these must hold:
   - you approved an attended fill for this employer (mode `supervised` or `agent_attended`), or
   - the read-only form corpus has reached `AGENT_RECON_TARGET_COUNT` (default 100).
3. **One attempt.** `submit_application` never retries.

## Fill modes

| Mode | Who is present | Counts toward the first submission | Counts toward unattended filling |
|---|---|---|---|
| `supervised` | You, at the keyboard | Yes, once approved | Yes, once approved |
| `agent_attended` (`jobs fill <link> --agent`) | Visible browser, machine unlocked and active | Yes, once approved | No |
| unattended | Nobody | No | No |

A visible CAPTCHA or a login wall without stored credentials ends the fill and hands it to you.
