---
name: mtm-everything-find
description: >-
  Machine-wide file locate via bundled voidtools Everything (es.exe) plus a non-file
  surface scan — firewall rules, accounts, services, tasks, Run keys, Appx, npm scopes.
  Everything indexes the FILESYSTEM ONLY, so a vendor/remnant audit must run BOTH halves.
  Use when locating any file on this machine, auditing leftovers of an uninstalled tool,
  or answering "I already scanned with everything.exe, is it really clean?".
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: zero
    required: false
    engine: C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_tool.exe everything-find
    companion_engine: _skill/engines/mtm-system-remnant.py
    registry: _registry/mtm-audit/
    seat: ai_darkhero
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# mtm-everything-find

> **One-liner:** `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe everything-find name "<query>" -n 50`
> **殘留稽核（兩半都要跑）:** file 半 = `hk_tool everything-find` · 非 file 半 = `mtm-system-remnant.py scan <keyword>`

## 何時用（強制）

- 要在整台機器找檔案 / 副檔名 / 目錄 → **先用本技能，禁止 Grep 全盤掃**（TRN token 黑洞）（`hk_util everything-bg`）
- 卸載某工具後要證明「清乾淨了」→ 必須跑**兩半**，只跑 Everything 不算證據（`hk_tool everything-find claude-audit`）
- 有人（含 operator）說「我用 everything.exe 掃過了，乾淨」→ 那句話只覆蓋檔案系統，見下方紅線
- 找 hub 內檔案 → 一樣用本技能（`-path C:\ai_workspace` 收窄）

## TR0 開局

```powershell
cd C:\ai_workspace\ai_darkhero
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe prework "everything file find" --agent ai_darkhero
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe task-router "find file everything"
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe everything-find doctor
```

`doctor` 綠燈 = `Everything.exe` + `es.exe` + tray process 都在。紅燈就別掃，先修索引。

## 前景 / 背景分離（operator 2026-10-20）

- **前景** = operator 自己用的 Everything（原廠設計：設定 `%APPDATA%\Everything`、資料庫 `%LOCALAPPDATA%\Everything`）。agent **不查、不關、不改**它。
- **背景** = F1S 專用具名實例 `claude`：`es.exe -instance claude`，設定與資料庫在 `%LOCALAPPDATA%\Everything-claude`，無托盤、低優先權，經 `service_pipe_name=\\.\PIPE\Everything Service` 共用已安裝的服務（不需提權）。
- 所有 agent 搜尋都經 `hk_tool find::_everything_paths`，自動走背景實例；F1S SessionStart 鉤子會隱藏預熱它。
- 管理：`C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_util.exe everything-bg status|ensure|stop`（status 的 `cpus` 必須是全核，被綁單核會餓死）。
- 自己寫腳本直接叫 es.exe 時一律帶 `-instance claude`，不准打前景實例。（`hk_util everything-bg` 固定該實例）

## 一鍵管線（優選）

```powershell
# file 半：Everything query syntax（ext: / folder: / path: 都吃）
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe everything-find name "ext:py verify" -n 50
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe everything-find name "folder:codex_" --write

# 非 file 半：12 個 Everything 看不到的表面
python %AI_WORKSPACE%\_skill\engines\mtm-system-remnant.py scan codex --brief --write --emit-script
python %AI_WORKSPACE%\_skill\engines\mtm-system-remnant.py surfaces
```

輸出全部落 cold JSON 到 `_registry/mtm-audit/`（`everything-find-*.json` / `system-remnant-<kw>-*.json`），
下一輪讀 JSON，**不要重掃**。

## 分步引擎

| Step | Engine | 成功準則 |
|------|--------|----------|
| Health | `hk_tool everything-find doctor` | `[OK] es.exe` + tray running |
| File locate | `hk_tool everything-find name "<q>" [-path] [-n] [--write]` | 路徑列表；0 hit 且 doctor 綠 = 真的沒有 |
| File remnant (Claude) | `hk_tool everything-find claude-audit --brief --write` | `verdict: ABSORBED` |
| Non-file remnant | `mtm-system-remnant.py scan <kw> --brief --write` | `verdict: CLEAN`、`errors: {}` |
| Removal plan | `mtm-system-remnant.py scan <kw> --emit-script` | `.ps1` dry-run 可未提權跑過 |
| grep/edit 內容 | `hk_tool find grep\|replace\|edit` | 內容層才用；檔名層一律 Everything |

## 12 個非 file 表面（Everything 結構性看不到）

按安全移除順序：`firewall_rules` → `scheduled_tasks` → `services` → `run_keys` →
`uninstall_entries` → `appx_packages` → `local_users` → `local_groups` → `env_vars` →
`npm_scopes` → `credentials` → `prefetch`。

`surfaces` 子命令印出權威清單，勿在別處另抄一份。

## 紅線

- **「everything 掃過 = 乾淨」是假結論。** Everything 只索引檔案系統；帳號、群組、防火牆規則、
  服務、排程、登錄機碼、Appx、npm scope、憑證管理員一律看不到。實測案例：codex 檔案全清後
  仍留 11 條 enabled 防火牆規則（3 條 block 規則 SDDL 綁已刪除 SID、8 條 Query User 指向已卸載
  的 `openai.codex_*` 路徑）+ 1 個空 `node_modules\@openai`。CITE
  `_registry/mtm-audit/system-remnant-codex-*.json`（2026-08-13）。
- **關鍵字掃不到「相關但不叫該關鍵字」的殘留。** `npm rm -g @vendor/tool` 留下的是以 **scope**
  命名的 `node_modules\@vendor`，不是產品名 → 引擎對「空 scope 目錄」做 keyword-independent 回報。
  防火牆規則同理：block 規則的 `Name` 是 GUID，關鍵字只出現在 `DisplayName`，**兩個欄位都要比對**。
- **`mtm-system-remnant.py` READ-ONLY BY CONTRACT，沒有也不准加 `--apply`。** 帳號 / 群組 /
  防火牆 / 服務變更 = 修改系統與安全設定 = operator-gated：引擎**產生指令**，人類提權執行。
  這條**優先於**「禁止問 operator 機械活」——交付方式是「這是確切指令，需要 admin」，不是問許可。
- **防火牆一定查預設 store（PersistentStore），不要 `-PolicyStore ActiveStore`。** ActiveStore 是
  唯讀合併執行檢視，`Remove-NetFirewallRule` 打它會失敗 → 用 ActiveStore 產的計畫是跑不動的指令。
  ActiveStore 只用來 diff 出 GPO 注入規則，標 `removable=false`。
- **fail closed：探針沒吐 envelope = UNKNOWN，不是 clean。** 每個 PowerShell 探針必須回
  `{probe:'ok', rows:[...]}`；配上 `$ErrorActionPreference='SilentlyContinue'`，壞掉的 cmdlet 會
  exit 0 且靜默，空 stdout 若當成 0 hit 就是假交付。
- **生成的 .ps1：ASCII-only 註解 + UTF-8 BOM（`utf-8-sig`）。** PS 5.1 把無 BOM 的 .ps1 當 ANSI 讀，
  中文/em-dash/`·` 會變 mojibake。且**不准放 `#requires -RunAsAdministrator`**——它會連未提權的
  dry-run 都拒跑，提權檢查要放在 `-Apply` 分支內。
- 檔案清除走 hub 慣例：**move 進 `_delete/<date>-<topic>/` + manifest，禁止 hard delete。**（PROOF `decision` 紅線詞）
- 不碰 `_secrets`、fracdigi vault、`~/.claude`（operator-gated）。

## 全艦套用（curator）

```powershell
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe skill-sync deploy --seats-only
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe sync-hooks
```

## CITE

`C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_tool.exe everything-find` · `_skill/engines/mtm-system-remnant.py` ·
`C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_tool.exe find` · bundled CLI `_skill/engines/bin/es.exe` ·
輸出 `_registry/mtm-audit/` · 姊妹技能 `mtm-claude-remnant-cleanup`
