---
name: human-gated-batch-run
description: >-
  Pattern for a periodic job that needs a human at one step (portal login with OTP, approval before submitting
  forms). Use when a HubClock rider must fire on fixed calendar days, notify the operator, wait for an explicit
  confirm flag, and then run exactly once per day. Reverse-learned from the retired ai_busker seat.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: HubClock rider (never schtasks)
---

# human-gated-batch-run

Use when automation cannot be fully unattended (government SSO, SMS OTP, "submit" buttons the operator must bless).

## Shape (one Rust subcommand per step, run by one HubClock tick; no Python)

1. `date-gate` — exit 0 only on configured run days (default from a `run_days` list in a local gitignored
   preferences file, with a hard-coded fallback). Use an explicit timezone offset.
2. `notify` — non-blocking inline notification (toast/portal item). Never `alert()`/modal windows.
3. `confirm` — operator action writes `state/confirm.flag` (JSON with `confirmed_at`). Absence = status
   `awaiting_confirm`, tick exits 0.
4. `tick` (rider entry) — order: already-ran-today? -> date gate -> notify -> confirm flag present? -> run.

## Rules that made it safe

- **Idempotent per day**: `state/run_state.json` -> `runs[YYYY-MM-DD] = {status, detail, ts}`; status `completed`
  short-circuits the tick; `--force` overrides. Statuses: `awaiting_confirm`, `confirmed`, `completed`, `failed`.
- **Consume the confirm flag** at run start so one confirmation authorises one run.
- Register as a HubClock rider with `--cadence @HH:MM --gate "<exe> date-gate"`; propose, do not arm without
  operator authorisation. No Windows Task Scheduler.
- When login needs an SMS code, fetch it through skill `otp-relay-handoff`; browser profile handling is in
  `sso-browser-session`.
- Keep credentials and personal data out of the repo; preferences ship as `preferences.example.json` + schema.
- A tick that only implements the gate and leaves the action as a stub must say so in the status detail
  (never report "ran" for a stub).
