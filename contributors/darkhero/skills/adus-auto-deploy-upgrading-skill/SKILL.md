---
name: adus-auto-deploy-upgrading-skill
description: >-
  ADUS (auto-deploy-upgrading-skill): 自動部署型自我進化技能 — detect, variable-ize,
  verify, promote fleet skill, deploy. Legacy alias ASU / auto-skill-upgrade-deploy.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: zero
    required: true
    concept_id: ADUS
    engine: "retired 2026-12: no replacement command"
    registry: _registry/adus-protocol.json
    lexicon: _registry/fleet-lexicon.json
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# ADUS — 自動部署型自我進化技能

> **Concept id:** `ADUS` · SSOT: `_registry/fleet-lexicon.json` + `_registry/adus-protocol.json`  
> **Legacy aliases:** ASU · `auto-skill-upgrade-deploy`（詞彙保留於 lexicon `legacy_aliases`；alias 目錄 2026-09-05 退役 → `_delete/2026-09-05-skill-consolidation/`，不再部署第二份）

## When to use

- 解決可重用、可驗證 workflow（非一次性 prompt）
- 同引擎/命令序列 session 內重複 3+ 次
- Seat 本地 skill 尚未進 fleet canonical
- MTM waste scan 標 skill gap

**禁止**複製 REQUIRED fleet skill 到 seat — 用 **ADUS promote** 升級 canonical。

## 概念查詢

詞彙查詢工具已退役（2026-12），沒有替代指令；直接讀 `_registry/fleet-lexicon.json` 的 `ADUS`／`ASU` 條目。

## Agent workflow (TR0)

ADUS 的 detect／draft／verify／promote／orchestrator 引擎已退役（2026-12），沒有替代指令。步驟改由 agent 手動做：

1. 找出重複的工作並寫成草稿 skill（seat id 等改用下表變數）。
2. 驗證：可攜、版本與 generation 遞增、有回復身分、curator 授權。
3. Promote（curator cwd = ai_darkhero）：改 canonical `_skill/fleet-skills/<skill-name>/`，不另存第二份；再跑部署：

```powershell
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe pulse skills-apply
```

## Variable template（lexicon stable）

| Pattern | Placeholder |
|---------|-------------|
| Seat id | `{{agent}}` |
| Seat cwd | `{{seat_root}}` |
| Concept | `{{concept_id}}` → ADUS |
| Hub root | `%AI_WORKSPACE%` |

## Cross-links

| Skill | Role |
|-------|------|
| `ztm-skill-submit` | 手動 SUBMIT（ADUS 補充） |
| `mtm-mto-first` | prework |
| `pfkt-auto-unblock` | gate remediation |

## CITE

`_registry/fleet-lexicon.json` · `_registry/adus-protocol.json`
