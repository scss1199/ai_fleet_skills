# 實測比較（2026-12-22，雲端 Ubuntu 24.04）

XeTeX 0.999995（TeX Live 2023）、Typst 0.15.1、Touying 0.8.1、mitex 0.2.8、pandoc 3.1.3、LibreOffice 24.2。

測試檔 9 頁：馬克士威方程組、量子力學、定理與證明、化學式與單位、直接打的符號與少見字、方框裡的長式子、故意放太多的一頁、
流程圖與曲線。LaTeX 各組用同一份內文，只換 preamble，並補上內文需要的 `mhchem`、`siunitx`、`esint`、`mathrsfs`。
Typst 與 pandoc 用各自語法重寫同樣內容，頁數略少。每組都轉成圖看過。

| 做法 | 結果 | 程式怎麼回報 |
|---|---|---|
| latex-document-skill 的 Beamer 範本，用它的編譯腳本 | **中文全部消失**，公式還在；log 有 394 個錯誤 | 腳本印 `Done.`、exit 0，並刪掉 log |
| 同上，再照它的字型指南加 `xeCJK` 並選 TC 字型 | 中文正常；內文直接打的符號少 18 個 | exit 0，腳本沒提少字 |
| beamer-skill 的 preamble（XeLaTeX） | **中文全部消失**，少 454 個字；它沒有任何中文字型設定 | exit 0 |
| Typst + Touying + mitex | 中文和公式都正常，約 0.6 秒，超出的內容自動續到下一頁 | 寫錯的單位消失、缺字變方框、寬度超出，全都 exit 0 且無警告 |
| pandoc 轉 pptx | 公式變成 PowerPoint 原生公式；`\ce` 失敗 | LibreOffice 畫不出公式，外觀 UNKNOWN |
| **本技能** | 9 頁範例全部正常 | 少字 exit 1；超出頁面 log 有 `Overfull` |

本技能的反向測試：加一個沒有字形的字，exit 1；把內容撐高，log 出現 `Overfull \vbox (115.8pt too high)`；
三種中文字型都找不到，exit 1；誤用 `pdflatex`，exit 1。

沒測：Marp、Slidev（雲端下載不到瀏覽器，無法轉圖）；Windows；LuaLaTeX。

## 各來源

| 來源 | commit | 授權 | 腳本 | 取了什麼做法 |
|---|---|---|---|---|
| `ndpvt-web/latex-document-skill` | 16805fa | README 寫 MIT，沒有 LICENSE 檔 | `scripts/` 有 18 個 shell、9 個 Python | 編譯後逐頁轉圖 |
| `Noi1r/beamer-skill` | f3d62c0 | MIT | 無（文件內有一段 Python） | 每頁內容上限、曲線點用函數計算、逐頁看圖 |
| `dbosk/claude-skills` latex-writing | c1e59e1 | MIT 條文 | 不需要 | 語意標記；用 log 的 `Missing character` 判斷缺字 |
| `apcamargo/typst-skills` | 433372a | 沒有寫授權，只讀不取 | 無 | 無 |
| `hameefy/claude-latex-skill` | 未讀原始檔 | 介紹頁寫 MIT | UNKNOWN | 無；加入該 repo 時被權限檢查擋下，只看過介紹頁 |

兩個值得記住的錯誤：

- latex-document-skill 只有在主檔案寫了一模一樣的 `\usepackage{xeCJK}` 才會改用 XeLaTeX。寫成 `\usepackage[選項]{xeCJK}`
  或放在 `\input` 的檔案裡，就會退回 pdfLaTeX。
- beamer-skill 說 Beamer 在方框裡不會回報超出範圍。這個版本實測會回報，方框內外都有 `Overfull \hbox`。
