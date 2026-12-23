---
name: mtm-mte-mint
disable-model-invocation: true
description: >-
  MTE-Skill: when an agent repeats the same action 3+ times, mint a minimal-token
  engine script instead of TRN loops. Pairs with ADUS detect→promote. Species MTE.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: zero
    required: false
    concept_id: MTE
    species: MTE
    engine: "retired 2026-12: no replacement command"
    registry: _registry/skill-taxonomy.json
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# MTE — 重複動作腳本化（Minimal Token Engine Skill）

> **Species:** `MTE` · SSOT: `_registry/skill-taxonomy.json` · 演化: `ADUS`

## When to use（強制自省）

- 同 engine / 同 Shell 序列 **session 內第 3 次**
- `mtm-token-waste-scan --brief` 標 `skill_gap` 或 `tool_shell_loop`
- 任務結束前問：**下次還會重做嗎？**

## TR0 workflow

### 1 Detect repeat

偵測引擎已退役（2026-12），沒有替代指令；由 agent 自己數 session 內的重複次數。

### 2 Mint engine（不寫進 chat）

- 單一入口 `*.py` + `--agent` + exit code verify
- 變數用 lexicon：`{{agent}}` `%AI_WORKSPACE%`
- 禁止把 raw 輸出貼進對話（`hk_audit audit` usage.big_result）

### 3 Verify

驗證引擎已退役（2026-12），沒有替代指令；跑引擎自己的 verify，確認 exit code。

### 4 Promote（curator cwd = ai_darkhero）

```powershell
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe pulse skills-apply
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_scan.exe intel-gen
```

## Reflect（ADUS 三問之一）

> 這步有沒有重複第三次？→ **MTE** 腳本化，禁第 4 次 TRN。

## CITE

`_registry/skill-taxonomy.json` · `adus-auto-deploy-upgrading-skill` · `mtm-mto-first`
