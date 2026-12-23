---
name: web-ui-taste
description: >-
  F1S route for building or changing any fleet web UI (jci website, ziyaoastro, accountancy GAS app,
  portals, tray/console pages) so it does not look cheap and passes the Web Interface Guidelines: pick a
  design system (DESIGN.md), apply taste/art direction, turn a reference image into code, run the
  mechanical guideline lint, run the zero-token runtime probe, and verify with phone + desktop screenshots in the built-in browser. Use
  before claiming any frontend change done, when asked to "make it look better", review UI/UX or
  accessibility, or when a reference screenshot/design is given.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: low
parent_skill: ztm-webapp-verify
---

# web-ui-taste — 前端品味與規範（F1S）

來源：operator 2026-10-16 轉來的 kyloren IG reel DeicLoFhs5O（五個讓 Claude Code 做網頁不再廉價的工具）。
原始出處 2026-10-16 核對：Taste Skill = `Leonxlnx/taste-skill`（MIT）、Web Design Guidelines =
`vercel-labs/agent-skills` 的 `web-design-guidelines`（規則本體 `vercel-labs/web-interface-guidelines`，MIT）、
Awesome Design = `VoltAgent/awesome-design-md`（MIT，品牌設計系統的 DESIGN.md）、Image to Code = 模型視覺讀參考圖、
Playwright CLI = `microsoft/playwright-cli`（Apache-2.0）。F1S 只取做法，不常駐安裝任何一個。

## 五步（做 UI 時依序）

1. **設計系統**：專案已有設計 token／DESIGN.md 就照它。沒有才從 awesome-design-md 挑**一份**最接近的
   DESIGN.md（配色、字型、間距、按鈕），放進該 repo 既有的設計檔位置；不要在同一頁混兩套。
   沒有現成 DESIGN.md 可挑時，查本機 UI/UX Pro Max 資料表（MIT，pin 2de1134，零網路、不需程式）：
   `grep -i "<產品用語>" C:/ai_workspace/_harness/tools/ui-ux-pro-max/data/{products,ui-reasoning,colors}.csv`
   挑最接近的一列：`products` 給 style 與頁面結構、`ui-reasoning` 給氣氛與禁忌、`colors` 給整組色碼；
   再用該 style／氣氛字詞查 `styles.csv`、`typography.csv`、`landing.csv`、`motion.csv`。不 `npx ... init`、不全域安裝。
   **元件庫按介面類型挑，不按外觀挑**（repo 已有元件庫就沿用，不另引第二套）：數據後台要圖表＋統計卡同一套規範；
   微互動要點擊／切換回饋；無障礙要鍵盤導覽＋讀屏；整頁沒頭緒先看現成區塊模板再挑部分（IG @devaloop_leo Df7Dh01P5pa，庫名 ASR 不可信，自查）。
2. **品味／方向**：先寫三句 art direction（用途、氣氛、一個參考），再動手；避免預設灰底卡片＋藍按鈕的通用樣子。
   Taste Skill 的原則：明確層級、留白一致、只用一到兩個強調色、互動要有狀態。
   **動畫給數字，不給形容詞**（「更順」「更絲滑」交給模型只會更差；做法來自 transitions.dev，IG reel DfetS3zJH-I）：
   對話框 `scale(.96)→1` 加淡入，開 250ms／關 150ms；選單／popover `scale(.97)→1`，`transform-origin` 設在觸發元件那一側；
   toast `translateY(16px)→0` 加 `blur(2px)→0`；全站只用一條 easing 曲線，開比關慢；只動 transform／opacity／filter
   （仍禁 `transition: all`），全部包在 `prefers-reduced-motion: no-preference` 裡，reduce 時直接出現。
3. **參考圖轉程式**：使用者給截圖或設計圖時，先用視覺讀出版面區塊與尺寸，再寫程式；完成後對照同尺寸截圖。
   **新素材與既有素材並排驗證**：新增圖示、按鈕、卡片等會跟既有元件並存的素材時，從最接近的既有元件起手，
   完成後把幾個既有元件和新元件放在同一張圖（同一頁）上，放大 2–3 倍截圖，逐項比對尺寸、輪廓／線寬、圖層、
   顏色（只用既有強調色）；任何一項不一致就改到全過才停，結案附那張並排截圖（做法來自 kubai087/kubai-icons 的自檢：
   幾個既有圖示放在新圖示旁、整張 sheet 3× 渲染比對）。
   **醜的元素修不好就先不顯示**（反向學習自 ai_metadata 2026-11-18「去找任何美學系統來解決截圖內圈起來很醜的東西?
   如果找不到你就先不要顯示」）：使用者圈出的醜元素，先找既有設計系統／美學引擎修；找不到可用的就把該元素
   隱藏（不刪資料、不刪程式），結案寫明隱藏了什麼、要哪個系統才能重新顯示，不交付仍然醜的版本。
4. **機械規範檢查（0 token）**：
   ```bash
   C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe ui-lint <changed files or app dir> --summary
   ```
   規則是 Vercel Web Interface Guidelines 裡能從原始碼判定的部分（禁縮放、`transition: all`、拿掉 outline 沒補
   focus-visible、圖片沒 alt、div/span 當按鈕、表單欄位沒 label、純圖示按鈕沒 aria-label、擋貼上、動畫沒有
   reduced-motion；2026-11-16 加動效／觸控七條：`ease-in`、`motion-overshoot`、`transition-slow`（>500ms）、
   `hover-unguarded`、`viewport-height`、`tap-highlight-no-pressed`、`loading-label-swap`，見下節）。
   改動前後各跑一次，數字只能下降；新增的 finding 要修或寫明理由。其餘要判斷的規則
   （層級、文案、深色模式、i18n）依 `https://raw.githubusercontent.com/vercel-labs/web-interface-guidelines/main/command.md`
   逐條人工檢查，用 `file:line` 回報。
5. **截圖驗證（取代 Playwright CLI，不安裝）**：在 Claude 內建瀏覽器開頁面（專案資料夾內的本機檔案
   直接用 `navigate` 開檔案路徑；要走 http 才能跑的頁面用該 repo 的 `.claude/launch.json` 起站），`resize_window` 375×812 與桌面各截一次；
   `javascript_tool` 量 `document.documentElement.scrollWidth === innerWidth`（不可橫向捲動），並在頁面上查
   執行時才產生的欄位（JS 字串組出來的，lint 看不到）：
   `[...document.querySelectorAll('input,select,textarea')].filter(e=>e.type!=='hidden'&&!e.labels?.length&&!e.getAttribute('aria-label')&&!e.getAttribute('aria-labelledby')).length`
   必須是 0（2026-10-16 ziyaoastro 的聊天輸入框就是這樣抓到的）。
   GAS 前端用專案自帶的 `local-gas-mock.js` 預覽；測試帳號只用專案 mock 檔裡的值。

## Runtime probe (zero tokens)

宣稱完成前先跑（headless Chromium，手機 390x844 加桌面 1366x900，不寫檔、不呼叫模型）：

```bash
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_util.exe web-probe <local or deployed url> [--json]
```

- 回報 console 錯誤、pageerror、>=400 請求、TTFB／load、LCP、CLS、手機橫向溢位，每個網址加 viewport 一行 green／yellow／red。
- red 必須修完才能宣稱完成（exit 1）；yellow 要修或寫明理由。只打自己的站首頁（GET），不登入。
- 內建瀏覽器只留給探針判斷不了的事：視覺品味、互動、來回點擊。
- 絕不安裝或呼叫 chrome-devtools MCP（會開可見 Chrome 搶前景，約 26 個工具 schema 也會加重每個 context）；探針就是它的零 token 替代。

## 來回點擊驗證（反向學習自 ai_ziyaoastro 2026-10-29「來回按幾次不同功能就在那轉圈圈」）

站內換頁（Astro ClientRouter／View Transitions、任何 SPA router）只在第一次整頁載入執行一次頁面腳本：
沒有掛在 `astro:page-load`（或該 router 的 page-load 事件）上重新初始化的頁面，第二次進來載入資料的程式不會再跑，
畫面永遠停在「載入中…」，而 API 本身 249 ms 就回了 200。所以**轉圈圈先查前端生命週期，不要先怪後端**：
DevTools 看到 API 已回 200 但列表是 0 筆＝初始化沒再跑。規則：① 每頁的初始化不是綁 page-load 事件，就是對這頁
取消站內換頁改整頁載入（含瀏覽器上一頁）；② 寫一個測試掃所有頁面，「有 page-load handler」必須等於「允許站內換頁」，
新頁漏掉直接紅（`ai_ziyaoastro/tests/client_router_reload_guard_test.mjs`、`frontend/src/layouts/Base.astro`
的 `REINIT`，b806548）；③ 宣稱前端修好前，在正式站用內建瀏覽器做至少三條來回路徑（A→B→A、A→B→上一頁→上一頁、
A→C→A），每一站都要看到真資料，不是只截首頁；沒驗到的頁面要點名（synthesis 那輪就沒驗到）。
④ 線上資產幾分鐘內就會被同步成新版、量不出前後差時，用「線上頁 A/B 換資產」驗證：headless Playwright 開線上頁，
`page.route('**/<asset>.js*')` 分別 fulfill HEAD 版（`git show HEAD:path` 存到 scratchpad）和工作樹版，各量一個 DOM 指標。
route handler 只能用單參數 lambda；寫成兩個參數時 Playwright 會把 request 塞進第二個參數，goto 卡到逾時。
（ai_metadata 0ef6ba3c cluster_engine.js：canvas 3→1，頁面錯誤 0）

## 需要登入的本機版怎麼驗（ai_ziyaoastro 退場前挖出，2026-12-23）

只有第三方登入的站，本機建置也會全部導去 /login。做法：在**本機開發資料庫**建一個 `…@example.invalid` 的測試使用者與一筆 session，
把 session id 設成該分頁的 cookie，先確認 `/api/session/me` 回 200 再逐頁看；驗完把那筆 session 設成過期，不刪列。只准對本機資料庫做，
正式站與正式資料庫不准。先確認「現在實際服務的主機」是哪一台（打 `/api/version` 比對 commit），舊文件寫的主機可能早就停了。

## 讀取速度（反向學習自 jci_taipei jci-web-fast-read，源頭 fracdigi psyncClientCache）

資料多的後台頁一律「先畫、後驗、不清空」：① 先用 localStorage 裝置快取立刻畫面（帶版本 key 與 TTL）；
② 背景 `fetch(..., {cache:"no-store"})` 重新驗證；③ 合併時 API 回空也不把畫面清掉，等真資料到了再換。
API 端加 `Cache-Control: private, stale-while-revalidate=<秒>`。範例：`jci_taipei_website/lib/jci-inbox-cache.ts`。

## 未登入存取與限流探測（2026-11-16，文章 Lovable 資料庫外洩／API 限流）

有資料庫或 API 的站，宣稱完成前用 curl 不帶 cookie／token 打三件事，結果貼進回報：
① 每支資料 API 與管理頁未登入回 401／403（不是 200 加空陣列）；② 前端看得到的公開金鑰
（Supabase anon key、Firebase config）直接查敏感表要被拒或回 0 列，用唯讀 GET，不寫不刪；
③ 登入、寄驗證碼類 API 連打超過上限要回 429。只打自己的站（browser-login-handoff 第 0 步），
不壓測正式環境，次數只到剛好超過上限。

## fracdigi 補充（2026-12-16，來源 fracdigi psync）

- zh-TW 站出貨前掃 UI 原始碼的簡體專用字（範本 `nextjs-edge-static-shell/templates/verify-no-simplified-chinese.mjs`），有命中就擋。
- 版面密度、日期晶片、無彈窗等規則寫成 regex 斷言檔（`verify:*`），不靠截圖；表單與頁面用 `data-testid` 讓 Playwright 驗證。
- 多角色後台用「每角色真 session 走全路由」比對最低角色表，API 必須 401/403，頁面不得洩資料；詳見 `nextjs-edge-static-shell` 第 9 節。
- 頁面做成靜態殼、授權放 API，才不會每次換頁都喚醒大型 server Worker。

## 紅線

- 零彈窗：不准 alert/confirm/prompt/window.open（`zt-popup-gate.exe gate <repo>` 出貨前跑）。
- 不碰別人的正式環境（技能 browser-login-handoff 第 0 步）；部署走該 repo 的 ship 流程。
- 外部設計檔只取 MIT／Apache 授權的內容，並在檔頭註明來源。

## 2026-10-16 實測效果

- 全艦基線（`ui-guideline-lint --summary`）：ai_accountancy 127、ai_metadata 85、ai_ziyaoastro/frontend 50、
  ai_darkhero.html 34、jci_taipei_website 31、ai_nuwa 26、ai_hgame 24、ai_eatery 19、ai_demo 16、ai_heartlink 10、
  ai_theater 10。
- 內帳 App（`ai_accountancy/apps-script/Index.html`）套用第 4 步：53 → 0（連結 37 個 label、18 個 aria-label、
  3 個 alt、恢復縮放、加 reduced-motion）；無障礙樹裡欄位從無名稱變成「日期」「Email」「密碼」等。
- 第 5 步在 375px 截圖抓到 lint 抓不到的問題：標題「雨田國際」被擠成一字一行（改版前就有）；修正後不換行、
  無橫向捲動。已部署 GAS @v5（commit ff8ef10）。

## 2026-10-16 全艦清零（「Bring fleet frontends to zero UI-guideline findings」）

- lint 範圍只算出貨的 UI 原始碼：`fixtures`（擷取的第三方頁）、`_temp`、`.profiles`/`chrome-data`、`runtime`、`output`
  （產生的報告與圖庫）不算。產生器產出的頁面要改產生器（例：入口網頁改 `C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe portal gen`、
  lilith 頁改 `ai_metadata/person_page.py`），不只改產出檔。
- `hk_tool ui-lint --fix` 只做安全修正（連結 label、placeholder→aria-label、alt=""、恢復縮放、reduced-motion），
  其餘要人判斷；改完一定跑該 repo 的 tsc／build（2026-10-16 舊版 fixer 曾把 aria-label 寫進 JSX 的 `=>`，tsc 抓到，已修並加測試）。
- 結果（前→後）：ai_metadata 32→0、ai_ziyaoastro 50→0、jci_taipei_website 31→0、ai_accountancy 68→0、
  入口網頁 ai_darkhero.html／ai_master.html 68→0、ai_heartlink 10→0、ai_theater 10→0、ai_eatery 7→0、ai_demo 1→0。
  驗證：ziyaoastro astro build 12 頁、jci／heartlink tsc 0、ai_metadata pytest 73 passed、各頁 inline JS `node --check` 通過。

## 圖示與架構圖（2026-11-05）

- 公司形象站、行銷頁蓋好後的瀏覽器檢查：`node C:/ai_workspace/_harness/tools/taste-skill/scripts/consistency.mjs <本機檔或 127.0.0.1 網址> --page service`（TasteSkill 2.5.0，MIT；kinds：software、gaming、tech、product、service、place）。在 1440、1024、768、390 四種寬度逐條判 PASS／WARN／FAIL，CPU 跑（`--disable-gpu`），一次約 75 秒，至少給 2 核，單核 80 秒內跑不完（2026-11-05 實測）。
  - **只對本機建置跑，絕不對正式站跑**：它會自動填表並送出（`consistency.mjs:6371`）。輸出 `.taste*` 放暫存目錄，不留在 repo。
  - 規則假設一屏一區塊的形象站：管理介面、入口頁會大量 FAIL（portal 去掉 script 後 31 FAIL，多數是版型規則），這類頁面不適用。FAIL 要讀內容再判斷，不是全部都要修。
  - 只用檢查器，不跑 `npx skills add`。SkillSpector 掃描 150 秒逾時（held、未通過），所以留在 `_harness/tools`，不進 canon。
- 一組風格一致的動態圖示：`C:/ai_workspace/_harness/tools/kubai-icons/SKILL.md`，靜態 SVG 用 `node scripts/export.mjs --accent #hex --state rest --out <dir>`。授權：可商用產出，不可把內附圖示當圖示集散布，也不可散布修改過的 SKILL.md，所以工具本體不進 repo。
  - 小圓鈕不適用：jci_taipei #15 試 22px，細節糊掉，色彩圖形放在彩色鈕上對比只有 1.10–2.93（白色圖形 3.87–10.35），官網沒換。
  - 換圖示前先算 accent 對按鈕底色的 WCAG 對比，低於 3:1 就不必試；用 Playwright 截 Workers 站時，用 route abort
    掉含 `_rsc=` 的請求，免得又觸發 RSC 預取風暴（jci_taipei 2026-11-06，`_inbox/from_projects/jci_taipei/kubai-icons-trial-comparison.png`）。
- 架構圖、流程圖、時間軸：`C:/ai_workspace/_harness/tools/diagram-design/SKILL.md`，輸出單檔 HTML＋SVG，加 `--system-fonts` 就不連 Google Fonts；不存 `~/.diagram-design` profile。

## 八個設計 skill 取了什麼（2026-11-16，IG reel Dfyc6qTFFRK）

來源核對：Stageshow＝`benjitaylor/skills`（MIT，app icon 素材不在 MIT 內）、Impeccable＝`pbakaus/impeccable`（Apache-2.0）、
Dimensional Drawing＝`enesozturk/dimensional-drawing`（MIT）、Awwwards MCP＝`INSANE0777/Awwwards-mcp`（MIT，npm `awwwards-mcp`）、
Oil UI＝`oil-oil/oil-ui`（MIT）、Emil Kowalski＝`emilkowalski/skills`（MIT）、Taste Skill 已在上面、design.how＝`arla6ka/design.how`（MIT）。
照舊只取做法，不 `npx skills add`，不加 MCP。

- **機械化的（進 `hk_tool ui-lint`，三個來源都寫同一條才收）**：ease-in 不用在 UI 進出場（Emil：200ms ease-out 比 ease-in 覺得快）；
  cubic-bezier y 值出 0..1 會回彈；transition 超過 500ms（UI 300ms 內，modal／drawer 最多 500ms）；`:hover` 顯示東西要包
  `@media (hover: hover)`（觸控點一下會假 hover）；`height:100vh` 要有 dvh／svh 後備（手機瀏覽器列會蓋住底部，min-height 放行）；
  拿掉 tap highlight 就要有 `:active`／pressed 樣式；按鈕 pending 時不換字（`{saving ? "Saving…" : "Save"}`），字留著、加 spinner、設 `aria-busy`。
  首跑全艦 14 筆新 finding，全部是真例（jci 官網 ease-in／0.6s／label swap，ziyaoastro tarot hover，ai_metadata 100vh）。
- **判斷題（做 UI 時對照，不寫規則）**：Emil 的頻率表——一天用上百次的動作（快捷鍵、command palette）不動畫，
  常用的（hover、列表）減到最少，偶爾的（modal、drawer、toast）標準動畫，第一次／慶祝才給 delight；時長：按鈕回饋 100–160ms、
  tooltip 125–200ms、下拉 150–250ms、modal 200–500ms。Impeccable craft floor 的驗收：對比 4.5:1／大字 3:1、陰影要有偏移加柔邊、
  標題上方留白多於下方、內文 65–75ch、display 最大 6rem、只有一個 authored 動作、hover／disabled／loading／error／empty 五狀態齊、
  瀏覽器自帶的選取色／游標／捲軸／focus ring／表格數字也要套色；它的「預設不用」清單：同尺寸 icon＋標題＋文字卡片當版型、
  eyebrow 小標（禁）、01/02/03 編號、漸層文字、>1px 彩色左邊框、`4px 4px 0` 硬陰影、emoji 當圖示、系統粗體字當 display 字。
- **流程上取的**：Oil UI 的「先出三個方向並排比再收斂」放進第 2 步（方向沒定不動手），評審給截圖不給原始碼、不給上一輪分數；
  design.how 的「自己的工作不能叫 verified，只能叫 self-verified」、「修過兩次的毛病變成檢查規則或腳本，不是再寫一句」、
  「沒有腳本產出的數字不回報」——這三條就是 F1S ④⑤⑥ 的前端版，已由 PROOF 與本 lint 承擔。
- **不收的**：Stageshow（產品示範動畫、bento 展示）與 Dimensional Drawing（元件尺寸圖）是行銷素材工具，fleet 網頁不需要，
  ai_demo 做 jci 2027 行銷影片時再看 `references/verify.md`（framing→hierarchy→motion→polish 的逐幀驗收）；
  Awwwards MCP 要常駐 server＋Playwright 才有 `verify_build`（band map Dice 分數＋motion 指紋）；找參考網站用它的網頁版即可，
  不裝。Impeccable 的 hook／命令機制（`/polish`、`/audit`）只是把上面的清單變成 slash command，F1S 不另裝 plugin。
