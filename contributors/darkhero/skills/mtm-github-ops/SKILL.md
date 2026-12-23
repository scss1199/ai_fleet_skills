---
name: mtm-github-ops
description: >-
  MTM-first GitHub/repo operations: architecture snapshot, structural cross-seat diff,
  bounded source inventory and syntax checks — TR0 engines, cold reports. Use before exploring
  repos, comparing fleet seats, or pre-ship verification. Pairs with ztm-git-ship + git-token-guard.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: zero
    required: false
    engine: retired 2026-12 (no replacement command)
    registry: _registry/mtm-protocol.json
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# mtm-github-ops — MTM GitHub 機械先行

> **對齊 fracdigi**：`git-token-guard.ps1` 阻擋 raw `git diff`/`gh --log`；本 skill 用 **結構指紋** 取代全文 diff。  
> **ship 慣例**：`git_smart.exe commit-push` + `ship-queue.exe`（見 `ztm-git-ship`）。  
> **CITE:** `_registry/mtm-protocol.json` · `fracdigi mfoMeta.ts`

## 何時用（強制於 TRN 前）

- 探索陌生 repo / 跨 seat 比較架構
- 進 ship 前快速靜態檢查（syntax / scripts / lockfile drift）
- Curator 全艦 GitHub 健康掃描
- **禁止**：未跑本 skill 就 `Read` 整個 repo / `@codebase` / raw `git diff`（`hk_audit audit` usage.big_result）

## MTO 工作流（arch → static → diff）

### 0 CONSUME

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe prework "github repo diff architecture" --agent <seat>
```

### 1 架構快照 — TR0

架構指紋引擎（`mtm-github-arch.py`）已退役（2026-12），沒有替代指令。手動看 top dirs、manifests、entry points、`git status`／branch。

### 2 Source inventory and syntax

Use `rg --files` for the inventory and the project's own build (`cargo check`, `npm run build`) for syntax.

### 3 結構 diff — 僅需要時

結構 diff 與全艦掃描引擎（`mtm-github-diff.py`、`mtm-github-fleet-scan.py`）已退役（2026-12），沒有替代指令。
比**目錄 + manifest + lockfile hash**，非全文；檔案差異用 bounded `git diff --stat --no-index`（符合 git-token-guard）。

## Token 規則

| 禁止 (TRN) | 改用 (TR0/TR1) |
|------------|----------------|
| 整 repo Read | `rg --files` 清單 + 窄讀 |
| raw `git diff` | `git diff --stat` |
| `gh run view --log` | `--log-failed \| head` |
| 逐檔探索 entry | project-matrix `entry` |

## fracdigi 對齊

| 項目 | 慣例 |
|------|------|
| PRIMARY deploy | `fracdigi/GitHub/new.messages.fracdigi.com`（psync） |
| READ-ONLY refs | `insights.fracdigi.com`, `messages.fracdigi.com` |
| meetings | `fracdigi/meetings` — Python pipeline，無 gh push |
| ship | `ship.bat` = `git_smart` + `vercel --prod` |
| token guard | hooks `git-token-guard.ps1` — 與本 skill 互補 |

project-matrix `components` 列出各 repo 位置。

## 配對 skill

| 情境 | skill |
|------|-------|
| commit/push | `ztm-git-ship` |
| 任務開始 | `mtm-mto-first` |
| 宣稱 done | `ztm-verify-before-done` |
| fracdigi deploy | `ztm-fracdigi-psync` |
| 全艦 token 審計 | `mtm-fleet-audit --brief` |

## gh CLI

```powershell
gh auth status   # schema only — 引擎不印 token
```

無 gh 時用本地 git + manifest 推斷。
