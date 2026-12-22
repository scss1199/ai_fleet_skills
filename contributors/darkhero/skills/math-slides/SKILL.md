---
name: math-slides
description: >-
  Builds slide decks with heavy maths, physics, chemistry or units in Traditional Chinese, as a Beamer PDF compiled with
  XeLaTeX, and checks that no character vanished and nothing ran off the page. Use when asked for slides, a deck, a talk
  or lecture with equations or scientific symbols, or to turn notes or a paper into slides. Not for a deck that must stay
  editable in PowerPoint. Ships a tested preamble and example; no scripts, no Python.
  Keywords: 投影片, 簡報, 數學, 公式, 科學符號, 化學式, 單位, LaTeX, Beamer, XeLaTeX, xeCJK, TikZ, siunitx, mhchem.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: none
    scheduler: on-demand
    token_budget: low
---

# math-slides — 數學與科學符號多的投影片

operator 2026-12-22「投影片類(我很可能會用到大量的數學與科學符號的情況)整理skill」。

做法是 Beamer 加 XeLaTeX，輸出 PDF。選它是因為錯誤查得出來：少字會變成錯誤，超出頁面會寫進 log。
同一份投影片實測其他做法時，中文整片消失或單位不見，程式都照樣回報成功（[references/comparison.md](references/comparison.md)）。

靜態網頁裡的公式不走這裡，用 `_skill/technique_output/50-techniques/render-katex-static-html.md`。

## 在哪裡編譯

優先在雲端對話編譯，不佔使用者的機器。Ubuntu 上約 0.6 GB：

```bash
apt-get install -y --no-install-recommends texlive-xetex texlive-lang-chinese texlive-latex-extra \
  texlive-science texlive-pictures texlive-fonts-recommended lmodern fonts-noto-cjk poppler-utils
```

使用者的電腦沒有 TeX 時，不要自行安裝，先問。

## 步驟

1. **起手**：把 `assets/preamble.tex` 複製到工作資料夾，開頭兩行固定是
   `\documentclass[aspectratio=169,11pt]{beamer}` 和 `\input{preamble}`。各種符號的寫法看 `assets/example.tex`。
2. **先列大綱**：每頁一句「這頁要讓人記住什麼」。資料裡沒有的定理、數字、引用不准補，缺的標 UNKNOWN。
3. **寫內容**，照下面兩節的規則。
4. **編譯兩次**（第二次才有正確的總頁數）：`xelatex -interaction=nonstopmode deck.tex`
5. **查 log**：在 `deck.log` 搜尋 `^!|Overfull|(Reference|Citation) .*undefined`。
   過關條件是 exit 0 而且 0 筆。exit 0 本身不算過關，因為超出頁面不會改變 exit code。
6. **逐頁看圖**：`pdftoppm -r 110 -png deck.pdf page`，每一張都打開看。log 查不出的有：圖上的標籤互相重疊、
   字太小、強調看不出來、算式本身寫錯。改過的頁要重看。
7. **回報**：頁數、log 結果、看過哪幾頁、還有什麼是 UNKNOWN。

## 符號怎麼寫

| 要什麼 | 寫法 | 不要這樣 |
|---|---|---|
| 化學式 | `\ce{SO4^2- + Ba^2+ -> BaSO4 v}` | 自己拼上下標 |
| 數值與單位 | `\qty{2.998e8}{\metre\per\second}`、`\num{1.5e-15}` | `3m/s` 直接打 |
| 公式裡的中文 | `\text{（非負）}` | 中文直接放進數學模式 |
| 向量、矩陣 | `\mathbf{E}`、希臘字母用 `\boldsymbol{\ell}` | `\textbf` |
| 多行公式 | `align`，在 `=` 對齊 | `eqnarray`、`$$ … $$` |
| 中文強調 | `\emph{…}`（已改成有顏色的粗體） | `\textit`：中文沒有斜體，看起來跟內文一樣 |
| 內文夾符號 | `α ≤ β`、`ℏ`、`→` 可以直接打 | |

直接打的符號如果不在對照表裡，編譯會停在 `Missing character`。在 `preamble.tex` 加一行 `\MSsym{符號}{\指令}`，
不要刪掉 `\tracinglostchars=3`：那一行就是「少字變成錯誤」的開關。

## 版面

- 一頁一個重點，獨立公式最多兩條。長證明只放關鍵步驟，全文放到附錄頁。
- 先說為什麼需要這個式子，再列式子；第一次出現的符號在同一頁解釋。
- 放不下就拆頁。不准用 `[shrink]`、`\tiny`、負的 `\vspace`，它們會讓檢查通過但看不清楚。
- 彩色方框一頁最多兩個；方框會吃掉寬度，長公式放在方框外。
- 曲線上的點用同一個函數算出來，不要手填座標。
- 表格用 `booktabs`，不畫直線，數字靠右。

## 字型

依序找 Noto Sans CJK TC、Noto Sans TC、微軟正黑體，都沒有就停下來報錯，不會悄悄換成簡體字型。
要用 **TC** 版：SC 版的標點位置和「戶、遍」等字形不同。微軟正黑體這一段還沒在 Windows 上跑過（UNKNOWN）。

## 需要 PowerPoint 檔時

這個技能只出 PDF。`pandoc 檔案.md -o deck.pptx` 會把公式轉成 PowerPoint 原生公式，但 `\ce` 不支援，
而且雲端的 LibreOffice 畫不出那些公式，所以外觀必須由人在 PowerPoint 打開確認，沒確認前是 UNKNOWN。

## 來源

讀過 `ndpvt-web/latex-document-skill`、`dbosk/claude-skills`（latex-writing）、`Noi1r/beamer-skill`、
`apcamargo/typst-skills`。只取做法，文字和程式都是重寫的，沒有安裝任何一個。授權與實測數字在
[references/comparison.md](references/comparison.md)。
