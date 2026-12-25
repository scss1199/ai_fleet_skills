# 裝置之間傳檔

operator 2026-12-23，Dark-Hero、scar3、altos 共用：

- 裝置之間傳檔盡可能用 Claude 內建瀏覽器開 Drive 上傳下載（operator 16:37）；內建瀏覽器做不到時用內建的 Google Drive 連接器（`create_file` 上傳、`download_file_content` 下載）。不用命令列下載。引擎自己的備份與 bus 同步不在此限。
- 連接器單檔上限約 10 MB，算的是 base64 之後的請求大小：2026-12-23 在 Dark-Hero 實測 7,000,000 bytes 通過、9,000,000 bytes 回 HTTP 413。每片留餘裕，上限定為 6.5 MB（operator 16:37「其他裝置也改 6.5 MB」）。
- 傳送端（Git Bash）：`split -b 6500000 -d -a 3 F F.part`，再 `sha256sum F F.part* > F.sha256`，分割檔和 `F.sha256` 一起上傳。上傳時 `base64Content` 填 `sha256:<hex>:<絕對路徑>`，內容不進對話；`disableConversionToGoogleType: true`。
- 接收端：逐片下載，把工具回報的存檔放在 `C:/ai_workspace/downloads_chrome/`（Edge 用 `downloads_edge/`；兩個都不進 git）或本對話 cwd 內本來就有權限的資料夾，改回原名，`cat F.part* > F`，`sha256sum -c F.sha256` 全部 OK 才使用。不為了下載放寬權限；被拒就停下回報。
- 瀏覽器設定：下載位置指到上面兩個資料夾，關掉「下載前詢問每個檔案的儲存位置」和「下載完成後顯示下載項目」；不強制關閉使用中的瀏覽器，原本 Downloads 裡的檔案不搬。這兩個資料夾不整包清空，只刪自己下載的。
- 用完並核對後，刪掉自己在本機下載的檔案、分割檔和暫存（逐一點名，不用萬用字元）。operator 的檔案、備份和 Drive 上的原檔不刪。
- 金鑰、密碼、token 不經過 Drive。

