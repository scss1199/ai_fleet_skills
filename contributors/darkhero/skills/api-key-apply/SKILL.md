---
name: api-key-apply
description: Audit, acquire, validate, rotate, and recover API keys without exposing values. Use for API-key inventory, free-tier onboarding, invalid or expired credentials, quota/account/integration failures, api-matrix repair, names-only fleet publication, or the HubClock key recovery rider.
---

# API Key Apply and Recovery

Treat the local credential store as data to verify, never as proof by itself.

## Boundaries

- Keep values only in _secrets/api-matrix.json, _secrets/vault.json, or a provider CLI store.
- Never put a key in chat, argv, git, _registry, logs, or generated reports. Checked by PROOF `secret_ask` and `tests/test_deepgram_provider_secret.py::test_receipt_never_contains_value`.
- Accept values only through hk_keys token-onboard ingest or hk_util key-onboard --key-stdin.
- Never claim automatic key creation unless a provider-specific mint adapter, management credential, (PROOF `automated` class)
  explicit local policy, candidate validation, atomic consumer update, and rollback are all proven.
- Synchronize names and status only. Each of darkhero, scar3, and altos keeps its own values locally. Receipt shape: `tests/test_deepgram_provider_secret.py`.

## Audit before action

Run read-only commands first:

\`\`\`powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe key-health summary
python %AI_WORKSPACE%\_skill\engines\api-matrix-report.py --gaps
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe api-registry sync
C:\ai_workspace\ai_darkhero\rust\target\deploy\hj_light.exe key-pool status
\`\`\`

hk_keys api-registry sync is preview-only. hk_keys key-health with no subcommand prints help and exits;
--help cannot probe or write.

## Classify the failure

| Signal | Correct response | Do not do |
|---|---|---|
| invalid, expired, compromised | rotate the key | keep retrying the rejected value |
| quota0 | wait for reset or switch provider/account | mint another key in the same quota pool |
| restricted | repair the account or organization | churn keys in the same restricted org |
| http400, http404 | repair endpoint, model, or payload | call it a dead key |
| untested or stale evidence | run a bounded probe | claim it is currently callable |
| tombstone / local Ollama | retain the intentional record | send it to a key console |

Stored status=ok without a recent health.evidence=inference record is last-known state, not proof
that a completion ran today. Credential-only checks prove authentication, not inference.

## Acquire safely

\`\`\`powershell
python %AI_WORKSPACE%\_skill\engines\free_api_hunter.py --gaps
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe token-onboard request <provider>
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe token-onboard ingest
\`\`\`

For a direct matrix key:

\`\`\`powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_util.exe key-onboard <provider> --key-stdin
\`\`\`

The operator performs provider-side signup or consent. The engine performs storage and validation.

## Provider-only production keys

Production keys classified as `KEEP_PROVIDER_ONLY` must never pass through the matrix or a dotenv
file. A provider-specific adapter may hold the newly minted value in process memory long enough to
run a live probe and feed the deployment provider's secure stdin. It must use create-before-delete,
revoke an uninstalled candidate, and persist only a names-only receipt.

For a JCI Deepgram Worker binding:

```powershell
python %AI_WORKSPACE%\_skill\fleet-skills\api-key-apply\scripts\deepgram-provider-secret.py `
  --worker ai-jci-taipei `
  --cwd %AI_WORKSPACE%\jci_taipei\jci_taipei_website
```

Add `--rotate` only after the existing names-only receipt is present. The adapter refuses to claim
success unless a newly minted `member` key passes a real `whisper-medium` ASR request and Wrangler
accepts the value on stdin. Existing Deepgram credentials without `keys:write` are a permission
block, not a reason to copy a dev key into production.

When the management adapter lacks `keys:write`, invoke `ztm-web-auth-ops` with required
capabilities `authenticated_session`, `interactive_navigation`, `dom_interaction`, one safe secret
egress capability, and `provider_state_readback`. Any measured host adapter may satisfy the request.
If none does, report `HANDOFF / NO_CAPABLE_ADAPTER` with the missing capabilities; never require a
named AI platform.

Google Cloud has an additional trap: `gcloud services api-keys create` may print the complete key
inside its operation result even when a restrictive `--format` is requested. Capture that result
inside a value-safe adapter or process pipeline; never let the create command write directly to an
agent-visible terminal. Treat any such output as compromise and rotate immediately.

## Validate and publish

Read-only probe:

\`\`\`powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe key-health probe --provider <provider>
\`\`\`

Persist a bounded result only after reviewing the target:

\`\`\`powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe key-health probe --provider <provider> --write
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe api-registry sync --apply
\`\`\`

Only the authority seat publishes the fleet catalog:

\`\`\`powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe api-registry sync --publish
\`\`\`

--publish writes the authority seat file and catalog. Without --apply or --publish, sync writes
nothing.

## Background recovery

The single background owner is HubClock rider keypool-tick:

\`\`\`powershell
C:\Python312\C:\ai_workspace\ai_darkhero\rust\target\deploy\hj_light.exe key-pool run --stale-hours 168 --max-probes 8
\`\`\`

The tick performs:

1. bounded stale-only probes;
2. failure classification;
3. automatic recovery only where retry is valid;
4. a names-only queue under _registry/api-key-recovery/<seat>.json;
5. names-only publication when public state changed.

It never ingests onboard-inbox.txt, rewrites model rosters, discovers providers, or mints keys as an
unrelated side effect. NEEDS_KEY_ROTATION and NEEDS_FIRST_KEY remain explicit operator actions until
a provider adapter and local policy are armed.

## 接外部 API 前（f1s-reverse-learning，各座位實際踩過）

- 先查全艦 API 目錄：`C:\ai_workspace\ai_darkhero\rust\target\deploy\hj_daily.exe harvest api <service>`（誰已經接過、用哪些變數名、
  程式出處），重用既有 adapter，不重寫。
- 先讀並實作供應商的流量與次數限制（含「超量回空值」「暫停 IP／帳號」條款）再上線；多個行程共用同一帳號時配額共用
  （ai_trader shioaji-broker-limits）。
- 有 token pool／共用 slot 的 SDK：接手的 slot 會帶著別人的到期時間；健康檢查要看實際資料新鮮度，不能只看服務有回應
  （ai_trader shioaji-pooled-token-24h-expiry）。
- 支援 `client_credentials` 的 API（例：LINE Messaging）用程式重發 access token，加身分讀回閘（新 token 查到的帳號
  必須等於預期）再寫入，不進 console（jci_taipei line-token-reissue）。

## References

- references/api-matrix-schema.md — matrix schema and evidence fields.
- references/current-inventory.md — dated snapshot; always rerun the audit commands.
