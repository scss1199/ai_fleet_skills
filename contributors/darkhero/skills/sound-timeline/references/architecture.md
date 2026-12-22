# 架構：多個裝置、多軌錄音（2026-12-22）

operator 2026-12-22「你全局去想我多個裝置的特性與狀態來看核心要如何用rust寫用lean推理證明然後再補不同環境與裝置特性的補償項和外掛功能」。

## 五層，每一條界線的理由

| 層 | 做什麼 | 為什麼切在這裡 | 狀態 |
|---|---|---|---|
| 1 收音 | 每個來源一個檔，加上「第幾個取樣是幾點」的對時點 | 只有這層要碰裝置、權限和系統 API，換裝置只換這層 | darkhero 已有分軌錄音程式；其他裝置沒有新做 |
| 2 核心 `sound_core` | 共同時鐘、時間切段、兩軌拆分 | 純整數計算，對任何輸入都要對，所以值得證明 | 已證明並比對 |
| 3 補償 | 把某個**原因**造成的失真拿掉：時鐘快慢、喇叭漏音 | 按原因分，不按裝置分：同一個原因會出現在不同裝置上 | 時鐘和漏音已做；漏音在模擬有效，真實錄音沒有重現 |
| 4 外掛 | 敲鐘、誰在說話、房間聲音、人聲隔離 | 都是猜的，會錯、會換模型；壞了不能拖垮時間軸 | v1 已有 |
| 5 轉文字 | 每一軌分開轉，再照共同時鐘合併 | 分軌就知道誰在說，不必從混音裡猜 | 用各專案現有的轉錄程式 |

規則：轉文字一律用原始的麥克風軌，前面不放人聲隔離，也不放漏音移除（數字在 measurements.md）。漏音移除只用來聽，或判斷哪幾句是電腦播的：
麥克風軌和 App 軌同一時間出現同樣的話，就是漏音。

## Lean 證明到哪裡

| 已證明（對所有輸入） | 只有大量比對或測試 | 只能量，不能證明 |
|---|---|---|
| 切段不漏、不重疊，長度加起來等於全長；沒有一段跨過鐘聲或換人 | Rust 和證明過的模型一致（61,111 筆，0 不同） | 這是不是人聲、是不是鐘、是誰 |
| 每段有幾個人在說話不會中途改變；重疊的人各算一次，總時數不多不少 | 一整天的長錄音不會溢位 | 漏音移掉多少 |
| 時鐘換算保持先後順序、中間沒有洞；任一瞬間取到的取樣，誤差不超過一個取樣，每一軌都一樣 | 讀寫檔案 | 對時點本身準不準（靠作業系統） |
| 兩軌相加等於原音，而且都放得進 16 bit | | |

沒有證明的部分不要說成「已證明」。敘述在 `sound_core/lean/Challenge.lean`，收據在 `lean/receipt.txt`。

## 各裝置的實際情況

「量到」是從現有錄音量的；「文件」是官方文件寫的；其餘寫 UNKNOWN。

| 裝置 | 格式 | 要補什麼 | UNKNOWN |
|---|---|---|---|
| 手機上傳檔（S23） | 量到：Opus 單聲道，內容到約 9.8 kHz，沒有破音 | 不用補。鐘的 8 條頻率都在範圍內 | 錄音 App 先做了哪些處理 |
| 48 kHz 立體聲會議檔 | 量到：內容到約 17.5 kHz，左右聲道不同 | 目前先混成單聲道 | 是哪支裝置錄的；左右差能不能用來分方向 |
| Teams 錄影 | 量到：16 kHz，內容只到約 5.4 kHz | 鐘只剩 6 條頻率，所以要求餘音 | Teams 做了哪些降噪 |
| darkhero 桌機 | 本機查到：RODE NT-USB、Realtek USB Audio、Web Camera 三支，都是 2 聲道 48 kHz，也都支援 RAW；三支都掛著 Bongiovi 音效，Realtek 另有自己的錄音音效。錄音程式（Rust）一個 App 一檔，麥克風另一軌，存 16 kHz 單聲道。「麥克風 xN」是 N 支混成一軌 | 86 組分軌檔只有 4 組找得到漏音，所以多半不用補。兩軌同一個起點，差距存在 `offset_s`（954 筆有 927 筆小於 0.05 秒） | 目前預設哪一支；音效對聲音改了什麼 |
| 公司筆電內建麥克風 | UNKNOWN | 有開喇叭時同樣用 `unleak` | 型號、麥克風陣列、驅動做的處理 |

Windows 上的麥克風預設可能已經過降噪和自動音量。要拿沒處理過的聲音，錄音程式要開 RAW 串流：文件規定 RAW 不得有回音消除、自動音量、降噪，
但要裝置回報支援才開得了（`System.Devices.AudioDevice.RawProcessingSupported`）。

## 電腦內的聲音怎麼分軌

| 來源 | 能分到多細 | 需要什麼 |
|---|---|---|
| Windows 單一 App | 一個 App（含子程序）一軌，不受喇叭選擇影響；沒播聲音時是靜音 | `ActivateAudioInterfaceAsync` 的 process loopback，微軟範例寫 build 20348 以上 |
| Windows 全部 | 混成一軌 | 一般 loopback |
| 同一個 App 裡的不同人 | 分不開，收到時已經混好 | 要靠下面兩種機器人，或用 `map` 事後分 |
| Discord 語音頻道 | **一人一軌**：伺服器分開送每個人的聲音，並標明是誰 | 機器人進頻道，要支援 2026-03 起強制的端對端加密（DAVE）；要告知大家在錄 |
| Teams 會議 | 分人要用 Graph 媒體機器人 | 公司系統管理員同意；而且文件禁止用這個 API 錄音，所以不走這條 |
| Android | 只能收媒體、遊戲類聲音，通話不在清單內；兩個一般 App 不能同時收麥克風 | 每次都要使用者同意投影 |
| iPhone | UNKNOWN：沒找到能引用的官方說明 | |

兩軌對時：Windows 每一包聲音都附「第幾個取樣」和高精度時鐘（100 ns 單位），也會標出斷音。錄音程式要把這兩個數字存下來（darkhero 的現在沒存），斷音處補零，
`sound_core::Clock` 就能對齊。沒有存的舊檔，只有喇叭聲漏進麥克風時才能事後對時（`unleak` 會自己找延遲和快慢）；戴耳機的舊檔對不了，UNKNOWN。

## 參考 Discord 的雜音抑制

- Discord 用 Krisp，在自己的裝置上跑，聲音不送到 Krisp。Krisp 是專有的，沒有開放程式或模型，不能拿來用。
- 能學的是順序：先用「已知的喇叭聲」消回音，再處理雜音。我們做了第一步（`unleak`），但它在真實錄音上效果不好。
- 第二步的雜音抑制用授權開放的 DPDFNet-2（Apache-2.0）或 GTCRN（MIT），只給人聽，不給轉文字用。

## 要動到裝置才能做的（都要先問 operator）

1. darkhero：在現有錄音程式加存對時點、開 RAW 串流、多支麥克風各存一軌（現在混成一軌，事後拆不開）。改錄音程式前先問。
2. 公司筆電：任何新的錄音程式都算安裝，而且錄 Teams 會議可能牽涉公司規定和告知義務。
3. Discord 機器人：要開發者帳號，也要頻道裡的人知道。

## 來源

- Discord 語音連線 https://docs.discord.com/developers/topics/voice-connections ；Krisp https://support.discord.com/hc/en-us/articles/360040843952
- Windows：process loopback 範例 https://learn.microsoft.com/en-us/samples/microsoft/windows-classic-samples/applicationloopbackaudio-sample/ ；
  對時 https://msdn.microsoft.com/en-us/library/dd370859 ；
  RAW https://learn.microsoft.com/en-us/windows-hardware/drivers/audio/audio-signal-processing-modes
- Teams 機器人權限與錄音限制 https://learn.microsoft.com/en-us/microsoftteams/platform/bots/calls-and-meetings/registering-calling-bot
