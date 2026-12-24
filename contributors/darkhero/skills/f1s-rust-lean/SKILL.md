---
name: f1s-rust-lean
description: >-
  Checks a finished Rust port with Lean 4 and keeps three claims apart: correctness (the kernel proves a model, then the
  built exe is run against that model and the original program on tens of thousands of inputs), waste (compiler, clippy and
  mutation testing) and speed (paired timing with a control). Then `rlz_lean cover` lists the complement: every branch and every
  place that can fail which no proof, comparison or test has settled; a list that is not empty is not a pass. Use after an RLZ
  port is green, before calling Rust code bug-free, minimal or fastest, or when a Lean proof exists but nothing ties it to the
  Rust. Rust and Lean only, zero model calls.
  Keywords: Lean, Rust, RLZ, Aeneas, 驗證, 證明, 補集, 沒檢查到, 漏洞, 無 bug, 無冗餘, 極致高效, differential testing, coverage,
  verification-guided, Cedar, mutation.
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
寫一個小的 Lean 模型並證明它，再拿**編譯好的 Rust** 和這個模型用大量輸入比對。最後用 `rlz_lean cover` 算出補集：
還有哪些分支、哪些會當掉的點沒有任何證據。模型、證明、比對、補集四樣都過才發版。

## Lean 能保證什麼

| 目標 | Lean 證得到 | Lean 證不到，改用什麼 | 可以怎麼說 |
|---|---|---|---|
| 無 bug | 模型對**所有**輸入都符合寫下的規格；計數不會溢位 | Rust 本身是否等於模型：`drt` 比對。沒進模型的部分（讀檔、JSON、正規式）：golden 檔加變異測試。規格寫錯：只能靠人讀 | 「模型已證明；執行檔比對 N 筆 0 不同」 |
| 無冗餘 | 某段輸入或某個分支不影響答案，所以可以刪 | 沒用到的程式碼、重複計算：`waste` 和變異測試 | 「這三種檢查沒找到」，不是「沒有」 |
| 極致高效 | 在寫明的成本模型裡不能再少（例：最少要看幾個事件） | 實際時間、記憶體、快取：`bench` | 「量到快 X%，資料是 Y」，不是「最快」 |

不准說「零 bug」「極致」「最快」。kernel 也不是萬能：2026 年有人利用過核心漏洞，回報要附 Lean 版本，升版後重跑。
規格也可能和本意不同：Anthropic 的 Rattle 語法剖析器有完整證明，外部的人仍找到 3 個 bug，都是規格寫得和作者本意不一樣。

## 步驟

工具 `rlz_lean`（std-only Rust）。第一次或更新後，包在 load_grant 裡建置：
`cargo build --release --manifest-path C:/ai_workspace/_skill/engines/rust/rlz_lean/Cargo.toml`。
Lean 位置用 `--lean-bin` 或環境變數 `LEAN_BIN`；Dark-Hero 在 `C:/ai_workspace/_lean/toolchains/` 下，有 `lean-4.36.0-windows/bin` 就用它，
沒有才用 `lean-4.34.0-windows/bin`（少兩個獨立檢查器）。
exit 0 是好結果，1 是其他結論，2 是根本沒檢查到（不能當通過）。

1. **挑核心**：判斷、排序、計數、狀態轉移這類純計算。讀檔和呼叫外部服務不進模型。
2. **寫 `lean/Challenge.lean`**：定義加定理敘述，證明先留 `sorry`。Rust 的核心函式要和模型逐分支對得上，註解寫明對應哪個定義。
   除了「等於規格」，再問兩題：哪些輸入不影響答案（可以刪），少看一點會不會錯（不能再省）。
   **規格要另外審**：交給沒看過證明的子代理，只給原始需求和 `Challenge.lean`，逐條用白話寫回「這條保證什麼、沒保證什麼」。每條定理再舉
   一個應該成立和一個應該不成立的具體輸入，避免前提永遠不成立的空話。證明期間 `Challenge.lean` 不准改；要改就退回這一步重審。
3. **寫 `lean/Solution.lean`** 補上證明：`rlz_lean prove --challenge … --solution …` → `proof=PROVED`。
   `sorry`、自訂 axiom、`native_decide`、改動敘述或定義、`implemented_by` 都會被擋，編好的檔再由 `leanchecker` 重驗一次。
   證明正確但沒有內容的也會被擋：敘述恆真、沒提到程式、有定義沒被任何定理提到、前提沒有附上「真的有東西符合」的 `…_not_vacuous`。
   Lean 4.36 起，工具會再把定理匯出，交給工具鏈內建的 con-ron 和 nanoda 重驗（都是 Rust 寫的，和官方核心不共用程式碼）。舊版會印
   `other_kernels=NONE`，回報時照寫「只有官方核心驗過」。
   Dark-Hero 上同一組檔案再用 `hk_lean.exe leanctl check` 驗一次（另一套檢查器）。
4. **比對執行檔**：`lean/Oracle.lean` 讓模型讀一行、答一行；`examples/drt.rs` 把同一行變成真的輸入檔餵給 exe。
   ```
   rlz_lean gen --alphabet srrrrrrrrrrrrkkkkc --full 6 --random 20000 --max 60 > cases.txt
   rlz_lean drt --cases cases.txt --oracle "rlz_lean oracle --solution lean/Solution.lean --main lean/Oracle.lean" --candidate "target/release/examples/drt target/release/<exe>" --save lean/corpus.tsv
   ```
   不同輸入少於 `--min`（預設 1 萬）或答案只有一種時是 `UNKNOWN`。`corpus.tsv` 進 git，`cargo test` 每次重播，不需要裝 Lean。
   比對不過，先查是 Rust 錯還是模型錯，兩邊都可能；不准改產生器來避開。
   **再和原版比一次**（`--oracle` 換成跑原版程式）。模型和 Rust 可能錯得一樣，只有原版看得出來：把「壞列就當掉」同時改錯在兩邊，
   和模型比 4,000 筆全同，和原版 Python 比有 1,976 筆不同。
5. **變異測試**：`cargo mutants --file src/main.rs`。它故意改壞程式，看測試抓不抓得到。每個 `MISSED` 只有兩種可能：測試漏了就補輸入，
   那行真的多餘就刪掉。做到 0 個 MISSED，或逐個寫理由。這一步要裝 `cargo-mutants`，在雲端跑；裝到 operator 的電腦要先問。
6. **冗餘**：`rlz_lean waste --manifest Cargo.toml`，連 `#[allow(dead_code)]` 藏起來的也列出。
7. **速度**：改之前先留一份舊 exe。`rlz_lean bench --old "old.exe 檔案…" --new "new.exe 檔案…"`，新舊交錯跑，另跑「舊比舊」當雜訊。
   典型資料和最壞情況各跑一次；差距沒有超過雜訊就是 `NO_CLEAR_CHANGE`，不能說變快。
8. **補集**：`rlz_lean cover …`，見下一節。`cover=COMPLETE` 才算過。
9. **收據**：把上面的輸出存成 `lean/receipt.txt` 一起 commit。模型、Rust、Lean 版本任一個改了，全部重跑才能發版。

回報固定分四行：正確性（證明＋比對）、補集（四種各幾個、未涵蓋幾個）、冗餘、速度。沒跑的寫 UNKNOWN。

## 補集：還有什麼沒檢查到

清單由編譯器列，不由人列，所以忘記的分支會自己出現。每個單位只會落在一格，沒證據的就是「未涵蓋」，有一個就不給過。

| 格子 | 要有什麼證據 |
|---|---|
| 證明過 `proved` | Aeneas 把這個 Rust 檔轉成 Lean，當場重轉和存檔一字不差，定理成立。只算這個檔的程式和會失敗的地方，不算下表最後兩列和作業系統 |
| 比對過 `compared` | 量測版 exe 在一次通過的 `--compare`／`--reference` 裡真的跑到它，而且把這個函式改壞時有測試會叫、沒有一種改壞被漏掉（`mutant_missed=` 會列出漏掉的，只有那個函式不算；寫在函式裡面的函式要自己被測到，不能靠外層） |
| 檢查過 `checked` | 通過的測試真的跑到它，同樣要改壞會叫；或迴圈跑的是標準函式庫的有限迭代器 |
| 未涵蓋 `UNCOVERED` | 以上都沒有 |

| 單位 | 從哪裡列出 | 怎麼處理 |
|---|---|---|
| 每段程式、每個條件的真和假 | LLVM 覆蓋對照表 | 補輸入，或刪掉走不到的寫法 |
| 溢位、索引、除法、`unwrap`、不在 `never_panics.txt` 的函式 | rustc 的 MIR | 改成不會當掉的寫法（`strip_prefix`、`checked_`、`saturating_`），最後才用測試 |
| 型別轉換 `as` | MIR | 改用 `From`／`try_from` |
| 讀檔、輸出、環境、行程、網路、時鐘 | MIR | `cover-tests.tsv` 指定一個讓它失敗的測試 |
| 沒有盡頭：迴圈、遞迴 | MIR | 有限迭代器自動過；其他要測試或證明。遞迴逐個呼叫處算，測試要真的走過那個呼叫；藏在 macro 裡或只是把函式交出去的，測試不能放行 |
| 執行緒、鎖、`unsafe`、別的 crate、只在別的平台或 debug 才編的程式 | MIR 和原始碼 | 這個工具判斷不了，測試也不能放行：拿掉，或另外處理 |
| 和原版答案相同、出貨的 release exe 也對 | 固定兩個 | `--reference`、`--shipped`，缺一就是漏洞 |

`cover-tests.tsv` 只能指向測試，不能寫理由；測試要通過、要真的跑到那裡、數量要對，否則整份不過。

```
rlz_lean cover --manifest Cargo.toml --bin <名> --mutants mutants.out --ledger lean/cover-tests.tsv --out lean/cover.tsv \
  --proved "src/scan.rs=rlz_lean aeneas --rust src/scan.rs …" \
  --compare "rlz_lean drt --cases cases.txt --oracle '<Lean 模型>' --candidate '<drt> {exe}'" \
  --reference "rlz_lean drt --cases cases.txt --oracle '<原版程式>' --candidate '<drt> {exe}'" \
  --shipped "rlz_lean drt --cases cases.txt --oracle '<原版程式>' --candidate '<drt> {exe}'"
```

`cover` 不會自己啟動正式的 exe：它只會在你給的 `--compare`、`--reference`、`--shipped` 和專案自己的測試裡執行，所以碰硬體或會跑很久的工具，指令要自己給安全的參數。
只是把設定填好、還沒碰到外面的函式（`Command::new`、`args`、`Stdio::null`、`Duration::from_secs`）不列；真的動作（`spawn`、`open`、`metadata`、`elapsed`）一律列。
專案有 `src/lib.rs` 時，整個 lib 都列進清單。別的 crate 每個檔案算一個 `dependency`。
Windows 要用 msvc 工具鏈；windows-gnu 沒有 `profiler_builtins`，跑不了（scar3 是 gnu，改在 Dark-Hero 跑）。

需要 `rustup component add llvm-tools` 和 `cargo-mutants`；`--proved` 還要 Aeneas（目前只在雲端 Linux 裝過，做法見收據）。
裝到 operator 的電腦要先問。

分類規則本身（`rlz_lean/src/partition.rs`）也用 Aeneas 證過：每個單位剛好一格、四格加起來等於總數、有任何一個未涵蓋就不給過、
清單是空的也不給過。工具自己被 66 種漏洞攻擊過（`tests/attacks.rs`），Lean 端 16 種（`tests/cli.rs`），全部擋下才算數。

**和 PR #8 的 `rlz_parity` 怎麼接**：把它放進 `--reference "<用 {exe} 產出檢查點> && rlz_parity diff <原版> <新版>"`。
`PASS` 才算「比對過」；`UNKNOWN`（真實輸入不夠）和 `FAIL`、讀檔錯誤一樣不算證據，那些單位留在「未涵蓋」，所以不能過，Python 也不能刪。

### 還是要靠相信的事（固定清單，每次回報照列）

`COMPLETE` 的意思是「列出來的每一個單位都有證據」，**不是零漏洞**。下面這些沒有人證明：

| 假設 | 怎麼降低風險 |
|---|---|
| 規格寫的就是人要的 | 和原版程式比；沒看過證明的人逐條唸回白話 |
| 單位各自走過，不代表所有**組合**都走過 | 大量隨機輸入；重要規則搬進能證明的檔案 |
| 比對和測試只涵蓋試過的輸入 | 25,000 筆以上，加變異測試看抓不抓得到 |
| Aeneas 和 Charon 翻譯正確，它們寫的標準函式庫模型也對 | 證過的檔案照樣要比對；鎖定版本 |
| rustc、LLVM 編得對，列得出每個單位 | 用出貨的 release exe 再比一次；換版本就重跑 |
| Lean 核心沒有漏洞 | 模型的證明由官方核心、con-ron、nanoda 各驗一次（Lean 4.36 起）；Aeneas 那幾條目前是 4.31，只有官方核心驗過 |
| 補集在哪個平台算，就只說那個平台 | 收據的 `platform=`；目前是 Linux，Windows 另外跑全部測試和比對 |
| `never_panics.txt` 沒列錯 | 逐個查過函式庫原始碼；不在清單上的一律當成會當掉 |
| 作業系統、硬體正常，記憶體夠，讀檔不會永遠卡住 | 不在這裡處理 |
| 證據檔沒有人造假（變異測試結果、收據） | 收據寫明指令，任何人都能重跑 |
| 測試執行時沒有去開 `src`、`tests`、`examples` 以外的資料檔（編進去的 `include_str!` 看得到） | 變異測試之後改了資料，`cover` 會要求重跑；別處的檔看不到，資料放在這三個資料夾 |

## 範例：f1s_streak（2026-12-22，收據 `_skill/engines/rust/f1s_streak/lean/receipt.txt`）

- 舊的 Rust 從頭讀到尾，比 Python 慢，當時的 Lean 證明也是 `MATCH`：**證明正確不代表有效率**。
- 新增的定理說明最後一個停止點之前的內容不影響答案（`before_stopper_irrelevant`），而少看任何一個事件都會有答錯的情況
  （`cannot_stop_earlier`），所以改成從尾端往回讀、碰到就停。
  Dark-Hero 上最大的 200 個真實 transcript：答案 200／200 相同，332 毫秒降到 76 毫秒（收據 `receipt-windows.txt`）。
- 變異測試一開始漏掉 `main.rs` 14 個、`json.rs` 90 個。補輸入後都是 0，並找到一個真的多餘的分支，已刪。
- `cover` 第一次跑這支**已經發布**的程式：57 個可能溢位的運算、15 個索引、5 個 `as`、18 段連測試都沒走過的程式，
  還有一個真的 bug：路徑不是 Unicode 時整支當掉。改寫後這些寫法都不存在了，不是補理由放行。
- 沒證明的：JSON 讀取、分行、shell 規則。它們是比對過和測試過，不是證明過。

另一個現成例子：`scss1199/ai_trader` PR #31 的 `OrderGuard.lean`（下單守門規則，CI 裡用 Lean 4.15 驗證）。它的 Rust 對應是整數格點測試，
還沒有這裡的大量比對。

## 來源

- 影片 https://www.youtube.com/shorts/v3rE91yOIwk ：Lean 入門，提到 AWS 用 Lean 檢查 Cedar，沒有講 Rust 做法。
- 做法出自 Cedar 論文 https://arxiv.org/abs/2407.01688 與 https://aws.amazon.com/blogs/opensource/lean-into-verified-software-development ：
  證明只涵蓋 Lean 模型，Rust 靠每晚數百萬筆比對；證明找到 4 個 bug，比對與性質測試找到 21 個，兩者互補。
- 審查清單（敘述對、自己編譯、證的就是那條、多個核心驗過）取自 Xena Project 2026-11-12
  https://xenaproject.wordpress.com/2026/11/12/and-the-proof-is-checked-in-lean/ 。黎曼猜想那份 Lean 證明（2026-11-20，Levent Alpöge 與 Claude）
  就是照這套被外部重驗的，紀錄在 https://math.mit.edu/~drew/grh/ 。
- 「證明期間凍結敘述、卡住就寫障礙報告」取自 cameronfreer/lean4-skills（MIT）。只借規則，沒有安裝它的 hook 和腳本。
- Rattle 的 3 個 bug：https://modulovalue.com/blog/bugs-in-a-verified-parser/ 。Rattle 本身是不維護的研究預覽、只支援 x86-64 Linux，不採用。
- Aeneas（Apache-2.0，https://github.com/AeneasVerif/aeneas ）把安全的 Rust 直接轉成 Lean；微軟 SymCrypt 和 Lean 官方的 con-ron 都用它。
  2026-12-22 在雲端 Linux 從原始碼建成（做法見 `rlz_lean/lean/AENEAS.md`），用在 `scan.rs` 和 `partition.rs`。限制：不支援 unsafe 和並行，字串和檔案處理也還不適合。
