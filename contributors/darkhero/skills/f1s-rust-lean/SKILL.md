---
name: f1s-rust-lean
description: >-
  Checks a finished Rust port with Lean 4 and keeps three claims apart: correctness (the kernel proves a model, then the
  built exe is run against that model on tens of thousands of inputs), waste (compiler, clippy and mutation testing) and
  speed (paired timing with a control). Use after an RLZ port is green, before calling Rust code bug-free, minimal or
  fastest, or when a Lean proof exists but nothing ties it to the Rust. Rust and Lean only, zero model calls.
  Keywords: Lean, Rust, RLZ, 驗證, 證明, 無 bug, 無冗餘, 極致高效, differential testing, verification-guided, Cedar, mutation.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: low
    engine: C:/ai_workspace/_skill/engines/rust/rlz_lean
    registry: _skill/engines/rust/f1s_streak/lean/receipt.txt
    seat: ai_darkhero
parent_skill: f1s-rlz
---

# f1s-rust-lean — Rust 轉完之後，用 Lean 檢查

operator 2026-12-22「轉rust完看要如何搭配lean把編譯好的程式檢查是否做到極致高效無冗餘無bug」。

先跑完 `f1s-rlz`（和 Python 逐 byte 比對），再用這個技能。做法是 AWS Cedar 的 verification-guided development：
寫一個小的 Lean 模型並證明它，再拿**編譯好的 Rust** 和這個模型用大量輸入比對；模型、證明、比對三樣都過才發版。

## Lean 能保證什麼

| 目標 | Lean 證得到 | Lean 證不到，改用什麼 | 可以怎麼說 |
|---|---|---|---|
| 無 bug | 模型對**所有**輸入都符合寫下的規格；計數不會溢位 | Rust 本身是否等於模型：`drt` 比對。沒進模型的部分（讀檔、JSON、正規式）：golden 檔加變異測試。規格寫錯：只能靠人讀 | 「模型已證明；執行檔比對 N 筆 0 不同」 |
| 無冗餘 | 某段輸入或某個分支不影響答案，所以可以刪 | 沒用到的程式碼、重複計算：`waste` 和變異測試 | 「這三種檢查沒找到」，不是「沒有」 |
| 極致高效 | 在寫明的成本模型裡不能再少（例：最少要看幾個事件） | 實際時間、記憶體、快取：`bench` | 「量到快 X%，資料是 Y」，不是「最快」 |

不准說「零 bug」「極致」「最快」。kernel 也不是萬能：2026 年有人利用過核心漏洞，回報要附 Lean 版本，升版後重跑。

## 步驟

工具 `rlz_lean`（std-only Rust）。第一次或更新後，包在 load_grant 裡建置：
`cargo build --release --manifest-path C:/ai_workspace/_skill/engines/rust/rlz_lean/Cargo.toml`。
Lean 位置用 `--lean-bin` 或環境變數 `LEAN_BIN`；Dark-Hero 是 `C:/ai_workspace/_lean/toolchains/lean-4.34.0-windows/bin`。
exit 0 是好結果，1 是其他結論，2 是根本沒檢查到（不能當通過）。

1. **挑核心**：判斷、排序、計數、狀態轉移這類純計算。讀檔和呼叫外部服務不進模型。
2. **寫 `lean/Challenge.lean`**：定義加定理敘述，證明先留 `sorry`。Rust 的核心函式要和模型逐分支對得上，註解寫明對應哪個定義。
   除了「等於規格」，再問兩題：哪些輸入不影響答案（可以刪），少看一點會不會錯（不能再省）。
3. **寫 `lean/Solution.lean`** 補上證明：`rlz_lean prove --challenge … --solution …` → `proof=PROVED`。
   `sorry`、自訂 axiom、`native_decide`、改動敘述或定義、`implemented_by` 都會被擋，編好的檔再由 `leanchecker` 重驗一次。
   Dark-Hero 上同一組檔案再用 `hk_lean.exe leanctl check` 驗一次（另一套檢查器）。
4. **比對執行檔**：`lean/Oracle.lean` 讓模型讀一行、答一行；`examples/drt.rs` 把同一行變成真的輸入檔餵給 exe。
   ```
   rlz_lean gen --alphabet srrrrrrrrrrrrkkkkc --full 6 --random 20000 --max 60 > cases.txt
   rlz_lean drt --cases cases.txt --oracle "rlz_lean oracle --solution lean/Solution.lean --main lean/Oracle.lean" --candidate "target/release/examples/drt target/release/<exe>" --save lean/corpus.tsv
   ```
   不同輸入少於 `--min`（預設 1 萬）或答案只有一種時是 `UNKNOWN`。`corpus.tsv` 進 git，`cargo test` 每次重播，不需要裝 Lean。
   比對不過，先查是 Rust 錯還是模型錯，兩邊都可能；不准改產生器來避開。
5. **變異測試**：`cargo mutants --file src/main.rs`。它故意改壞程式，看測試抓不抓得到。每個 `MISSED` 只有兩種可能：測試漏了就補輸入，
   那行真的多餘就刪掉。做到 0 個 MISSED，或逐個寫理由。這一步要裝 `cargo-mutants`，在雲端跑；裝到 operator 的電腦要先問。
6. **冗餘**：`rlz_lean waste --manifest Cargo.toml`，連 `#[allow(dead_code)]` 藏起來的也列出。
7. **速度**：改之前先留一份舊 exe。`rlz_lean bench --old "old.exe 檔案…" --new "new.exe 檔案…"`，新舊交錯跑，另跑「舊比舊」當雜訊。
   典型資料和最壞情況各跑一次；差距沒有超過雜訊就是 `NO_CLEAR_CHANGE`，不能說變快。
8. **收據**：把上面的輸出存成 `lean/receipt.txt` 一起 commit。模型、Rust、Lean 版本任一個改了，全部重跑才能發版。

回報固定分三行：正確性（證明＋比對）、冗餘、速度。沒跑的寫 UNKNOWN。

## 範例：f1s_streak（2026-12-22，收據 `_skill/engines/rust/f1s_streak/lean/receipt.txt`）

- 舊的 Rust 從頭讀到尾，比 Python 慢，當時的 Lean 證明也是 `MATCH`：**證明正確不代表有效率**。
- 新增的定理說明最後一個停止點之前的內容不影響答案（`before_stopper_irrelevant`），而少看任何一個事件都會有答錯的情況
  （`cannot_stop_earlier`），所以改成從尾端往回讀、碰到就停。
- 變異測試一開始漏掉 `main.rs` 14 個、`json.rs` 90 個。補輸入後都是 0，並找到一個真的多餘的分支，已刪。
- 沒證明的：JSON 讀取、分行、shell 規則。它們由 golden 檔和變異測試把關。

另一個現成例子：`scss1199/ai_trader` PR #31 的 `OrderGuard.lean`（下單守門規則，CI 裡用 Lean 4.15 驗證）。它的 Rust 對應是整數格點測試，
還沒有這裡的大量比對。

## 來源

- 影片 https://www.youtube.com/shorts/v3rE91yOIwk ：Lean 入門，提到 AWS 用 Lean 檢查 Cedar，沒有講 Rust 做法。
- 做法出自 Cedar 論文 https://arxiv.org/abs/2407.01688 與 https://aws.amazon.com/blogs/opensource/lean-into-verified-software-development ：
  證明只涵蓋 Lean 模型，Rust 靠每晚數百萬筆比對；證明找到 4 個 bug，比對與性質測試找到 21 個，兩者互補。
- 沒採用 Aeneas／Charon（把 Rust 直接轉成 Lean）：要 OCaml 和指定的 nightly，Dark-Hero 上沒有（`_registry/f1s-apply.json`）。
  它能補上「Rust 等於模型」這一段，工具齊了再評估。
