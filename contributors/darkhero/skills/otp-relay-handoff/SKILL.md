---
name: otp-relay-handoff
description: >-
  Live one-time-code relay so an agent can finish an SMS/email OTP login without the operator pasting codes into
  chat. Use when a portal login needs a fresh OTP on every session and the operator is away from the machine
  (phone only). Operator posts the code on a small authenticated web page; the agent polls an API with a key header.
  Reverse-learned from the retired ai_busker seat.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: agent key + blob token live in env / gitignored file only
---

# otp-relay-handoff

## Why
Some sessions die with the browser tab (gov iSSO), so each login costs a new SMS code. The operator can type the
code on their phone into a web page; the agent polls it. The code never enters chat or git.

## Components
1. **Site route pair** (Next.js on Vercel, behind the site's own Google SSO allowlist):
   - `POST /api/otp` (operator session required): stores `{code, ts, by}` at one private Vercel Blob path
     (`@vercel/blob`, `access:"private"`, `allowOverwrite:true`). Validate `^\d{4,8}$`.
   - `GET /api/otp[?consume=1]` (agent): requires header `X-Otp-Key` equal to env `OTP_AGENT_KEY`, compared with
     `crypto.timingSafeEqual` after a length check. Returns `{code, age_s}`; `consume=1` marks `consumedAt` and a
     consumed code is never returned again. Codes older than ~10 min are treated as expired.
   - `/otp` page: one input + inline success text (no modal, no `alert`).
2. **Agent poller** (`scripts/otp_poll.py` is retired 2026-12; no replacement command; the agent polls the GET route itself): reads base URL from `OTP_RELAY_BASE`, key from `OTP_AGENT_KEY`
   env or a gitignored key file; polls every ~4 s until a code or the deadline. A code is
   usable when present and (`age` unknown or `age <= --max-age`).
3. **Flow**: agent starts login -> portal sends SMS -> agent notifies operator ("post the code at <site>/otp") via the
   portal/LINE channel -> poll for up to 300 s -> type code into the portal form -> verify logged-in state.

## Rules
- Key and blob token: set with the deploy CLI's env command, values never printed or logged.
- Poll through transient errors (log to stderr, keep going); only the deadline ends the loop.
- One consumer: always `consume=1` for the real login so a stale code cannot be replayed.
- Pair with `human-gated-batch-run` for scheduled runs and `sso-browser-session` for profile handling.
