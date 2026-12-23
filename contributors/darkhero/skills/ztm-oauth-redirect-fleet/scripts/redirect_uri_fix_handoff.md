# redirect_uri — console fix list

Source of truth: `redirect_uri_state.json` schema 2, probed 2026-08-12T16:55:54+0800.
1 site(s) need a console ADD across 1 OAuth client(s); 0 blocked site(s) cannot be fixed in the console.

Rule: in the **Authorised redirect URIs** section (NOT JavaScript origins), click **+ Add URI**, paste the line, Save. **Only add** — never edit or delete an existing line; several of these clients are shared with live sites.

Every `ADD` value below is derived from the service's declared `canonical_origin` in `inventory.json`, not from the URI the app currently emits. Where those differ the app's emit side must be flipped too, and the row says so.

Green — registered, origin matches, verified by this probe run: `ai-busker`, `ai-career`, `ai-darkhero`, `ai-eatery`, `ai-fracdigi`, `ai-jci-taipei`, `ai-search`, `ai-ut`, `ai-ziyaoastro`

No Google SSO by design (`expects_login: false`) — nothing to register: `ai-fleet-fly-hooks`, `ai-trader`

## ai-heartlink

- console: https://console.cloud.google.com/auth/clients/178918414586-n9us1mi03n3pavumtt1t2abham7an2fb.apps.googleusercontent.com?project=178918414586
- ADD: `https://ai-heartlink.kyloren.workers.dev/api/auth/callback`
  - ai-heartlink: registration=MISMATCH origin=MATCH
  - reason: registration_mismatch

## Verify

```bash
# probe_redirect_uri.py: retired 2026-12; no replacement command. Check each redirect URI with curl or the built-in browser.
```

Done when no URI returns `redirect_uri_mismatch`. Also check one deliberately unregistered URI, which must be rejected, to prove the check can tell them apart.
