---
name: mtm-fleet-skill-github
description: >-
  MTM fleet skill federation via shared GitHub repo ai_fleet_skills.
  contributors/darkhero, contributors/scar3, and contributors/altos publish isolated receipts.
  HubClock tick for dynamic cross-machine skill sync.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: hubclock-only
    token_budget: zero
    engine: C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_link.exe skill-github
    registry: _registry/fleet-skill-github.json
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# mtm-fleet-skill-github — 共享 skill repo（三機分目錄）

> **Repo:** `github.com/scss1199/ai_fleet_skills`  
> **SSOT:** `_registry/fleet-skill-github.json`

## 目錄（區分上傳來源）

```
_skill/ai_fleet_skills/
  manifest.json              # union（darkhero + scar3）
  contributors/
    darkhero/skills/...      # darkhero 機 · ai_darkhero 策展
    scar3/skills/...         # scar3 機 · ai_scar3 策展
    altos/skills/...         # altos 機 · ai_altos follower
```

Commit 訊息：`chore(skills/darkhero): ...` 或 `chore(skills/scar3): ...`

## darkhero

```powershell
C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_link.exe skill-github push --node ai_darkhero
```

## scar3

```powershell
C:\ai_workspace\_skill\engines\rust\target\deploy\hub.exe fames follow --host scar3
```

pull 讀 `contributors/darkhero/`；每台主機只寫自己的 contributor 目錄。

三台的實際狀態看 `hub.exe fleet-status push --dry`，或 Drive 的 `claude_sync/fleet_status/status.json`：只憑那台自己寫的
回報判 in_sync／BEHIND，沒有回報就是 UNKNOWN。

這個 repo 是公開的：專案間訊息與加密金鑰包放私有庫 `scss1199/ai_workspace` 的 `_registry/fleet-private/`，不准寫回
`contributors/*/bus/` 或 `contributors/*/sealed/`（darkhero 的 tick 發現就搬回私有庫）。

## 從機自動升級（2026-10-15 scar3 驗證過的做法）

從機（scar3、altos）的 HubClock 上要有這幾個 rider（用 `register-rider add HubClock …`；arming 要 operator
在那台的 session 親自授權，peer 轉述的授權不算）：
- `fames-converge`（15m）：`hub.exe fames follow --host <host>`，把 F1S／FAMES 套件收斂到 GitHub 上的最新版並回報。
  第一次在那台跑 `hub.exe fames follow --host <host> --arm`；1.45.544 起套件不再附 fames_fleet.py，舊的 rider 會停住。
- `fleet-job-dispatch`（5m）：`hj_ops job-dispatch tick`，處理 `jobs/<host>/` 的探測。主機名與 host 不同時要加 `--host`。
- `fleet-skill-github-sync`（30m）：技能同步。
- `omniroute-ensure`（10m）：`hk_pool omniroute start`。新機器第一次先跑 `hk_pool omniroute setup`（只用本機金鑰，金鑰只走 stdin）。

HubClock 本身要開機自啟（pythonw 或 wscript，禁止 -WindowStyle Hidden）。rider 命令裡的引號由 hubclock
`_parse_rider_argv` 處理（1.45.30 起每個參數都會去引號）。

**驗收**：darkhero 出貨新版後，用 `hj_ops job-dispatch submit --target-host <host> --kind probe` 派一份探測；
沒有人工介入就自動回應、且回報的 fames 版本等於新版，才算這台已同步。scar3 在 1.45.30 的實測是 251 秒。
新功能送到從機 = 檔案到位、不啟動：tray／rider／daemon 在那台的啟用是那台 operator 的決定（2026-10-29 「tray 先不用開」），
送過去不等於開起來。「推過去並檢查是否成功」要讀從機自己的結果列（`hj_ops job-dispatch status --json` 的 result／ok／blocker、
follower receipt 的版本），不是 submit 回傳；從機關機時狀態寫 UNKNOWN 附 staged job id，等它開機再讀回。2026-10-29 兩筆同內容
的 job：altos 42bf560f ok、scar3 e6cfed50 ok=false blocker claude_remote_exec_check_unreadable，只看 push 會把兩台都報成功。

## 本機 SSOT

策展仍在本機 `_skill/fleet-skills/`；GitHub 只做同步與跨機學習。
