---
name: ztm-oauth-redirect-fleet
description: >-
  Fleet-wide redirect_uri_mismatch: measure registration state for every site
  from its live login redirect (base64 authError decode + negative control), add
  the missing URI ADD-ONLY in the built-in browser, re-measure until none is blocked.
metadata:
  fleet:
    lane: MTM
    secrets: none
    scheduler: on-demand
    token_budget: low
    concept_id: VAR_AUTH
    species: VAR
    parent: ztm-cursor-edge-auth
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# Fleet redirect_uri_mismatch — measure, list, fix, re-measure

> Scope: many sites × many GCP OAuth clients. For the single-portal case use
> `ztm-portal-google-sso-edge`; for the console click-path use
> `50-techniques/edit-google-oauth-redirect.md`. This skill is the **fleet loop**
> around those.

## Why a probe at all

`probe.ok=true` from an SSO verifier proves only that the OAuth **start** works
(302 → Google). It says nothing about whether the redirect URI is whitelisted.
The mismatch is only visible **inside Google's error payload**, and that payload
is base64. See "Detector rules" below — get this wrong and every site reports
REGISTERED while every login is broken.

## Loop

No script is needed: `curl` measures, the built-in browser edits (the Python helpers were retired 2026-12-21).

1. **Measure** each service in `scripts/inventory.json`, trying its `login_paths` in order. `$UA` is a plain
   desktop-browser User-Agent with no personal detail in it:

   ```bash
   L=$(curl -s -o /dev/null -A "$UA" -w '%{redirect_url}' "$ORIGIN/api/auth/login")   # -> accounts.google.com/...
   G=$(curl -s -o /dev/null -A "$UA" -w '%{redirect_url}' "$L")                        # Google's own answer
   A=$(printf %s "$G" | sed -n 's/.*[?&]authError=\([^&]*\).*/\1/p' | sed 's/%3D/=/g' | tr '_-' '/+')
   while [ $(( ${#A} % 4 )) -ne 0 ]; do A="$A="; done
   printf %s "$A" | base64 -d | tr -cd '[:print:]' | cut -c1-40                       # redirect_uri_mismatch / nothing
   ```

   `client_id` and `redirect_uri` are query parameters of `$L`.
2. **Control the measurement, every run:** same `client_id`, once with a URI that just measured registered and
   once with `https://definitely-not-registered-xyz.example.com/cb`. The first must give no `authError`, the second
   `redirect_uri_mismatch`. The opposite verdict accuses the measurement; no verdict at all is not a pass.
3. **Add** the canonical URI for each mismatch (section "Who can edit").
4. **Re-measure.** Done when every service that expects a login is registered on its canonical origin.

## Detector rules (all five are load-bearing)

1. **Suppress redirects.** The `Location` header is the evidence; a following
   client swallows it.
2. **Decode `authError`.** Google 302s to
   `accounts.google.com/signin/oauth/error?authError=<urlsafe-base64 protobuf>`;
   the literal `redirect_uri_mismatch` exists only in the decoded bytes.
   Re-pad to a multiple of 4 before decoding.
3. **Send a Chrome User-Agent.** Cloudflare answers `Python-urllib` with error
   1010 before the request reaches the app.
4. **Negative control, self-maintaining.** Feed the same client one URI observed
   REGISTERED *in the current state file* and one certainly bogus. Never hard-code
   the positive case — the moment that site becomes the thing being fixed, the
   control fires a false alarm (this happened 2026-08-06 with `ai-career`).

   **The bogus host must be syntactically real.** Measured 2026-08-10: Google
   validates the host against its OAuth policy *before* comparing the URI against
   the client, so a host under the RFC 2606 reserved `.invalid` TLD answers
   `invalid_request`, not `redirect_uri_mismatch` — the negative control never
   reached the comparison it exists to exercise, and had been passing a policy
   rejection off as proof. `BOGUS_HOST` is now under `example.com`: IANA holds it
   permanently, so it is equally unacquirable, but it is a real domain.

   ```
   definitely-not-registered-xyz.invalid      -> invalid_request       (OAUTH_ERROR)
   definitely-not-registered-xyz.example.com  -> redirect_uri_mismatch (MISMATCH)
   ```

   Do not "harden" this back to a reserved TLD. The control goes silently inert.
5. **Registration and origin are orthogonal axes, not one verdict.** Google's
   approval is not the site's approval: compare the emitted `redirect_uri`'s
   normalized origin (scheme + hostname + effective port) with the service's
   declared `canonical_origin`. A URI left over from a previous host stays
   registered forever, so Google returns consent, issues a `code`, and strands the
   user on a dead deployment. `registration` grades
   `REGISTERED|MISMATCH|OAUTH_ERROR|UNREACHABLE|…` and `origin` grades
   `MATCH|STALE|INSECURE_SCHEME|CREDENTIALS|MALFORMED` **independently** — a
   MISMATCH row still reports its origin evidence rather than suppressing it,
   which is what makes the handoff able to say "register the canonical URI, not
   the one being emitted". The row-level `verdict` is `OK` / `BLOCKED` /
   `NOT_APPLICABLE`. (Measured 2026-08-09: `ai-ziyaoastro` emitted
   `ai-ziyaoastro.vercel.app`, answering 402 `DEPLOYMENT_DISABLED`; re-measured
   2026-08-10 its emit side had been flipped and the origin now reads `MATCH`.)

## Coverage and verdicts

Coverage comes from `scripts/inventory.json` (schema 1). Each
service declares `expects_login`, `login_paths`, `canonical_origin`, `client_id`,
and where the coverage claim came from — so "every site was checked" is a
statement about a reviewed file, not about whatever directories happened to exist
at run time. A deployed worker absent from the inventory is reported as
`undeclared`, never silently skipped.

`expects_login: false` (currently `ai-fleet-fly-hooks`, `ai-trader` — hooks-only,
no browser login) grades `NOT_APPLICABLE` and issues **no** Google request at all.
For every other service a missing or unreachable login endpoint is **blocking**
(`LOGIN_MISSING` / `LOGIN_UNREACHABLE`): a site that declares Google SSO and
serves no login is broken, and the old `NO_LOGIN` grade let exactly that state
sit outside the failure count.

**Fix order for a stale origin is load-bearing:** register the new URI in the
console FIRST, then flip the app's emit side (`GOOGLE_REDIRECT_URI` or whatever
derives it). Reversed, a site that was broken *after* login becomes a site that
cannot reach consent at all. Flipping the emit side converts the row to
`MISMATCH` — that is the correct prerequisite state, not a regression.

## Configuring sites

Everything lives in `scripts/inventory.json`, one entry per service:

```json
{
  "worker": "ai-jci-taipei",
  "expects_login": true,
  "login_paths": ["/api/auth/signin/google", "/login"],
  "canonical_origin": "https://ai-jci-taipei.kyloren.workers.dev",
  "coverage_source": "cf-deploy-configs/ai-jci-taipei"
}
```

`login_paths` is tried in order; the first path that 3xx's to accounts.google.com
wins. `canonical_origin` is what the redirect URI **should** be built from, and is
the only thing an `ADD:` line is ever derived from. **Probe the origin that
resolves, not the one `wrangler.jsonc` intends** — a `custom_domain` route whose
DNS is not cut over yet returns `getaddrinfo failed`, which grades
`LOGIN_UNREACHABLE`, not a mismatch.

## ADD-ONLY discipline

Clients are shared across sites (`ai-ut` and `ai-eatery` sit on one client;
`433379372607-*` covers five). In **Authorised redirect URIs** — not JavaScript
origins — click **+ Add URI** and add a line. **Never edit or delete an existing
line**: that takes a currently-working site offline.

## Who can edit — the agent can, via the seeded realm (do not hand this off by reflex)

There is still **no public API**. `gcloud alpha iam oauth-clients` is Workforce
Identity Federation (`Listed 0 items` on a project with live Web clients —
verified); `gcloud iap oauth-clients` is IAP brands only. Classic Web clients are
driven by the console's private `clientauthconfig` backend. Console UI only.

**The agent edits it in the built-in browser** (operator 2026-08-12: 「以後自己想辦法登入進來處理」), not the operator:

1. Project = the numeric prefix of the `client_id` read from the live redirect. `_registry/fleet-oauth-clients.json`
   is a plan and was wrong for `jci_taipei` and `ai_eatery`; do not take the project from it.
2. Open `https://console.cloud.google.com/auth/clients/<client_id>?project=<number>`. Never a bare
   `/apis/credentials`: it opens whatever project was used last (measured: `messages-fracdigi-com` instead of
   `jci-taipei`). A sign-in page means no session: `browser-login-handoff`; the agent never types the password.
3. Run `references/console-locate.js` in the page. It returns the values of both sections and the index of the
   right 「新增 URI」 button. Two sections carry identical buttons and placeholders, so "the last blank input"
   can be the JavaScript-origins box. `no-access` accuses the account; `redirect-heading-not-found` accuses the
   selectors, so stop and look instead of clicking.
4. Record the current redirect list and origins list, click that add button, type the one new URI, save.
5. Reload the page and run the probe again: every old redirect line is still there, the origins list is
   unchanged, the new line is present. Anything else: report it at once and do not retry blind.

## Reach — which projects the agent can actually edit

Measured 2026-08-12. **Do not assume this table; open the client page (steps 1-3 above are
read-only) and look.**

| GCP project | number | sites | access |
|---|---|---|---|
| `iron-wave-466411-v5` | 433379372607 | busker, career, darkhero, eatery, search, ut, ziyaoastro | OK |
| `jci-taipei` | 576912529343 | jci-taipei | OK |
| `messages-fracdigi-com` | 786327629029 | fracdigi | OK |
| *(unnamed)* | 178918414586 | heartlink | **NO_ACCESS** |

**Applied 2026-08-12:** six clients took one ADD each —
busker, career, darkhero, search, ut, ziyaoastro — no existing line lost and no
JavaScript origin touched. Fleet moved `OK=3 BLOCKED=7` → **`OK=9 BLOCKED=1 N/A=2`**, and all six live `/api/auth/login` replays reach Google
consent/signin with no `authError`. `ai-eatery` and `ai-ut` are **different sites
sharing one client** (`433379372607-ra924imb7vsm…`): eatery's line was already on it
and stayed untouched.

`ai-heartlink` is a **declared exception, not a bug in this skill**: the console
answers 「您必須取得「專案」的其他存取權：178918414586」 and `gcloud projects list`
for this account returns five projects that do not include it — the project belongs
to a different Google account. Two ways out, both operator decisions: grant
`scss1199@gmail.com` a role on 178918414586, or recreate heartlink's client inside
`iron-wave-466411-v5` and re-wire `ai_heartlink/config/gcp_oauth.json`. Until then
heartlink stays without access.

## Browser surface (operator policy 2026-08-06)

**Only the Claude-internal browser** (`mcp__Claude_Browser__*`) may be driven.
The operator's own Windows Chrome is **off limits**: that rules out
`mcp__claude-in-chrome__*`, the `cdp` realm (attach to `localhost:9222`), and any
Playwright run that launches the operator's default profile. A session in *their*
browser is their session; borrowing it silently is what the policy forbids.

Before declaring "blocked", confirm the surface: the internal browser landing on
`accounts.google.com/signin` means no session, not a broken URL.

## Do not block delivery on this

If a URI cannot be registered now, ship the site behind a `kind:"passcode"`
session branch signed by a `SITE_PASSCODE` env set through the deploy CLI: it
bypasses the email allowlist, gives an access-controlled live site immediately,
and leaves Google SSO intact to auto-activate the moment the URI lands.

## CITE

`50-techniques/edit-google-oauth-redirect.md` ·
`50-techniques/automate-google-oauth-redirect-uri.md` ·
`50-techniques/add-missing-gcp-redirect-uris.md` ·
`50-techniques/swap-gcp-oauth-redirect-uri-slots-to-add-new-callb.md` ·
`ztm-portal-google-sso-edge`
