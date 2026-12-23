---
name: mtm-claude-remnant-cleanup
description: >-
  Claude remnant MTM pipeline — absorb classify, quarantine to _delete, registry sweep.
  Curator seat ai_darkhero executes; promotes canonical skills after verify.
  Use when cleaning Claude leftovers, C:\working\claude_*, stub seats, CLAUDE_SHARED, or de-claude registry links.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: zero
    required: false
    engine: "retired 2026-12: no replacement command"
    registry: _registry/mtm-claude-cleanup-protocol.json
    seat: ai_darkhero
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# mtm-claude-remnant-cleanup

> 一鍵管線（`mtm-claude-tick.py`）已退役（2026-12），沒有替代指令；下列步驟手動做。  
> **Seat:** `ai_darkhero`（curator cwd）執行 quarantine。

## 何時用（強制）

- 清理 Claude 殘留路徑 / stub skills / `CLAUDE_SHARED` / `claude_master` 硬編碼
- soak 後要把無用檔 **move** 進 `_delete/claude-remnant-<date>/`
- 驗證 live registry 殘留 `remaining_hits → 0`

## TR0 開局

```powershell
cd C:\ai_workspace\ai_darkhero
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe prework "claude remnant cleanup" --agent ai_darkhero
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe task-router "claude cleanup"
```

## 分步做法

absorb／quarantine／sweep 引擎（`mtm-claude-*.py`）已退役（2026-12），沒有替代指令。

| Step | 做法 | 成功準則 |
|------|------|----------|
| Absorb | 人工分類殘留檔（見下表） | 連續 2 輪結果相同 |
| Quarantine | `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_seat.exe residue-quarantine move --topic claude-remnant --path <path> [--dry-run]` | manifest in `_delete/<date>-claude-remnant/` |
| Sweep | `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_tool.exe everything-find name "<keyword>"` | 沒有 live 命中 |
| Verify | `hub skill-sync verify`（允許預存 nested 失敗） |

## 分類語意

| category | 動作 |
|----------|------|
| `keep_absorb` | 已進 SSOT / stub 說明檔 — 留著 |
| `quarantine` | move → `_delete` + SHA manifest |
| `unknown` | 只記报告；**不**自動刪；需人工或下一輪規則收斂 |

## 紅線

- **禁止永久刪除** — 只 move + manifest；`.MIGRATED-bak` 永久刪只寫 operator 指令（PROOF `decision` 紅線詞「永久刪除」）
- 不碰 `_secrets`、fracdigi vault、operator-gated 路徑
- ADUS draft OK；**promote** → cwd=`ai_darkhero`，改 canonical 後跑 `hub.exe pulse skills-apply`

## 全艦套用（curator）

```powershell
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe pulse skills-apply
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe sync-hooks
```

## CITE

`_registry/mtm-claude-cleanup-protocol.json` · lexicon `MTM_Claude_Cleanup`
