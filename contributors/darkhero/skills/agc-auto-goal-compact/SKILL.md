---
name: agc-auto-goal-compact
description: >-
  AGC (auto-goal-compact): the goal vector survives every compaction. Per-seat
  uncompact_upper_limit with silent refresh of _registry/agc-compact/<agent>.md (never
  blocks a prompt), milestone PARK and the five goal-compact rules (absorbed from
  ztm-goal-compact-enforce on 2026-09-05), and the FAMES auto_goal_compact lane armed on
  every Claude hook (SessionStart, UserPromptSubmit, PreCompact, post-compaction pointer).
  Use at every session start, before broad surveys, when token burn is high, when resuming
  long work, or when auto-compact fires. Read the compact; never re-read the chat.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: zero
    required: true
    engine: C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_misc.exe agc-compact
    registry: _registry/agc-protocol.json
    absorbed: ztm-goal-compact-enforce (2026-09-05)
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# agc-auto-goal-compact — 自動目標壓縮（必讀；已併入 ztm-goal-compact-enforce）

> **AGC** = 自動層 + 手動 `hk_misc goal-compact park` + 平台 PreCompact，三層合一。
> **CITE:** `_registry/agc-protocol.json` · `_registry/fames-protocol.json#auto_goal_compact`（FAMES 1.32.0）· `_registry/goal-compact-protocol.md` · `_registry/goal-vector-protocol.json`
> 2026-09-05 起 `ztm-goal-compact-enforce` 的五規則、開 session / 收工命令與硬閘全部併入本 skill；舊名只留在 lexicon 的 legacy alias，canon 目錄已隔離到 `_delete/2026-09-05-skill-consolidation/`。

## 核心

長 session 時 **不要重讀 chat/transcript**。改讀本地工件（agent 自行 Read；hook 只注入 ≤420 字指標，不塞全文）：

```
_registry/agc-compact/<agent>.md                 # cold page：goal vector + PARK + stash/PFKT/SUBMIT 指標
_registry/agc-state/<agent>.json                 # 上次 refresh 的 reason/trigger + fames_goal_compact 結果
_registry/agc-compact/<agent>.orthogonal.md      # 被投影走的正交區塊；憑 receipt 的 sha256 可開
```

## 核心模型（目標向量 g）

**目標 = 特徵向量 g**（`hk_tool goal-field mint <agent>` → `_logs/<stamp>.goal.json`）

- 與 **g 對齊** 的 context 保留：五段落 spec、當前段 I/O 契約、stash 指標、PFKT pending、紅線、UNKNOWN/FORBIDDEN 終態
- 與 **g 正交** 的 chunk → 壓縮：手動蒸餾 ≤5 行進 `brain/stash.md`；AGC 投影則移到 orthogonal ledger，原位留一行 `- receipt:`
- `P_final = P_align × P_compact`，`P_compact = 1 - compact_orth_penalty`（goal-vector-protocol 既有定義）；方向錯誤的壓縮會降 `P_compact`

## 五規則（hook 強制提醒）

| # | 規則 | 引擎 |
|---|------|------|
| 1 | 里程碑 **PARK** | `hk_misc goal-compact park <agent> "<milestone>"` + `brain/stash.md` |
| 2 | 取用 **窄讀** | grep stash / compact → offset/limit |
| 3 | **禁止** 手打 `/compact` | 平台自動 compaction；Cursor `hooks/compaction-guard.ps1` 記錄，Claude `claude-agc-precompact-hook.py` 強制 refresh + 記帳 |
| 4 | **懶載入** | grep INDEX；CLI/engine 先於 browser |
| 5 | **下放** | 探索/機械 → subagent / Groq / engines |

`should_compact=true`（ctx_meter n_now≥n*）的執行者只有三個：hook 靜默刷新冷頁、里程碑 PARK、平台 autoCompactWindow（`apply_window_policy.py` 依 W* 寫入）；不會叫 operator 手打 /compact（規則 3＋禁止把機械活丟給 operator）。meter 一直超過 n* 時，該調的是 W*，不是送提醒給人。

## 三層

| 層 | 工具 | 時機 / trigger |
|----|------|----------------|
| AGC（自動、靜默） | `hk_misc agc-compact` + hooks | 超過 uncompact 上限、compact stale、ctx_meter EOQ（`agc_should_compact`） |
| PARK（手動里程碑） | `hk_misc goal-compact park` | 段末 / 收工（`milestone_park`） |
| Platform compact | Cursor preCompact / Claude PreCompact | 視窗滿（`platform_pre_compaction`）；事後 `context_window_compaction` |

**壓縮迴圈卡死（反向學習自 ai_metadata 2026-11-04「還是卡在context full」）**：執行中的程序只認它啟動時的壓縮門檻，舊程序的門檻（約 136K）低於壓縮後底量（約 125K）就會連續壓縮直到停住；改設定救不了它，只有新程序讀得到新門檻。`hk_live live thrash_due` 會把卡住的 transcript 通知主控座位：list_sessions 找 local_ id → archive_session → unarchive_session → send_message 帶剩下的步驟，之後讀回下一次壓縮的 preTokens（約 270K）才算疏通。

## 自適應上限（uncompact_upper_limit）

每 seat 有獨立上限 → `_registry/agc-agent-limits.json`（`agc-adapt-limits.py --write` 可調）：

| 代理 | 典型 ai_career (judgment) | 典型 ai_zonghe (mechanical) |
|------|---------------------------|----------------------------|
| turn | ≤16 | ≤8 |
| read+grep | ≤22 | ≤12 |

達上限 → **靜默 refresh compact 檔**；**絕不** prepend / block 使用者訊息。

## 何時觸發（hook 自動、非阻擋）

| 信號 | 說明 |
|------|------|
| turn / read+grep / shell | 超過該 seat 的 uncompact_upper_limit（proxy 計數） |
| ctx_meter EOQ | `n* = sqrt(2C/g)`；有 transcript 量測時優先於 proxy |
| compact stale | 超過 stale_seconds 且 session 成長 |
| sessionStart | 僅 mint/refresh + **短指標**（≤420 chars），非全文 |
| 冷卻 | 同一 session 300 s 內不重複 refresh（proxy 與 meter 路徑皆適用） |

**no_park 不觸發 beforeSubmitPrompt** — 里程碑用規則 1 手動 PARK。

## Claude hooks（FAMES auto_goal_compact lane，2026-09-05 武裝）

| Hook | 動作 | check_token | 收據 |
|------|------|-------------|------|
| SessionStart | mint/refresh；指標附在 session receipt 的 plan_text | `AGC-LANE-SESSION-START` | `_registry/fames-session/<seat>.json`（schema 5） |
| UserPromptSubmit | `agc-should-compact` 評估 → 需要時靜默 refresh | `AGC-LANE-TURN` | `_registry/fames-turn/<surface>/<session-sha>.json` |
| PreCompact | 強制 refresh（`platform_pre_compaction`）+ 記帳 compaction ledger | `AGC-LANE-PRECOMPACT` | `_registry/fames-precompact/<seat>.json` |
| SessionStart(source=compact) | 注入「CONTEXT WAS COMPACTED — 從 compact 檔與 brain/stash 續作」 | `AGC-LANE-POST-COMPACTION-POINTER` | 同 session receipt |

- 引擎：`_harness/runtime/fames_session_harness.py`（`auto_goal_compact` / `precompact_context` / `resolve_agc_seat`）；adapter：`C:/ai_workspace/_skill/engines/rust/target/deploy/f1s.exe post-tool`（SessionStart + UserPromptSubmit）、`_skill/engines/claude-agc-precompact-hook.py`（PreCompact；印 `{}`、永遠 exit 0、絕不阻擋 compaction）。
- Seat 解析：transcript slug → hook agent → seat 目錄名；解析不到 = UNKNOWN，不寫任何檔案。`fames_probe_mode` 探針只寫收據、不記帳。
- 狀態：`_registry/token-preflight/claude-hook-status.json`（key `agc`）、`_registry/token-preflight/claude-precompact-status.json`。
- Cursor 端：`cursor-agc-session-inject.py`（sessionStart）、`cursor-agc-auto-compact.py`（beforeSubmitPrompt）、`hooks/compaction-guard.ps1`（preCompact，只記錄）；`.cursor/hooks.json` 由 `hub sync-hooks` 產生，禁止手改。

## 開 session（0-token）

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe goal-field mint <agent>
python %AI_WORKSPACE%\_skill\engines\ztm-session-brief.py --agent <agent>
```

## 里程碑收工

```powershell
# 1) 蒸餾 bulky 輸入 → brain/stash.md（≤5 行/主題 + 指標）
# 2) PARK（經 agc_lib.write_compact 觸發 FAMES goal-compact，trigger=milestone_park）
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_misc.exe goal-compact park <agent> "<milestone>"
# 3) 若主題切換 → 新 chat + @HANDOFF / park 檔
```

## 同座位多對話收斂（「統一其他對話的待辦…關掉其他對話」）

operator 2026-10-15～10-21 在 ai_trader、ai_career、ai_darkhero、jci_taipei 五次手動下這個指令。照下面做，不再問：

1. 找：桌面版 `list_sessions`（同一 cwd／座位，含閒置與已封存）；其他 surface 看 `~/.claude/projects/<cwd-slug>/*.jsonl` 的修改時間。
2. 讀：每個對話只讀最後一則 wrap-up／回覆和它最後一個 operator 指令（`export_transcript` 或 transcript 尾端）。抽出未完成待辦、未驗證主張（當 UNKNOWN 重驗，不抄成「已完成」）、分支或未推的 commit、還在跑的背景工作。
3. 併：寫進本對話計畫，再 `hk_misc goal-compact park <seat> "merged <n> sessions"`，讓 AGC compact 帶著合併後的目標。
4. 關：只關已完成的對話（最後 wrap-up 沒有未完成／未驗證、改過的檔已 commit 且已推、無背景工作、不在等 operator 回答＝`session-consolidate.py plan` 不是 keep:*）；沒完成的留著不關（operator 2026-11-27「不要隨便關閉還沒完成的對話」），例外（operator 2026-12-12「主對話要把那個cwd其他對話的內容/狀態/下一步全部吸收後把其他封存」）：有具名主對話的 cwd，子對話的狀態與下一步已寫進主對話的 stash 且閒置滿一天，即可封存（`hub.exe tiers status` 標 可封存 者）。可 unarchive，不是刪除。
   背景工作接手（ai_metadata 2026-11-21，app 拒絕封存有背景工作的對話）：先分類。等待者（sleep／until 迴圈、Monitor、輪詢某檔或某程序）＝接續對話用同一個條件重建等待者並回報已收到，原對話再 TaskStop 自己的等待者後封存；實際工作（build、render、下載、測試）＝程序屬於啟動它的對話，新對話接不走，不准為了封存而停掉它，留到它結束；之後要長跑的工作改用脫離對話的 pythonw／CREATE_NO_WINDOW 程序把結果寫固定檔，接續對話只等那個檔。
5. 回報：一行列出併了哪些、關了哪些、留下哪些和原因。

## 命令（TR0）

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_misc.exe agc-compact --agent <seat> --json
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_misc.exe agc-compact --agent <seat> --force
python %AI_WORKSPACE%\_skill\engines\agc-adapt-limits.py --write --brief
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_scan.exe fleet-audit --write --brief
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe fames goal-compact --workspace %AI_WORKSPACE% --agent <seat> --trigger manual --json
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe fames validate-goal-compact --input %AI_WORKSPACE%\_registry\fames-evidence\agc-<seat>-latest.json --json
```

## 硬閘（Cursor hooks，由 `hub sync-hooks` 產生）

| 閘 | 擋什麼 |
|----|--------|
| `cursor-ztm-broad-gate.py` | 全艦/ai_workspace 盤點（**含 curator**）無 PFKT/probe |
| `cursor-pfkt-gate.py` | 複雜/平行無 fragment/wave |
| `hooks/compaction-guard.ps1` | PreCompact 記錄 + rules 刷新（Cursor；Claude 端改由 `claude-agc-precompact-hook.py`） |

## Token 預算紀律

- **禁止 mega-session**；一主題一 chat（2026-07-07 量測：7/7 已用 ~30% 月額）
- Curator 調度可 MTD；**盤點/掃描/寫 skill** 必 PFKT split 或 probe scope
- 機械活：`auth_check` · `ztm-task-router` · `git_smart` · `ship-queue`

## FAMES 治理（auto_goal_compact lane）

- SSOT：`_registry/fames-protocol.json` 的 `auto_goal_compact` 區段（FAMES 1.32.0）；不是第六個 phase，是餵 MTM 與 SEAL 的 lane。
- 引擎：`C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe fames goal-compact --workspace C:/ai_workspace --agent <seat> --trigger <trigger> --json`；`agc_lib.write_compact` 寫完 compact 後自動呼叫（best effort、隱藏視窗、30 秒逾時），結果存於 AGC state 的 `fames_goal_compact`。
- 投影規則：以 `## ` 標題分類；目標向量、PARK、stash、PFKT、SUBMIT、紅線、invariant、terminal state、artifact 路徑逐位元組保留；compaction 紀錄、session 訊號、raw tool output、探索性讀取、被取代草稿、閒聊、已完成段落逐字稿移到 `_registry/agc-compact/<seat>.orthogonal.md`，原位留一行 `- receipt:`。含 `RL-*` 或 `UNKNOWN`/`FORBIDDEN` 的區塊一律保留（RED_LINE_PRECEDENCE）。
- 驗證：`validate-goal-compact --input _registry/fames-evidence/agc-<seat>-latest.json --json`；goal hash 前後必須相等、authority 只能縮、紅線逐位元組相同、fabricated 行數為 0、quota 為 0；任一不符即 UNKNOWN 且不寫任何檔案。
- 已武裝：Claude 四個 hook（上表）。`~/.claude/settings.json` 於 2026-09-05 依 operator「升級 AGC 並與 FAMES 整套 skill/harness 結合」指示修改（PreCompact adapter 15 s；SessionStart timeout 10→20 s；備份 `settings.json.bak-20260905T174226`）。
- 未武裝：不新增 HubClock rider。
- Cases（`hub fames self-check --workspace %AI_WORKSPACE% --json`）：`C-GOALCOMPACT-*` 釘 validator；`C-AGC-LANE-BACKED` 要求 `_registry/agc-protocol.json` 每個 `hooks.claude.*.armed=true` 的 check_token 都存在於 harness 原始碼；`C-AGC-PRECOMPACT-ADAPTER`、`C-AGC-SESSION-ARMED`、`C-AGC-COMPACT-GOAL-HASH` 釘 adapter 存在、收據武裝旗標、每 seat 最新 evidence 的 `goal_hash_matches`。

## 驗證

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_scan.exe token-waste-scan --agent <seat> --brief
python %AI_WORKSPACE%\_harness\tests\test_fames_session_harness.py
```

`no_park` / `tool_read_loop` 事件應下降；compact ≤2400 chars；每 seat 最新 `agc-<seat>-latest.json` 的 `goal_hash_matches` 必為 true。

## 外部對齊

- Claude Code / Anthropic compaction API — platform 端 lossy summarize；AGC 先在本地做 0-token 目標對齊投影
- MemGPT — main vs external context paging（AGC compact = cold page）
- Cursor Composer self-summarization — model 端；AGC = fleet 端 0-token 前置

詳見 `_registry/agc-protocol.json` → `external_alignment`。

## 相關

- `mtm-mto-first` — 禁 TRN Read 迴圈；MTO prework / router
- `fames`（auto_goal_compact lane）— goal-compact 引擎與 validate-goal-compact 驗證器
- `aex-agent-evolution` — parent；`hk_comp ladder show`
- `ztm-web-auth-ops` — 瀏覽器登入階梯
- `_skill/technique_output/50-techniques/goal-compact-distillation.md` — 理論
- `_skill/technique_output/50-techniques/distill-not-compact-segmented-execution.md` — spec 錨定壓縮
