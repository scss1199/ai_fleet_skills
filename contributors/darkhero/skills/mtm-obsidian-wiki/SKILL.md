---
name: mtm-obsidian-wiki
disable-model-invocation: true
description: >-
  Hub Obsidian LLM Wiki + MTM shared knowledge. Vault C:/ai_workspace/_wiki (data zone, not a project seat).
  TR0: keywords → mtm-wiki-query --brief → resolve 1–3 pages max.
  Never full-Read the vault. onepkg/digest via engines; inbox compile via digest.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: hubclock-only
    token_budget: zero
    engine: retired 2026-12 (no replacement command)
    registry: _registry/fleet-wiki-knowledge.json
    sub_skills:
      - mtm-wiki-query
      - mtm-wiki-absorb
      - mtm-wiki-onepkg
      - mtm-wiki-digest
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# mtm-obsidian-wiki — Wiki-first MTM（TR0）

> **Vault SSOT:** `C:\ai_workspace\_wiki`（資料區，與 `_skill`／`_registry` 同級；**不是** project seat）  
> **Proto:** `_registry/fleet-wiki-knowledge.json`

## TR0

查詢工具（`mtm-wiki-query.py`）已退役（2026-12），沒有替代指令；直接在 vault 裡用 `rg` 搜關鍵字、開對應 slug 的檔。

## Absorb OneNote (P: backup → local scss1199)

OneNote absorb 工作（`mtm-wiki-onenote-absorb-job.py`）已退役（2026-12），沒有替代指令。

Root: `P:\_Backup\scss_1015\__Work\_Intel\__onenote` then `Documents\OneNote Notebooks\scss1199`
