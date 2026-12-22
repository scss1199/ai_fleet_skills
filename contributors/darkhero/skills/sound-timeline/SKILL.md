---
name: sound-timeline
description: >-
  Turns a recording into a frequency-domain timeline on this machine: bell strikes that split a meeting into agenda
  items, voices numbered 1..N, room sounds, relative near or far, and an isolated-voice track plus the rest. Can also take the computer's own sound out of a
  microphone track, for listening or for telling who spoke, not for transcripts. Use when a project needs only the human voice, needs to know who spoke when, or needs to cut a meeting recording by its bell.
  Transcribe the original recording: isolating the voice first measurably adds errors, and removing speaker sound changed the words on real recordings. Rust, CPU only, no audio leaves the machine.
  Keywords: 語音隔離, 人聲, 降噪, 漏音, 回音, 分軌, Discord, Teams, 敲鐘, 鐘聲, 錄音切段, 說話者分離, 遠近場, 時間軸, 頻譜, voice isolation, denoise, diarization, bell.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: low
    engine: C:/ai_workspace/_skill/engines/rust/sound_map
    seat: ai_darkhero
---

# sound-timeline — 錄音的頻域時間軸

operator 2026-12-22「只要是只要人聲那就是靠這個技能解決」「敲鐘的特有聲音頻率就是一個很好的時間區分點」
「靠傅立葉轉換轉到頻域…環境(還能分遠近場)與人聲(區分人聲1234)」。

時間切段、兩軌相加這些純計算放在 `sound_core`，用 Lean 證明過（`_skill/engines/rust/sound_core/lean/receipt.txt`）。
「這是不是人聲」是模型的判斷，只能量，不能證明。

短時傅立葉轉換把錄音變成「時間 × 頻率」，再從上面讀出事件。鐘聲只靠頻率就認得出來；人聲是誰要另外用聲紋模型，
因為每個人的音域互相重疊。實測數字和量法在 [references/measurements.md](references/measurements.md)。

## 先選對用途

| 要做什麼 | 指令 | 注意 |
|---|---|---|
| 用鐘聲切會議 | `sound_map cut 錄音` | 不需要模型。最可靠的一項 |
| 只列敲鐘時間 | `sound_map bell 錄音` | 內建台北青商會議室那口鐘；別的鐘先 `learn` |
| 誰在什麼時候說話 | `sound_map map 錄音 --models DIR` | 知道人數就加 `--people N` |
| 麥克風軌裡混到電腦自己的聲音 | `sound_map unleak 麥克風軌 --app App軌 --out 只剩麥克風.wav` | 不需要模型。要有分軌錄音。**只用來聽，或判斷哪句是電腦播的**；沒把握時整軌不動 |
| 給人聽的乾淨人聲 | `sound_map isolate 錄音 --models DIR --out voice.wav --rest room.wav` | 兩軌相加和 16 kHz 原音逐點相同（Lean 已證明） |
| **轉逐字稿** | **直接用原始錄音，不要先 isolate 或 unleak** | 先隔離再轉，錯字多半變多；真實錄音移掉漏音後，自己的話也大幅改變 |

一定要先降噪才聽得清楚時用 `--limit 12`（最多只壓 12 dB），它對逐字稿的傷害最小，但也沒有穩定變好。

## 編譯

```
cd C:/ai_workspace/_skill/engines/rust/sound_map
cargo build --release                         # 全部功能，會下載 sherpa-onnx 靜態庫
cargo build --release --no-default-features   # 只有 bell、learn、cut、unleak，純 Rust，不用模型
```
一定要先 `cd` 進去，Windows 需要的 `.cargo/config.toml` 才會生效。讀 m4a、mp3、ogg 需要 ffmpeg（PATH 或環境變數 `FFMPEG`）；
16 kHz 單聲道 WAV 不需要。`sound_map models` 會列出 6 個模型檔、大小、來源和授權，共約 72 MB，放在同一個資料夾。
**公司電腦上編譯、下載模型都算安裝，先問 operator。**

## 換一口鐘

1. 在錄音裡找兩下以上清楚的敲鐘，記下秒數。
2. `sound_map learn 錄音 --at 302.5,318.6 > 新鐘.txt`，至少要有 6 條頻率才可靠。
3. `sound_map bell 另一段錄音 --profile 新鐘.txt`，換一段錄音驗證，不能用學習的那段驗證自己。

## 看結果時

- `bell`：`partials` 是 8 條特徵頻率裡出現幾條。只有 6 條、`height_db` 又低於 15 的，聽一下再信。
- `near_far`：單支麥克風量不出距離，只能說「在這段錄音裡比較近或比較遠」。`?` 是分不出來，不要硬猜。
- `voice or bell`：緊貼著鐘聲的短聲音，可能是餘音，也可能是有人短短應一聲，聽一下再決定。
- `voice ?`：講不到 5 秒，不編號。編號只在同一段錄音內有效，照說話時間排，換一段會重排。
- `overlap_s`：和別人重疊的秒數。重疊只抓得到約三分之一，而且會拉低編號的準確度。
- 比較兩份逐字稿：辨識引擎本來就不穩，加進聽不出來的雜音，連續 4 字相同的比例就只剩 52% 到 88%。要判斷哪份比較對，
  得有人聽過的對照文字，不能只看兩份差多少。
- 敲鐘以外的房間聲音（掌聲、笑聲、音樂、車聲…）是模型猜的，沒有逐一驗證過，當線索用，不當證據。

## 多個裝置、電腦內部聲音、分軌

先看 [references/architecture.md](references/architecture.md)：每層的分工、各裝置的實際情況、哪些能分軌、Lean 證明到哪裡、哪些步驟要先問 operator。
有分軌錄音時，每一軌分開轉文字，再照時間合併，比事後從混音裡分人可靠。

## 不准

- 不把錄音、逐字稿、聲紋向量、人名寫進 repo、技能或訊息；編號不對應到人名，除非 operator 自己指定。
- 不送外部語音服務。
- iPhone 的語音隔離只能在蘋果裝置上跑，不要說這個技能「就是」蘋果那套
  （[references/apple-voice-isolation.md](references/apple-voice-isolation.md)）。
