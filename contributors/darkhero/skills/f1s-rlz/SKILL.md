---
name: f1s-rlz
description: >-
  F1S-RLZ: the Rust-port round and the cleanup round every cwd runs when hub rlz hands it an order
  (title starts with "RLZ" or "F1S-RLZ cleanup"). Covers porting one whole pure-compute Python path to Rust with
  byte-identical parity, retiring all Python in a cwd (recorded I/O contract, PyTorch to Candle), and clearing the residue the round leaves or finds: unused git worktrees, untracked junk
  files, dead and duplicate functions. Parallel inside the cwd (Agent subagents) and across cwds (rlz_chain lanes
  sized by power headroom, issued only while the cwd is quiet). Use when an RLZ or F1S-RLZ cleanup order arrives,
  when asked to clean worktrees / junk files / dead code, or before answering such an order.
  Keywords: RLZ, rustleanize, rust-lean化, Rust 移植, Python 轉 Rust, Candle, 去 Python, worktree 清理, 廢檔案, 無用程式碼, 死碼, 殘留分數, residue.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: session
    token_budget: low
    registry: _registry/rlz-chain.json
parent_skill: fames
---

# f1s-rlz — RLZ 移植輪與清理輪

operator 2026-11-27「RLZ的過程應當你監督各cwd的主對話去執行」、2026-11-29「如何處理無用worktree 廢檔案 無用程式碼的問題
嚴格講RLZ的過程就可以順便處理掉」「將以上流程技能化且可平行 再依照算力讓各cwd開始照做」。

誰發令、何時發：`C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe rlz`（零模型呼叫；事件＋每 15 分鐘 tick）。
你不用自己排時間，令到了才做；沒有令就不要自己開一輪。

| 令的標題 | 指標（驗收時重量） | 通過條件 |
|---|---|---|
| `RLZ: real Rust ports (rs_lines metric)` | `C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_audit.exe nonrust --share C:/ai_workspace/<cwd>` 的 rs_lines | rs_lines 增加，commit 已在 remote，Lean 檔過 comparator |
| `F1S-RLZ cleanup (residue metric)` | 殘留分數＝可安全清的 worktree＋殘留資料夾＋無人呼叫的函式＋重複函式組數＋就地退役的資料夾與備份副本＋（未追蹤檔超過 20 個時的個數） | 分數比發令時低 |

## 每一輪的固定順序

1. `C:/ai_workspace/_skill/engines/curator_orders.exe claim <cwd> <n>`。
2. 把工作切成互不相干的單位，同一波各開一個本對話的 Agent 子代理（不 start_session、不開子對話視窗）；主對話只整合與驗收。
   寫程式的和驗證的不能是同一個子代理。
3. 重工作（cargo build/test、大型 pytest）一律包
   `C:/ai_workspace/ai_darkhero/rust/target/deploy/tray.exe load-grant run --owner <cwd>/rlz --step 40 -- <cmd>`，cargo 加 `-j 4`，
   同時間只跑一個；A770 負載要經 load_grant（A310 才是斷電原因，2026-12-14）；前景必須順暢。
4. 測試綠燈 → `git_smart.exe commit-push` → 重量指標 → `curator_orders answer <cwd> <n> --evidence commit:<sha> --note "<前> -> <後>; …"`。
   做不了就 `--cannot "<逐項原因>"`，不要沉默。

## 移植輪（RLZ）

- 挑一整條可以獨立運作的純計算路徑，不要零碎函式（只改最慢一小塊只省一成）。
- 移植後沒有預期變快，不准猜原因：逐步逐函式量 Python 與 Rust 的耗時與記憶體配置（Python↔Rust 邊界的序列化／複製、
  每次呼叫重新配置、clone／to_vec、非 release 建置），找到真正吃時間的那一步；改一處、量一次、等價測試仍綠，
  邊改邊驗直到再改也量不到改善（收斂）才回報前後數字（sdnext_a770 operator 2026-12）。
- 等價測試用真實輸入回放、byte-level 比對（ensure_ascii、浮點 repr、key 順序）；golden 檔用 sha256 鎖住，由另一個子代理驗證。
  比對用下面「機械化比對：rlz_parity」；只有 `diff` 印 `verdict=PASS`（真實輸入至少 50 筆且 100% 對上）才准刪 Python，UNKNOWN 不算通過。
- 等價測試綠燈之後，**同一個 commit** 刪掉被取代的 Python 與只服務它的測試／輔助碼，不留兩份。
- 移植期間凍結那段 Python 的功能變更。
- 移植出的純計算 crate 若自己寫了 `unsafe`（指標、transmute、手寫記憶體配置），驗證子代理另跑一次
  `cargo +nightly miri test`（包在 load_grant 裡，只測那個 crate）；Miri 報 UB 即不收。
  呼叫 Windows API／FFI 的 crate（tray 等）Miri 執行不了，不跑；沒有 `unsafe` 的 crate 也不跑。
- 常駐程序（tray、daemon）的等價還包含它掛的每個週期 tick 與自動政策（例：手機離開→Sleep）：先列出 Python 主程式的 tick 清單，逐一在 Rust 主程式的 log 看到觸發，才退役 Python 主程式；少一個＝行為默默消失。

### 全面去 Python（operator 2026-12-20「全部用rust改寫 所有python全部移到_delete」）

範圍是整個 cwd 的 `.py`，不只純計算路徑。順序：先退役沒人呼叫的（搬走就好，不移植），再移植排程與 hook 會跑到的，最後才是手動工具。
每條路徑照下面六步（查證自 Anthropic 2026-11-25〈Migrating our Messages API to Rust〉、google/skills `migrate-to-rust`、
python2rust 與 depyler 的 README；`rust-anything` 原頁 403 讀不到，不引用）：

1. **先錄合約再寫 Rust**：拿 Python 版跑真實輸入，存下 argv／stdin／環境、stdout／stderr／exit code、寫出的檔與 HTTP 請求。
   每例跑兩次，兩次不同的欄位（時間、UUID）才准標成不比對；標了要寫明欄位名。
2. **骨架**：沒有 FFI 的 crate 開頭放 `#![forbid(unsafe_code)]`；要叫 Windows API 的把 `unsafe` 收在一個模組。
3. **照抄行為，不猜**：Python 的怪行為也照搬，讀不懂就去跑它。常見差異：JSON `ensure_ascii`、浮點 repr、銀行家捨入、
   負數 `//` 與 `%`、字串以字元切片、dict 順序、換行轉換、`None` 印成字串。
4. **比對要指出第一個分岔點**：分段比（解析→計算→輸出），回報哪一段、第幾個 byte、兩邊長度；同一種分岔歸成一個 bug 再修。
   預設逐 byte 相同；只有浮點數值計算可用誤差上限，固定亂數種子、多個種子都過，上限寫進測試。用 `rlz_parity diff`＋`triage` 做。
5. **迴圈有上限**：`cargo test` 加 `cargo clippy` 最多修 5 輪，還不過就停下回報原因。不准放寬斷言、不准把預期輸出寫死進程式來過關
   （該文稽核移植後的測試，找到一百多個被弱化的斷言）；驗證者要把新舊測試的斷言逐條對過，先跑 `rlz_parity asserts` 當機械底線。
6. **切換**：測試全過不等於真實流量一致，排程／hook 先指到 Rust 版，看到一次真實執行 rc 0 且輸出正確，才把 Python 搬到
   `C:/ai_workspace/_delete/<日期>-<cwd>/`。只讀不寫的路徑可以先兩版並跑比對；會發訊息、下單、寫雲端的不准跑兩次，改錄下回應重播。

整條路徑一次換完，不做 Python 呼叫 Rust 的長期混合（該文先試局部改寫，CPU 只省 8–10%，邊界來回反而變複雜；整條換完約省 70%）。

**機械化比對：`rlz_parity`**（零模型呼叫，std-only Rust，原始碼 `C:/ai_workspace/_skill/engines/rust/rlz_parity`；
第一次或更新後 `cargo build --release --manifest-path C:/ai_workspace/_skill/engines/rust/rlz_parity/Cargo.toml`，包 load_grant）：

- 檢查點：同一筆錄好的輸入，Python 與 Rust 各寫到 `<root>/<input_id>/<NN>_<step>[.<piece>]`（例 `01_parse`、`02_calc`、
  `03_out.rows.0`），內容是該段原始 bytes；檔名排序＝段落順序。外部呼叫只做一次，回應錄下讓 Rust 重播。
- `rlz_parity diff <py_dir> <rs_dir> --out fp.tsv`：每筆比到第一個不同的檢查點就停，只記 `段落 piece 種類 第幾byte 兩邊長度`，
  不存內容；印 `verdict inputs counted matched match_rate` 與 `evidence` 列。`verdict=PASS` 才 exit 0；有差是 FAIL；`counted`
  （內容不重複、非空、走完最深一條檢查點的輸入數）少於 `--min-inputs`（預設 50）是 UNKNOWN，兩者都 exit 1。
  同一筆複製 50 份、空檢查點、舊程式在第一步就報錯的輸入都不算數；兩邊給同一個資料夾、檢查點是資料夾或讀不到，exit 2。
  不准為了過關調低 `--min-inputs`；要調得寫理由進 commit 訊息。完整深度看的是「有走到最後一步」，不是檔案數（同一步切成多個 piece 檔只算一步）。`evidence` 的 `paths=1` 表示所有輸入走同一條路，收據要寫明涵蓋哪些輸入類別。
  harness 不准截斷輸出（截斷兩邊一樣也會對上），檢查點寫完整 bytes。
- `rlz_parity triage fp.tsv --ledger <cwd>/_logs/rlz_parity_ledger.tsv`：piece 裡的數字折成 `#` 分組；新種類 NEW、消失 GONE、
  消失又出現 REGRESSED，只有 NEW／REGRESSED 才 exit 3；餵錯檔或 ledger 讀不到就 exit 2，ledger 不動。每個 NEW 交一個子代理：只給它那一列，自己造觸發輸入、改 Rust 到對上、
  補一個舊 Rust 會掛的測試；修好主要的常會露出後面藏的種類，屬正常。被駁回的修法（例：用本機檔案冒充服務呼叫讓輸出對上）
  寫進該 cwd 的 CLAUDE.md／AGENTS.md 或 lint。
- `rlz_parity asserts <base> [<head>] --repo <cwd>`：強斷言（`==`、`assertEqual`、`pytest.raises`、`assert_eq!`…）刪的比加的多（字串和註解裡的運算子不算；`is None`／`is not None` 加了訊息仍是弱斷言；換行的 assert 合併最多 30 行，遇到下一個 assert 就停），
  或新增 `#[ignore]`／`pytest.skip`，exit 4（`debug_assert*!` 不算，release 會消失；換成它等於刪掉）。Python 只算測試檔、Rust 全算；同一個 commit 刪 Python 時 Rust 要補上同等強斷言。
  跨 repo 移植（Python 在 ai_workspace、Rust 在 ai_darkhero）兩邊各跑一次相加。
- `rlz_parity mirror <base> [<head>] --map rlz_map.tsv --repo <cwd>`：每列 `py_prefix<TAB>rs_prefix`；移植期間 Python 改了
  （純刪除不算）而 Rust 沒新增或修改 `.rs`（刪 Rust、改 README 不算），exit 5；看的是 base..head 的淨變更，改了又改回來的 Rust 不算，merge 解衝突時改到的 Python 也算；確定不用跟的，每一個改到那段 Python 的
  commit 都要加 `RLZ-Exempt: <理由>`，一個 commit 的豁免不會蓋掉另一個。
- 驗收附 `diff` 前後的 verdict 與 match_rate、`triage` 的 NEW／GONE、`asserts` 與 `mirror` 結果列。verdict 不是 PASS 就不刪 Python。

**轉譯器**：不列入流程。depyler 自報單次編譯成功率在 typed-cli 62.5%、演算法 47.5%；python2rust 自稱 Alpha、0 星、要 Python 3.14，
且兩者只吃有型別註記的程式。沒有型別的程式直接改寫比較快。

**PyTorch／Diffusers → Candle**：
- 先看 `candle-transformers` 有沒有現成模型（Stable Diffusion 有官方範例），有就用，不重寫。
- 權重只用 `.safetensors`。`__init__`→`new(vb)`、`forward`→`forward`；`Conv2d` 與 `Linear` 的權重照原形狀載入，不轉置。
- 每一層存輸入與輸出張量當 fixture，從第一層往後比，找第一個分岔的層；FP32 對 FP32，誤差上限 `1e-5`。
- 產生 fixture 前關掉 TF32（`torch.backends.cuda.matmul.allow_tf32=False`），否則誤差停在 `2e-3` 左右；半精度推論時
  GroupNorm／LayerNorm 內部先升 FP32 再算。
- 上面數值引自 rustineverything.app 的 L4 實測，本機未重測。A770 沒有 CUDA，Candle 能不能用它未驗證；在驗證前不要把 A770 生圖切過去。

## 拿別的 cwd 的 Rust 拼圖（寫新的之前先查）

每個 repo 根目錄的 `RUST_CORES.md` 列出可重用的 Rust／Lean：名稱、用途、路徑、提交編號、測試結果。工具是
`C:/ai_workspace/_skill/engines/rust-cores.exe`（只比對提交編號，不拉也不合併別的 repo）：

```bash
rust-cores.exe list <字詞>                      # 找拼圖；測試欄寫 UNKNOWN 的要自己先驗
rust-cores.exe get <repo>/<名稱> --out <資料夾>   # 照指定提交只拿 .rs .lean Cargo.* 與測試資料，印出 SHA-256
rust-cores.exe take <repo>/<名稱> --commit <sha> --cwd <seat> --by <repo>@<sha> --test "<結果>"
rust-cores.exe upgrades --seat <seat>            # 自己拿過、來源已更新的
```

1. 拿來的檔不改內容，差異寫在自己的呼叫端；重跑測試過了才接上，舊的重複碼同一個提交刪掉。
2. 接好並推上去之後跑 `take`：在私人的 ai_workspace repo 該塊的 issue 留一則紀錄（時間、裝置、cwd、兩邊提交編號、測試結果）。
   不放金鑰、個資或公司內容。
3. 要升級由取用方自己做：換新提交、重跑測試，過了才提交並再留一則；沒過就留在舊版。
4. Cargo 的 git 依賴加 `rev` 會下載整個來源 repo（7 MB 到 2 GB），所以預設拿單檔；只有小 repo 才用 git 依賴（`--way cargo-rev`）。
5. 自己新增或改了可重用的一塊，就更新自己的 `RUST_CORES.md` 那一列；名稱在同一個 repo 內不能重複。

## 清理輪（四個單位可平行）

A. **worktree**：只動 `C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe fames hygiene fleet` 列為 stale（已併入主線、沒有未提交修改、超過 7 天、
   沒有活的鎖）或 orphan 的。整個資料夾搬到 `C:/ai_workspace/_delete/<日期>-worktrees/`，再 `git worktree prune`。
   有未提交修改、未併入 commit、或還有對話在用的，一個都不動，路徑寫進 `--note`。
B. **未追蹤檔**：`git status --porcelain -- .` 的 `??` 逐項歸類——要留的 commit；執行期產物寫進 `.gitignore`；其餘搬到
   `C:/ai_workspace/_delete/<日期>-<cwd>-residue/`。
C. **死碼與重複**：`C:/ai_workspace/ai_darkhero/rust/target/deploy/hk_f1sb.exe prune scan --cwd C:/ai_workspace/<cwd>` 列的每一個，先全域搜尋名稱
   （字串呼叫、getattr、CLI 入口、排程、其他 cwd 的 import），確定沒人用才刪，連同只測它的測試；重複函式留一份、其餘改 import。
   改完跑自己的測試，做完重跑一次 scan 讓數字更新。

D. **就地退役**（operator 2026-11-29「為什麼有那麼多留不會再去運作的垃圾檔案習慣」）：令裡列的 `_old`／`_bak`／`_archive`／`_frames`
   資料夾與 `.bak`／`.orig`／`.MIGRATED-bak`／`*_old.*` 副本（含 cwd 在資料夾外的資料目錄）整個搬到 `_delete/<日期>-<cwd>-residue/`，
   再把寫出它們的分支拿掉：引擎「過期就搬 `_old`」「改之前先留 `.bak`」改成直接覆寫同名檔，中間檔（影格、裁切、試跑輸出）改寫到 `%TEMP%`。
   只搬不修寫入端，下一輪數字會回來。成因：「session 永不自刪」被解成「留在原地最安全」；正解是 git 追蹤的檔直接改、重做的結果覆寫、
   其餘才搬 `_delete/`（T1 `deletion`；`hk_audit audit` 的 `residue.*` 三條在每一步提示）。

紅線：一律搬到 `_delete/`，永久刪除只有 operator 做；別人的 worktree 與 `G:` 不碰；不為了讓分數下降而把該留的檔案塞進 `.gitignore`。

## 看現況（任何 cwd 都能跑，零模型呼叫）

operator 2026-11-29：「RLZ」「rustleanize」「rust-lean化」三個詞同義。問「各 cwd 的 rust-lean化 還缺多少」＝跑下面第一行，照它的輸出回答，不另外估。

```bash
C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe rlz status     # 移植接力：每個 cwd 的輪次與 rs_lines
C:/ai_workspace/_skill/engines/rust/target/deploy/hub.exe rlz residue    # 清理線：每個 cwd 的分數、閒置多久、為什麼還沒輪到
```

## 排程規則（curator 維護，其他 cwd 只需知道）

- 清理線的同時輪數＝電腦餘裕：`load_grant.recent_power` 低於 210 W 才發，每多 40 W 餘裕多一條，最多 4 條；每 5 分鐘最多起一輪。
- 只挑安靜的 cwd：20 分鐘內沒有任何對話寫入、沒有已認領的令、沒有進行中的移植輪；最久沒動的先。
- 驗收通過後還有殘留，隔 24 小時再發下一輪；`cannot`、三次驗收不過、沒人認領，隔 7 天再問。
- operator 點名的清理輪：`hub rlz residue start [cwd…]`（不寫＝全部 cwd）。不等安靜、不等冷卻，未追蹤檔每一個都算分（部署進來的技能副本 `.claude|.cursor|.agents/skills` 不算）；令裡會要求先 `hk_misc goal-compact park <cwd>`、只讀零模型指令輸出、搬檔交給 Sonnet 子代理。
- 開關：`hub rlz residue off|on`；整條接力的開關是 `_registry/rlz-chain.json` 的 `enabled`。
