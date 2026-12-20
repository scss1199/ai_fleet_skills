---
name: line-oa-ingest
description: Inspect and filter LINE Official Account inbound webhook events that were already persisted to a Google Drive inbox, distinguish saved group or 1:1 events from unavailable LINE chat history, verify the configured bot identity without exposing credentials, and route captured social URLs through the shared zero-model-token acquisition engine. Use for LINE OA inbox audits, group or direct-message retrieval, webhook-storage checks, saved-event exports, and LINE-to-social-content ingestion.
---

# LINE OA Ingest

Treat LINE Messaging API webhooks as the acquisition surface. Do not claim that
LINE exposes an endpoint for arbitrary chat-history retrieval.

## Inspect saved events

Run a metadata-only probe first. It prints counts and group names but no message
text, sender name, LINE ID, group ID, or credential:

```powershell
python scripts/inspect_line_inbox.py --env C:\path\to\line\.env --probe-bot
```

Scan the manifest for one exact group and include only the content needed by the
request:

```powershell
python scripts/inspect_line_inbox.py --env C:\path\to\line\.env --group-name "Group name" --include-text --include-urls --limit 50
```

Add `--scan-raw` to inspect saved raw event files beyond the manifest's newest
200 rows. This is a Drive archive scan, not a LINE history pull. Bound it with
`--max-files` and an exact group filter.

Use `--source-type user` to count saved 1:1 inbound events. Keep text off unless
the user explicitly requested those private messages. Use `--out` for a local
JSON evidence artifact; the script never writes to Drive or LINE.

## Interpret the result

Read [references/line-api-boundaries.md](references/line-api-boundaries.md)
before making access or completeness claims.

- A passing bot probe proves that the configured access token identifies a LINE
  OA. It does not prove that historical messages are queryable.
- A saved `source_type=group` or `source_type=user` row proves that the webhook
  received and retained an inbound event.
- An empty result proves only that the inspected manifest/archive lacks a match. (PROOF `read` class)
  It does not prove that the conversation never existed.
- Do not call the saved inbox a complete two-way transcript unless outbound OA
  messages are independently persisted and verified.
- Group member user IDs are 403 at this OA account level (jci_taipei probe
  2026-10-22): only the member count and the profiles of people who spoke in a
  saved event are obtainable. When a task says "add everyone in group X", say
  this at intake, before any work, and offer speakers + count.
- Ad-hoc Drive queries on the webhook archive filter by `createdTime`;
  `modifiedTime` missed events in the jci_taipei 2026-10-24 capture. Saved image
  events carry `file_size=0`: the bytes are not in Drive and must be fetched by
  `message_id` through the LINE message-content API (jci_taipei
  `_line/line_api.py download_message_content`).

## Acquire linked social content

For the installed kyloren autonomous reader, use the existing seat's
`C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_hubcur.exe knowledge-intake status` and `line/knowledge_search.py` before rescanning
Drive. Operational details are in `line/KYLOREN-ZT-KNOWLEDGE.md`. Read back the
finished worker and artifact identities; a spawned process or corpus statistics
is not absorption. Keep unprocessed attachments, failed sources and upstream
unsend delivery unresolved until observed.

Use the canonical FAMES `validate-knowledge` gate documented in
`fames/references/knowledge-evidence.md` for a retained full-text/digest receipt.
Acquisition verification is separate from source truth and canon promotion.
Novelty must use retained source-event/arrival identity, never artifact mtime.
The shared reader must recheck full/digest/provenance hashes, report unknown
arrival and excluded candidates, and expose coverage limits. Batch acquisition
locally, then pass one bounded packet to judgment. Token-saving claims use the
shared FAMES whole-task efficiency validator, including parent/child/retry use.
When zero remote API use is required, use the local reader's fixed acquisition
route and count cached local ASR separately; the free-provider route below does
not establish zero remote API calls.

Extract URLs deterministically with `--include-urls`, then pass each approved URL
to the shared engine:

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_media.exe distill-url "https://example.com/item" --json
```

For public Instagram posts/reels or Threads share links, use the deterministic
headless public-page extractor before using an authenticated browser:

```powershell
node scripts/fetch_public_social.mjs "https://www.instagram.com/p/SHORTCODE/" --include-text
```

Instagram is normalized to its public `/embed/captioned/` page. Threads redirects
are followed to the canonical post. The script reuses an installed Playwright
package and an installed browser; it does not use a session profile. `unfetchable`
is a terminal evidence state; never reconstruct missing body text from a title or
thumbnail.

The acquisition route uses platform/free providers and the hub free model pool,
so it consumes no paid model API tokens. External free-provider quotas and
the current agent's reasoning tokens are separate and must not be described as
zero total compute.

## Safety contract

- Never print access tokens, refresh tokens, client secrets, channel secrets, (PROOF `secret_ask`)
  reply tokens, user IDs, or group IDs.
- Verify webhook signatures before accepting new events.
- Prefer exact group filters and bounded raw scans.
- Respect unsend events; if the ingestion service does not delete unsent content,
  report that privacy residual rather than presenting the archive as canonical.
- Treat OAuth and LINE requests as read-only. Do not change webhook settings,
  send messages, or write to Drive in this workflow.

## Validate

```powershell
python -m unittest discover -s scripts -p "test_*.py"
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe skill-sync verify
```

Note (2026-08-13): `hub skill-sync verify` replaced the skill-creator front-matter validator that
lived in the Codex user profile, which operator instruction removed from this machine (quarantined copy:
`_delete/2026-08-13-codex-purge/userprofile/.codex/skills/.system/skill-creator/scripts/quick_validate.py`).
The sync verify checks that this skill still resolves on every surface, which is the part that can break.

## IG / Threads：主要傳文章的通道（operator 2026-11-02）

操作者從 scss1199 轉傳到 sssc1219（顯示名 seth1199），帳號固定。第三個 root `ai_darkhero/_registry/kyloren-knowledge-social/`，由 `C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_hubcur.exe social-read` 的 `DmSource` 讀 IG 與 Threads 私訊，走與 LINE 相同的 Queue、讀取、卡片與 article_relay；curate-tick 每 10 分鐘一次，沒有新 rider。
- 只收設定中 owner 傳的訊息；其他人的對話不解析、不存。唯讀，不送訊息。
- 任何通道來的 Instagram 連結都用登入 session 讀（說明文字＋圖上文字 OCR＋語音），Threads 公開頁被擋時用登入瀏覽器讀；其他網站維持公開、不帶 cookie。
- 瀏覽器一律在 `python.exe` + CREATE_NO_WINDOW 的子程序裡跑，`--disable-gpu`；不要在 pythonw 下直接啟動 Playwright（node driver 會閃 console）。（閃窗探針：`hj_guard`）
- 主題分流：`article_relay.social_seat` 把量化／交易內容交 ai_trader，其他交 ai_darkhero。
- session 失效時看 ledger meta 的 `source_error`、`channel_errors`；更新 cookie 走 ai_metadata 的 `cm cookies-import`。

## Drive kyloren_inbox 丟檔：依子資料夾分座位（operator 2026-12-06）

操作者從手機丟進 Drive `kyloren_inbox` 的檔案由 `C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_hubcur.exe kyloren-drop-absorb` 收（curate-tick 每 15 分，0 模型呼叫）：

- 放根目錄＝給 ai_darkhero 當 knowledge（轉文字、存 `drop/`、逐字稿回 kyloren_outbox）。
- 放 `kyloren_inbox/<座位名>/…`＝只複製到 `<座位>/_inbox/from_kyloren/<子路徑>`：不進 knowledge、不自動轉文字、不上傳；用途由該座位決定，更深一層資料夾只是標籤。該資料夾自帶 `.gitignore`，不會被自動 commit／push。
- 第一層不是座位資料夾＝退回 ai_darkhero，ledger 該列帶 `flag`。
- 座位要看自己收到什麼：列 `<座位>/_inbox/from_kyloren/`；分流紀錄在 `ai_darkhero/_registry/kyloren-knowledge/drop/ledger.jsonl`（`seat` 欄）。
