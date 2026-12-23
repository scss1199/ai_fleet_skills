---
name: sso-browser-session
description: Hub-standard browser SSO — persistent Edge profile (gov iSSO), social cookie capture, or CDP attach. Use when a project needs logged-in Playwright against tpbusker, Instagram, LINE console, etc.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: browser-profiles under _secrets (never git)
    scheduler: on-demand + HubClock jobs call check/seed
    token_budget: zero
    engine: retired 2026-12 (no replacement command)
    registry: _registry/sso-realms.json
---

# sso-browser-session — 模組化瀏覽器 SSO（全 hub 共用）

> **父 skill（必讀）**：`ztm-web-auth-ops` — 任何網頁登入前先跑 `hk_tool auth-check check`。

**CITE:** `auth-strategies-for-browsers.md` · `pywebview-login-flow.md` · `chrome-dpapi-cookies-2025.md`

## 一句話

| 場景 | 用什麼 | 瀏覽器 | Profile 放哪 |
|------|--------|--------|--------------|
| **政府 iSSO**（tpbusker、id.taipei） | **persistent** Strategy D | **Microsoft Edge** (`channel=msedge`) | `_secrets/browser-profiles/gov.isso.tpbusker/` |
| **社群爬蟲**（IG/X/FB） | **cookie_jar** → `ai_metadata.exe login <platform>` | Chromium（Playwright 內建） | `_secrets/social/<platform>/cookies.txt` |
| **Google OAuth 後台**（LINE Console、GCP） | **cdp** Strategy E | **Chrome Profile 3**（scss1199） | `_secrets/jci_taipei/.browser_session` 或 `:9222` |

**禁止：** 讀取 operator 日常 Edge/Chrome User Data（Win11 DPAPI + profile lock）。  
**禁止：** 未確認 session 就背景彈登入窗（見 `no-proactive-auth-popups.md`）。

---

## ai_busker（tpbusker）— 推薦方案

### 瀏覽器

**Microsoft Edge** — operator 已用 Edge 登入；Playwright `channel="msedge"` 與 WebView2 / 政府站相容性最佳。

### Profile

**專用 automation profile**（不是 `%LOCALAPPDATA%\Microsoft\Edge\User Data`）：

```text
%AI_WORKSPACE%\_secrets\browser-profiles\gov.isso.tpbusker\
```

- 第一次 `seed` 時 headful 完成 iSSO（台北通 / 手機電信 / 憑證）
- 之後 HubClock / `lottery_run.py` headless 重用同一 profile 的 httpOnly cookie
- session 過期 → **notify → operator 再 seed**（不 silent 彈窗）

### Realm SSOT

`_registry/sso-realms.json` → `gov.isso.tpbusker`

### 指令

SSO 瀏覽器引擎（`sso_browser.py` 的 seed／check／with）已退役（2026-12），沒有替代指令。首次登入與確認 session 由人在該 realm 的 Edge persistent profile 手動做。


---


## 與其他 seat 對齊

| Seat | 現狀 | 統一後 |
|------|------|--------|
| **ai_busker** | tpbusker iSSO | `gov.isso.tpbusker` persistent **Edge** |
| **ai_metadata** | `C:\ai_workspace\ai_metadata\rust\target\deploy\ai_metadata.exe login <platform>` | registry `social.*` → delegate，不 rewrite |
| **jci_taipei** | `chrome_ctx.py` CDP :9222 + Profile 3 | registry `jci.line.console`；長期可遷到 `browser-profiles/` |
| **ai_demo** | auth-once storageState | 新 SPA 仍可用 persistent profile；storageState 匯出為 P2 |

---

## 新增 realm（任何 project）

1. 編輯 `_registry/sso-realms.json`（PR / SUBMIT）
2. `mode`: `persistent` | `cookie_jar` | `cdp`
3. `validate.logged_in_url_contains` / `logged_out_url_contains` — **必填**（防 guest session 假陽性）
   - 比對只看 **host + path**（`_url_key()` 丟掉 query／fragment）。登入頁的
     `?continue=` / `redirect_uri=` / `next=` / `ReturnUrl=` 一定帶著目的地網址，
     用整條 URL 做子字串比對會在登入頁**自我滿足**（2026-08-08 實際發生，見
     `references/known-failures.md#1`）。
   - `logged_out_url_contains` 要寫 IdP 的 host＋path（`accounts.google.com/`、
     `/signin/identifier`、`/ServiceLogin`），不要只寫產品名。
   - pattern 內**不可**含 `?` `&` `=`：query 已被丟掉，這種 pattern 永遠不會 match，
     要手動核對。
   - 若某 realm 登入前後**只差 query**（URL 分不出來），改用 DOM 訊號：
     `validate.logged_in_selector` / `logged_out_selector`。DOM 只會**收斂** URL 判定
     （`ok = url_ok and dom_ok`），不會把 URL 的 no 變成 yes。
4. 自動回歸與 lint（`sso_browser.py selftest`）已退役（2026-12），沒有替代指令；改 `validate` 區塊時手動對登入頁網址核對
5. 在瀏覽器實際登入一次確認

6. SUBMIT `_inbox/from_projects/<project>/sso-realm-<name>.md`

> `seeded: true` **不代表有 session**；權威是實際開頁確認仍在登入狀態。

---

## Playwright 安裝（一次性）

```powershell
pip install playwright
playwright install msedge
```

---

## 決策樹（精簡）

```mermaid
flowchart TD
  A[需要登入的網站] --> B{Auth 型態?}
  B -->|政府 iSSO / httpOnly session| C[persistent + msedge]
  B -->|社群 cookie 給 gallery-dl/yt-dlp| D[ai_metadata.exe login cookie_jar]
  B -->|Google OAuth 後台已開 Chrome| E[cdp :9222]
  C --> F[_secrets/browser-profiles/ realm]
  D --> G[_secrets/social/]
  E --> H[project chrome_ctx]
```

---

## 相關 KB（curator 已收錄）

- `50-techniques/auth-strategies-for-browsers.md` — Strategy A–E
- `50-techniques/pywebview-login-flow.md` — WebView2 fallback
- `70-pitfalls/chrome-dpapi-cookies-2025.md` — 為何不能 export Chrome cookie

**Index 待 curator 加一行：** `sso-browser-session` → 本 skill

## 2026-12-16 addendum: gov iSSO lessons reverse-learned from ai_busker (seat retired)

- **The iSSO session cookie is session-scoped**: it dies with the browser tab/process (an OOM-killed tab = logged out).
  Every fresh login via 手機電信驗證 costs one new SMS OTP, so design runs as "gate -> notify -> human confirm ->
  login (OTP relay) -> act", never as silent unattended cron. See skills `human-gated-batch-run` and `otp-relay-handoff`.
- **Hard block diagnosis before blaming automation**: if every slot reads "no permission" (無使用權限), check the
  member account page for an expired performer/licence certificate first; renewal windows are often limited
  (e.g. only within the last month before expiry) and must be done offline.
- **Portal facts worth reusing**: one applicant may hold only one venue per time slot; the legacy `?pl=<id>` ids map
  to the new SPA `venue-detail?placeRid=<id>`; district filters use `search-venues?zonedtRid=<n>`.
- Do not store the operator's name or certificate numbers in git; keep them only in a local, gitignored
  `preferences.json`.
