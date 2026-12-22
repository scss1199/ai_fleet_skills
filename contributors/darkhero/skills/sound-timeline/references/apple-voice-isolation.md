# iPhone 語音隔離：公開的和推測的（查證日 2026-12-22）

## 能不能用在已經錄好的檔案

能，但只能在蘋果裝置上。

- 蘋果有一個公開的音訊元件 `kAudioUnitSubType_AUSoundIsolation`：iOS 16、iPadOS 16、macOS 13 起（文件標示的可用版本）。
- 蘋果工程師在開發者論壇說它「performs on-device voice isolation as part of your audio signal processing pipeline」，
  而且和系統的麥克風模式無關。
- `AVAudioEngine` 的離線算圖模式可以把檔案送過任何音訊元件再寫回檔案。兩者合起來就能處理舊錄音，但要寫一個 Mac 或 iOS 程式。
  這個組合本身沒有在蘋果裝置上實測：UNKNOWN。
- 控制中心的「語音隔離」是收音當下的模式，app 不能自己打開，只能請使用者切換。通話要 iOS 16.4 以上，
  語音備忘錄這類錄音 app 要 iOS 26 以上，機型要 iPhone XR、XS 以後。
- Windows、Android 沒有這個元件。

## 它用不用傅立葉轉換

蘋果沒有公開語音隔離的內部做法：UNKNOWN。

公開的相關資料是 2018 年 HomePod 的 Siri 遠場論文：在分頻帶上處理，用神經網路估每個時間、頻率點是不是人聲（語音存在機率），
再用這個遮罩驅動多麥克風波束成形，前面還有回音消除和去殘響。語音隔離很可能是同一類做法，但這是推測。
同一篇做法靠 6 支麥克風；一般錄音檔只有單聲道，空間那一段用不上。

## 這個技能用的替代品

都是「短時傅立葉 → 神經網路估遮罩 → 轉回波形」：

| 模型 | 大小 | 授權 | 用在 |
|---|---|---|---|
| DPDFNet-2 | 10.2 MB | Apache-2.0 | 預設 |
| GTCRN | 0.5 MB | MIT | `--light` |

授權寫在各專案的 LICENSE，蓋住隨專案發布的權重；訓練資料各自的條款沒有逐一查：UNKNOWN。

## 來源

- https://developer.apple.com/documentation/audiotoolbox/kaudiounitsubtype_ausoundisolation
- https://developer.apple.com/forums/thread/829792
- https://developer.apple.com/documentation/avfaudio/performing-offline-audio-processing
- https://support.apple.com/101993
- https://machinelearning.apple.com/research/optimizing-siri-on-homepod-in-far-field-settings
