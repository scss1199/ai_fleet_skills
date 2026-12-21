---
name: f1s-rlz-parity
description: >-
  F1S-RLZ parity: prove a Python -> Rust port behaves the same by using the old Python as the oracle on recorded
  real inputs, instead of trusting ported tests. Both sides dump the same named checkpoints; rlz_parity keeps only
  the shape of each difference (step, piece, first differing byte, both lengths), groups them into fingerprints,
  alerts only on a new or regressed fingerprint kind, flags ported tests whose assertions were weakened, and flags a
  Python change without a matching Rust change. Use in every RLZ port round before deleting the Python, when a port
  "passes tests" but real runs differ, or when asked to verify a Rust port. Keywords: RLZ, parity, oracle, shadow,
  replay, fingerprint, checkpoint, 等價驗證, 指紋, 斷言弱化, 鏡像檢查, 驗證瓶頸.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: zero
    engine: C:/ai_workspace/_skill/engines/rust/rlz_parity/target/release/rlz_parity.exe
parent_skill: f1s-rlz
---

# f1s-rlz-parity — 舊系統當 oracle 的 RLZ 等價驗證

來源：operator 2026-12-20 轉來 hao.cnyes.com/post/280540（鉅亨號 RexAA 2026-11-28），原始研究是 Anthropic
〈Migrating the Messages API to Rust〉。重點一句：「驗證，而不是生成，才是瓶頸。」Rust 版離線測試過 98%，
真實輸入只對上約 24%（最低 6.5%），補到 99.6% 才切換；移植測試時 AI 悄悄弱化了 100 多處斷言。
本技能把文中可機械化的部分做成零模型呼叫的 Rust 工具 `rlz_parity`，接在 `f1s-rlz` 移植輪裡。

## 什麼時候用

- `f1s-rlz` 移植輪：等價測試綠燈「之前」先跑 parity；match_rate 未達 100% 不准刪 Python。
- 移植後「測試都過、實際跑結果不一樣」。
- 檢查別人（或子代理）移植的測試有沒有被改鬆。

## 四個指令（零模型呼叫）

```bash
E=C:/ai_workspace/_skill/engines/rust/rlz_parity/target/release/rlz_parity.exe
$E diff <oracle_dir> <candidate_dir> --out fp.tsv     # 0 全對；1 有差異
$E triage fp.tsv --ledger <cwd>/_logs/rlz_parity_ledger.tsv   # 0 沒新種類；3 有新的或復發
$E asserts <base> [<head>] --repo <cwd>               # 0 OK；4 斷言被弱化或加了 skip
$E mirror <base> [<head>] --map rlz_map.tsv --repo <cwd>       # 0 OK；5 Python 改了 Rust 沒跟
```

建置（第一次或原始碼更新後）：`cargo build --release --manifest-path C:/ai_workspace/_skill/engines/rust/rlz_parity/Cargo.toml`
（重工作照 `f1s-rlz` 包 `tray.exe load-grant run`）。

## 做法（照文章的三層迴圈）

1. **錄一次、兩邊重播**：把真實輸入錄成檔（有外部呼叫的步驟只呼叫一次，把回應也錄下來，Rust 讀錄好的回應，
   不重打 API、不重複計費）。同一筆輸入，Python 與 Rust 各寫一份檢查點到
   `<root>/<input_id>/<NN>_<step>[.<piece>]`（例：`01_validate`、`02_settings`、`03_prompt.messages.0`），內容是該步驟的
   原始 bytes。檔名排序＝步驟順序。
2. **diff 只留形狀**：`diff` 逐筆比到「第一個不同的檢查點」就停，記 `input step piece kind first_diff len_oracle len_candidate`，
   不存內容（隱私資料可以照跑）。`kind`＝same-len／candidate-short／candidate-long／missing-*。
3. **指紋分組、只對新種類出聲**：`triage` 把 piece 裡的數字折成 `#` 分組，對照 ledger：新種類→NEW、消失→GONE、
   消失後又出現→REGRESSED，有 NEW／REGRESSED 才 exit 3。週期跑（HubClock rider 需 operator 授權，或在移植輪裡手動跑）
   不會因同一個 bug 重複吵。修好主要指紋常會露出藏在後面的舊指紋，屬正常。
4. **內迴圈（秒級）**：每個新種類交給一個子代理：只給它指紋那一列，它自己造能觸發的輸入、改 Rust 直到該筆 diff 對上，
   再補一個「舊 Rust 會掛、新 Rust 會過」的測試。寫程式與驗證的不是同一個子代理（`f1s-rlz` 規則）。
5. **外迴圈（小時～天）**：PR 審過才部署；用新錄的真實輸入重跑 diff＋triage，看那個種類是否變 GONE。沒變就回內迴圈。
6. **記憶迴圈**：被駁回的修法與理由寫進該 cwd 的 CLAUDE.md／AGENTS.md 規則或 lint；同類錯誤第二次出現就做成檢查。
   文中例子：agent 為了讓輸出對上，用本機檔案取代內部服務呼叫，被駁回後寫成規則。驗證器只說「對上了」，
   不保證「可以出貨」，PR 審查不能省。

## 兩道合併前檢查

- `asserts`：比較 base..head 的 diff。Python 只算測試檔，Rust 全算（測試寫在檔內）。強斷言（`==`、`assertEqual`、
  `assert_eq!`、`pytest.raises`…）被刪的數量多於新增，或新增 `#[ignore]`／`pytest.skip`，就 exit 4。
  移植輪「同一個 commit 刪 Python」時，Rust 端要補上同等數量的強斷言才會過；`assert_eq!(a, b)` 改成
  `assert!(r.is_ok())` 這種改鬆會被抓到。`--all 1` 連非測試檔一起算。
- `mirror`：`rlz_map.tsv` 每列 `py_prefix<TAB>rs_prefix`。移植期間那段 Python 有修改（純刪除不算）而對應 Rust 沒改，
  exit 5；確定不必跟的在 commit 訊息加 `RLZ-Exempt: <理由>`。

## 驗收（回報 curator_orders 時附上）

`diff` 的 `inputs/matched/match_rate`（前→後）、`triage` 的 NEW／GONE、`asserts` 與 `mirror` 的結果列。
match_rate 100% 且 asserts OK 才刪 Python；樣本數太少（例如 < 50 筆真實輸入）時 match_rate 標 UNKNOWN，不當 PASS。

## 已知限制

- 跨 repo 移植（Python 在 ai_workspace、Rust 在 ai_darkhero）時 `asserts` 只看得到一邊，兩個 repo 各跑一次再相加。
- 斷言強弱是文字規則判斷，不是語意；`assert x` 這種 truthiness 一律算弱。
- 檢查點要兩邊自己寫出來；沒寫檢查點的步驟比不到。
