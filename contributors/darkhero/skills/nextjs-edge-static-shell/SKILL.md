---
name: nextjs-edge-static-shell
description: Patterns for a Next.js (App Router) dashboard/web app on Cloudflare Workers that stays under the free CPU limit - static page shells, router Worker + private server Worker, prerendered HTML/RSC copied into Assets, public-env inlining gate, single canonical origin, webhook-vs-auth-gate rules, same-origin Firebase SSO, security headers, zh-TW lint, role-matrix route traversal. Use when a Next.js site on Workers hits exceededResources/CPU limits, when designing auth gating for pages and webhooks, or before shipping any multi-role site. Reverse-engineered from the fracdigi psync site (2026-12-16).
---

# nextjs-edge-static-shell

Source: fracdigi psync (Next.js 15 + OpenNext + Cloudflare Workers + Firebase). Generic; no brand data.
Companions: `deploy-nextjs-cloudflare` (the deploy transaction), `ztm-web-stack` (auth/webhook router), `web-ui-taste` (look and a11y).

## 1. Make pages static shells, authorize in the API

Cause of Worker `exceededResources`: every authenticated page was dynamic, so each navigation booted a ~15 MB server handler (cold CPU ~10 ms p50 on Free).
Fix pattern:
- Dashboard pages render no per-user data on the server. UI prefs resolve after hydration. Real authorization lives in each API handler (verify the token cryptographically there) and in DB rules.
- Dynamic entity pages become static editor shells with a query id (`/lead-editor?id=X`). Keep legacy path URLs alive with `redirects()` in `next.config` (`/leads/:id` -> `/lead-editor?id=:id`).
- Next middleware that does cookie checks can itself blow the 10 ms CPU cap. Either disable it for the Worker target (matcher to a dead path) and rely on a client "session alive" guard plus API auth, or move the cookie-presence redirect into the router Worker. Never put crypto (JWT verify, admin SDK) in middleware.

## 2. Two-Worker boundary (router + private server)

- Public Worker = tiny router (`templates/router-worker.mjs`): GET/HEAD non-`/api/` requests try the Assets binding first; a hit is tagged `X-Worker-Boundary: router`; everything else goes through a Service Binding to the private OpenNext server Worker (tagged `server`).
- RSC navigations (`RSC: 1` header) map to `<route>.rsc` in Assets, forced `Content-Type: text/x-component` and a `Vary` listing `RSC, Next-Router-State-Tree, Next-Router-Prefetch, Next-Router-Segment-Prefetch, Next-Url`.
- Build step copies every route in `.next/prerender-manifest.json` (both `.html` and `.rsc`) into the Assets dir (`templates/copy-prerendered-assets.mjs`; it throws if any file is missing).
- Hashed `/_next/static/*` and brand assets are served by Assets without running Worker code.
- Server Worker: bundle the OpenNext handler, pin NextServer `minimalMode` before construction (the router already ran middleware), and set `routePreloadingBehavior: "none"` in `open-next.config.ts` (preloading adds cold CPU).
- Version affinity: upload server version first, inject its version id into the router as a `Cloudflare-Workers-Version-Overrides` header, deploy router, then promote server. Keep the previous router+server ids as the rollback pair. Do not use the stock one-command deploy for this topology.
- Budget file (checked in): router entrypoint <= 50 KB raw / 15 KB gz, middleware <= 500 KB, server handler tracked, router CPU p99 <= 7 ms, zero `exceededResources`, zero server invocations for static navigation. Gate with a local workerd run: ~25 HTML + 25 RSC requests, one immutable asset (no marker), one unauth redirect, one API (marker `server`).
- Pitfalls: bundle patches (string-replace into the generated handler) must throw when the marker is missing, never silently skip; a protobufjs `utf8Write` two-arg call misbehaves under workerd node:buffer compat, use the library's own UTF-8 writer. Long/retryable/fan-out work goes to Queues or Workflows, not the request Worker.

## 3. Public env is a build-time fact

`NEXT_PUBLIC_*` are compiled into client chunks; Worker runtime vars arrive too late. Build wrapper: read public vars from the target's wrangler config (only keys with that prefix, never load secret files), merge into the build env, fail on missing/mismatched project id, then run `templates/verify-public-env-inlined.mjs` on `.open-next/assets/_next/static/chunks` with the public values. Also keep a names-only secret check (`wrangler secret list` JSON names vs a required list; print missing names, never values).

## 4. One canonical origin, in code and in a gate

- A single `CANONICAL_APP_ORIGIN` constant; every emailed/OAuth/webhook URL derives from it. Rewrite third-party-generated links (Firebase email-link, `continueUrl`) onto it, handling legacy `*.firebaseapp.com` / `*.web.app` hosts.
- A "no retired host" verifier greps runtime source and active package scripts for old hosts and deploy commands of the retired platform, and asserts the ship script contains the dry-run, deploy, smoke and `origin/main` steps. Moving platforms without this gate leaves silent dual deploys.
- Post-deploy gate: fetch fixed paths with `redirect: "manual"` and assert exact statuses (page 200, protected API 401, webhook GET 405 or 403, config endpoint 200 and `canonicalOrigin` equals the base).
- Expose `/api/build-stamp` (commit sha + commit time, generated at prebuild; accept `BUILD_COMMIT_SHA/DATE` env for archive builds that have no `.git`) so a verifier can tell which build it is probing.

## 5. Auth gate vs webhooks (root cause of "messages show but not live")

Inbound webhooks (Meta, LINE, cron) send no cookie and do not follow 307s. A session gate in front of them silently drops every event. Rules:
- Public-prefix allowlist matches whole path segments (`p === prefix || startsWith(prefix + "/")`). A raw `startsWith("/f")` once exposed `/firebase`.
- Webhooks, cron, public form submit, data-deletion callbacks and the auth-proxy path are public at the gate and authenticated inside the handler: HMAC over the raw body, fail-closed 401 when the secret is unset, cron by shared secret.
- Never ship a bypass cookie or default-on demo flag. Decouple "data mode" (mock vs real) from "auth required" as two env flags.

## 6. SSO without popups (same-origin Firebase)

`signInWithRedirect` only; reverse-proxy `/__/auth/*` and `/__/firebase/*` to the Firebase hosting site with `rewrites()` (a rewrite, not a 302), set `authDomain` to the app's own origin, register `https://<origin>/__/auth/handler` on the OAuth client, and make `/__` public at the gate. This avoids third-party storage partitioning breakage. CSP must allow the gapi iframe origins (`apis.google.com`, `accounts.google.com`) or sign-in fails with `auth/internal-error`.

## 7. Security headers baseline (`next.config` headers())

`X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy` denying camera/mic/geolocation, HSTS 2y + includeSubDomains + preload, CSP with `frame-ancestors 'none'`, `base-uri 'self'`, `form-action 'self'`; `unsafe-eval` only when `NODE_ENV=development` (dev HMR hydration silently fails without it).

## 8. Content and form patterns

- zh-TW sites: `templates/verify-no-simplified-chinese.mjs` scans UI source for simplified-only glyphs and fails ship. Extend the glyph list per project.
- Forms as data: a template is `{key,name,description,fields:[{key,label,type,required,placeholder,options,readOnly}]}`; one renderer, public routes short (`/f/<slug>`) plus a workspace-scoped long form, both public at the gate, validated server-side. Test ids (`data-testid="form-field-<key>"`, `form-submit`, `public-form-success`) drive a Playwright check of list, role redirect, render and submit.
- Mobile density gates are plain source assertions (regex on the component files) run in `npm run verify:*`; cheap, zero model tokens.
- Architecture/explainer copy lives in one meta module owned by one seat; UI components import it, never hardcode text.

## 9. Role-matrix traversal verify

Mint one real session per role (L1/L2/L3 style), hit every route and API with `redirect:"manual"`, compare to a minimum-role table: denied APIs must be 401/403/404; denied pages may be redirect-to-signin or a 200 shell (client guard) but never data. Write a baseline JSON keyed by build stamp: same build => matrix must be identical, new build => review diff then `--write-baseline`.

## 10. Ship lessons

- `git push` is not deploy. When the host has no Git integration the only live path is the deploy command; a ship script must commit, push, deploy, then curl the live URL and print sha + URL. A push-only script that exits 0 left prod stale for days.
- Verify on the live URL (curl status, one DOM assert), not by spinning local servers, unless the gate explicitly needs workerd.
- Parallel agents on one repo: split by path ownership (backend: api/server lib; frontend: pages/components/hooks), shared files edited by one seat per round, `git pull --rebase` before ship.
- Do not commit logs, `.env*` variants, token JSON or cookie dumps; gitignore them first.
