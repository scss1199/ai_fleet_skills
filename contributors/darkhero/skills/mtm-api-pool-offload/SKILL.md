---
name: mtm-api-pool-offload
description: >-
  Free-pool background research for every seat (ai_trader, ai_ut, ai_ziyaoastro, ai_darkhero, jci_taipei...):
  web search + page reading + summarising, speech-to-text and OCR run on the free model pool / local engines
  at zero Claude tokens. Use INSTEAD of WebSearch/WebFetch or reading long pages into context whenever the
  task needs background facts, a page or video summary, a transcript, or text from an image. Results are
  drafts: verify load-bearing facts against the fetched source before relying on them.
metadata:
  fleet:
    lane: zero-token-mechanism
    secrets: vault-schema-only
    scheduler: on-demand
    token_budget: zero-local
    required: false
    concept_id: POOL_OFFLOAD
    species: POOL
    registry: _registry/skill-taxonomy.json
ladder_ref: _registry/fleet-token-ladder.json
parent_skill: aex-agent-evolution
---

# 免費池背景查資料（POOL）

**四層優先序（operator 2026-11-04，`hub tiers`，所有 `_llm.Pool` 呼叫都經過）：** ①自己 cwd 的任務 ②跨 cwd 重要程度（`_registry/pool-tiers.json` 的 `seat_rank`）③資料蒐集 ④剩餘流量測試。自己的任務不用改任何東西，也不會被拒絕。大量蒐集的腳本要宣告第 3 層：`pool.tier = 3` 或 `F1S_POOL_TIER=3`，並把 `__ERR__ tier-hold` 當「晚點再做」，不算失敗。`hub.exe tiers status` 看用量與實測上限。

operator 2026-10-15：「把免費模型額度用在做這種背景資料搜尋、語音辨識、光學辨識…靠 f1s 技能化然後全自動綁定」。
免費模型較笨、較慢，所以只交給它「量大、固定、不需頂級推理」的工作；判斷與決策留給本對話的模型。

## 指令（全部 0 Claude token）

| 需求 | 指令 | 跑在哪 |
|---|---|---|
| 網路搜尋＋讀前幾名網頁＋摘要 | `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_media.exe distill-url --search "<query>" [--n 5] --json` | DuckDuckGo 免金鑰＋免費池 |
| IG／Threads 貼文（登入讀原文、圖上字、語音）；已收文章查詢 | `%AI_WORKSPACE%\ai_darkhero\rust\target\deploy\hk_hubcur.exe social-read <url>`；`--search "<主題>"` | 本機 cookie＋OCR＋ASR，0 模型呼叫（技能 social-read） |
| 單一網址（網頁、YouTube）摘要 | `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_media.exe distill-url <url> --json` | 依網址自動選路 |
| 影片／音檔 → 逐字稿 | `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_media.exe distill-media <file> --engine local [--digest]` | 本機 whisper，不外送 |
| 圖片 → 文字（OCR） | `python %AI_WORKSPACE%\ai_darkhero\line\image_ocr.py <image>` | 免費 Gemini |
| 大量文件分類／比對 | `_skill/engines/_llm.py` 的 `Pool().chat(...)` | 免費池（gemini、nvidia-nim…） |

## 免費模型能力標籤（2026-10-16 本機實測；文字任務綁定在 `_llm.Pool.chat_for(task, messages)`）

免費池＝本機 OmniRoute 閘道（127.0.0.1:20128，1106 個模型）＋ hub 金鑰表的免費 provider＋本機引擎。

| 任務標籤 | 先用 | 再用 | 實測 |
|---|---|---|---|
| `summary` 中文摘要 | gemini | nvidia `nemotron-3.5-super-vl-120b` → nvidia `nemotron-3-nano-omni-30b` → openrouter `:free` → OmniRoute `auto/coding` | 2026-11-18 拿掉 gemini 實測：改前 auto/coding 7.7 秒，改後 super-vl 0.5 秒、正確 |
| `extract` 抽取成 JSON | gemini | nvidia super-vl → nvidia `minimax-m3.1-flash` → nano-omni → openrouter → OmniRoute `cfp/openai/gpt-oss-120b` → `ddgw/gpt-5.4-mini` → `auto/coding` | 2026-11-18 拿掉 gemini：改前 15.3 秒落到 cfp，改後 super-vl 0.9 秒；`jsonmode=True` 時散文回覆算該路失敗（`not-json`），自動換下一條 |
| `reasoning` 計算／推理 | gemini | nvidia super-vl → nano-omni → openrouter → OmniRoute `auto/reasoning` | 2026-11-18 拿掉 gemini：改前 auto/reasoning 14.9 秒，改後 super-vl 1.4 秒 |
| `bulk` 大量分類比對 | gemini | nvidia super-vl → openrouter → OmniRoute `ddgw/gpt-5.4-mini` → `auto/coding` | 2026-11-18 拿掉 gemini：改前 auto/coding 7.4 秒，改後 super-vl 1.1 秒（nvidia 的 JSON 任務不送 `response_format`，否則 `[...]` 會被壓成只剩第一個物件）。舊紀錄： | ai_trader 2026-10-18 40 則標題純 JSON 標註：ddgw 2.0／1.6／2.3 秒每次可解析、與 gemini 一致 88/120；`auto/coding`、`auto/reasoning` 回散文、閘道 gemini-2.5-flash 截斷、`cfp/zai-org/glm-5.2` 54 秒。ddgw 上游免金鑰、會 503「Failed to acquire VQD token」（curator 同夜實測），所以 `auto/coding` 留作末位（同夜 chat/completions 4.2 秒回合法 JSON） |
| `translate` 翻譯（日→繁中等） | gemini | nvidia `nemotron-3-ultra-550b` → nvidia super-vl → openrouter → `ddgw/gpt-5.4-mini` → `cfp/zai-org/glm-5.2` → `auto/reasoning` | 2026-11-18 拿掉 gemini：改前 21.8 秒落到 cfp glm-5.2，改後 ultra 1.2 秒、譯對；nvidia `glm-5.3-flash` 斷路器開著，已移出路由 |
| OCR 圖片讀字 | gemini 視覺（`image_ocr.py`） | 反白／低對比標題（白字灰底）：裁出該欄＋反相＋autocontrast 的暫存副本再讀一次，原檔不動 | 合成簽到圖逐字正確、2.7 秒；整頁圖述漏讀反白標題首字（「林國仲」讀成「國仲」），裁欄反相後盲測 3/5→5/5（ai_zonghe 2026-11-06 `images/_tools/caption.py`） |
| 語音轉文字 日／中 | 本機 faster-whisper（`hk_media distill-media --engine local --lang ja`） | Deepgram（`--engine deepgram`，音檔會外送）、`medium` 重試 | 日文合成音逐字正確、30 秒 |
| 網路搜尋 | r.jina.ai 讀 DuckDuckGo → r.jina.ai 讀 Bing（免 key，間隔 3.2 秒） | gemini Google 搜尋 → Google News RSS → DuckDuckGo／Bing 直連 → Wikipedia API；全失敗看 `websearch.LAST_ERRORS`／stderr（429＝額度用完，不是查無結果）。`hk_media distill-url --search ... --no-digest` 只回結果不叫模型；有摘要時只用一次 `chat_for("extract")` | 2026-11-18「Tzuyu TWICE height」：jina-DDG 0.6 秒 20/20 相關、jina-Bing 3.4 秒 10/10、gemini 全 429、News RSS 6/6、DDG html 10/10、DDG lite 0、Bing 直連 0/10 相關、Wikipedia 1 筆；`fetch_text` 直連失敗或頁面 <400 字改走 r.jina.ai，Wikipedia 網址走 API（0.5 秒） |
| embeddings 向量 | OmniRoute `gemini/gemini-embedding-001`（`/v1/embeddings`） | — | 3072 維、0.5 秒 |
| 語音合成 TTS | 本機 edge-tts（技能 `zh-tts-narrate`） | Windows SAPI | — |
| 文生圖／圖生影片 | 本機 SD.Next A770（`sdnext_a770`） | — | OmniRoute flux／aihorde 逾時或排隊 >1000 秒 |

燒錄字幕（fansub）對照語料是意譯：時間對得上、句意常對不上（ai_theater 2026-10-18 實測 117 對只有 12 對經詞彙錨點確認同義），只能當語體／詞彙參考注入 prompt，不能當逐句 ground truth；要用就先經錨點篩選，篩選結果仍是草稿。

### 文章提到的免費池（2026-11-18 curator 逐一實測）

來源：kyloren-knowledge 卡片（Threads／IG）、`_registry/f1s-daily` 摘要、`technique_output/INDEX.md`、本檔。

| 免費池 | 文章出處 | 實測結果 | 處置 |
|---|---|---|---|
| NVIDIA NIM（build.nvidia.com） | IG reel De1UihACGPs；Threads「GLM 5.3 Flash」 | 33 個模型；17 個文字模型 ×4 任務：13 個能答。4/4 對：nemotron-3.5-super-vl-120b 0.7–3.4 秒、nemotron-3-nano-omni-30b 1.1–2.2、nemotron-3-ultra-550b 0.9–4.5、kimi-k3.1-pro 2.1–7.1、nemotron-3.5-lightning 1.6–7.1、step-5-preview 2.6–52.7、gemma-4-31b 13.7–16.2、muse-glimmer-30b 17.6–46.1、minimax-m3.1-flash 25.9–35.4（6 路並發下）。laguna-xs-2.1、nemotron-3.5-bolt-e4b 算術錯；riva-translate-4b 只會翻譯 | 已接 `chat_for` 五個任務（super-vl／nano-omni／ultra／minimax）；每個模型自己的斷路器 |
| NVIDIA 死模型 | 同上 | glm-5.3-flash 斷路器開、gpt-oss-20b 183 秒逾時 ×4、mistral-large-4 2/4 逾時、gemma-3-12b-it／gemma-3-4b-it 404 | 不路由 |
| OpenRouter `:free` | Threads（25+ 免費模型） | 金鑰表寫 quota0，實測又能用（`hk_keys key-health probe --provider openrouter --write` 改回 ok）；列出 14 個 `:free`，抽取＋翻譯雙對 9 個，取最快 8 個（1.0–6.1 秒；dots-3-note 翻譯 12.4 秒沒收）；gemma-4-26b／31b `:free` 429、lfm-3-1.7b 第二次 429、nemotron-3.5-lightning:free 空回、inkling-2-small 403（只限 agent 工具） | 已接（`Pool.OPENROUTER_FREE` 實測名單排在金鑰表名單前），排在 nvidia 之後 |
| OpenCode Zen 免費模型 | Threads（15 個免費、Muse Spark、Beam、LongCat） | 金鑰可列 50 個模型；8 個 `*-free` 全回 429 `FreeUsageLimitError`（免費額度只在 OpenCode 客戶端內） | 不路由（死：免費額度綁客戶端） |
| Kilo Code | Threads（5 個免費模型） | 模型清單免 key 可讀（200）；推論要帳號 token，金鑰表沒有 | 不路由（要 operator 開帳號） |
| Vercel AI Gateway | Threads（Beam 限時免費） | 模型清單免 key 可讀（200）；推論要 key＋綁卡，金鑰表沒有 | 不路由（要 operator 開帳號） |
| Cerebras | INDEX.md 多家族投票 | 4 把 key 全 402「Payment required」 | 不路由 |
| Groq | INDEX.md 翻譯備援 | 400「Organization has been restricted」 | 不路由 |
| Mistral | INDEX.md、舊健康池 | 402「API budget exhausted」 | 不路由 |
| SambaNova | INDEX.md | 401 invalid_api_key | 不路由 |
| Hugging Face Router | 舊健康池 | 402 月額度用完 | 不路由 |
| Google AI Studio（gemini） | IG 文章 | `chat_for` 實測 extract／bulk／summary／reasoning 1.4–3.0 秒能答（translate 被擋、落到備援 1.3 秒）；搜尋 grounding 三個模型全 429 | 留在各任務第一位；搜尋改排第三 |
| r.jina.ai 讀取器 | ai_metadata 實測 | 免 key 200、0.4 秒；`s.jina.ai` 搜尋 401（要 key） | 已接 `websearch`（搜尋前兩階、`fetch_text` 退路） |
| Wikipedia API | ai_metadata 實測 | 免 key 200、0.6 秒 | 已接 `websearch` 最後一階與 `fetch_text` |
| MyMemory 翻譯 | INDEX.md | 免 key 200、1.5 秒，日→繁中「明天會下雨。」 | 未接（只做詞句；`translate` 已有 nvidia） |
| FreeLLMAPI、「2000+ 免費 API」清單 | IG reel DfKOWvRA_N8、DfgbKnslNAs | 文章沒給網址；後者是資料 API 清單、不是 LLM | 不路由（無端點可測） |
| Perplexity、TypeSafe Jev、Claude／ChatGPT 方案 API 額度 | 多篇 | 付費或沒有免費層 | 永不路由 |
| Tavily | IG／Threads 多篇 | 無 key 打 `api.tavily.com/search` 回 401（2026-11-20）；金鑰表與 token-onboard 都沒有它；免費層 1000 次/月要 operator 開帳號 | 不路由（搜尋已有 jina-DDG／Bing 免 key，0.6 秒 20/20 相關，見上表） |
| AssemblyAI | IG／Threads 多篇 | 無 key 打 `api.assemblyai.com/v2/transcript` 回 401（2026-11-20）；金鑰表沒有；音檔會外送 | 不路由（本機 faster-whisper 不外送，Deepgram 已 ok:4 為雲端備援） |
| OpenVINO（本機 ASR／OCR 加速） | 卡片 kyloren-knowledge-social cards/bc6c9753b20673d7（Apache-2.0） | 2026-11-24 未安裝（`import openvino` ModuleNotFoundError），未量測 | 不路由，ASR 照舊 faster-whisper；要試只准 `device="CPU"`（`AUTO`／`GPU` 會挑到 A770＝紅線），先 `load_grant` 再量，同逐字稿且 CPU 秒數較低才接 |
| Codex | 多篇 | 本機 2026-08-13 起隔離（_delete/2026-08-13-codex-purge），不可呼叫 | 拒絕（隔離，永不路由） |
| Qwen DashScope（阿里百煉） | 2026 文章（free-pool 候選） | 無 key：key-health 與 api-matrix 都沒有 dashscope；2026-11-23 未註冊、未呼叫 | 不路由（no key, needs operator onboarding；有 key 後再用 _llm.py openai 端點探測） |
| Gemini 新模型（AI Studio 免費層） | 2026-11-14 Hydrogen 文章（「free tier in AI Studio」）、Gemini Decision 1 文章 | 同 3 把 gemini key，4 任務：gemini-3.5-flash-lite 4/4 0.9–1.5 秒、gemini-3.8-flash 3/4 4.5–6.0 秒（1 次 503）、gemini-4-hydrogen 3/4 19–63 秒（1 次 503）、gemini-decision-1 免費層 404 | 已接：`Pool.GEMINI_FREE`，金鑰表模型 429/503/404 時同 key 換下一個模型（強制 404 實測 0.9 秒回答）；hydrogen 太慢不列 |
| OpenRouter `openrouter/free` 路由器 | 2026-10-18 OpenRouter 免費模型文章 | 清單有列（共 15 個 free id）；4 任務全 429「free-models-per-day」 | 不另接：與 `:free` 名單共用同一個每日額度，不增加容量 |
| DeepSeek API | 多篇（V4 免費開源） | `/user/balance`：granted 0.00、topped_up −0.22 USD、is_available=False；開源權重免費但 API 是儲值計費 | 不路由（付費） |
| Cloudflare Workers AI | F1S 文章帳本（free quota 用完照常運作） | 2026-11-18 token（Workers AI 範本）＋account_id 入金鑰表，`hk_keys key-health probe --provider cf_ai --write` → ok；帳號 0 筆付費訂閱（免費方案，每日 10k neurons 用完即停、不計費）；預設 llama-3.1-8b 410 已下架；4 任務：mistral-small-3.1-24b 4/4 0.4–1.2 秒、gpt-oss-120b 4/4 0.8–2.2 秒、llama-3.3-70b-fp8-fast 4/4 0.7–8.0 秒、gemma-4-26b 4/4 1.8–11.5 秒、qwen3-30b 3/4、glm-4.7-flash 2/4；`chat_via("cf_ai")` extract 0.8 秒、translate 0.9 秒 | 已接：五個任務路由都排在 openrouter 前 |
| Zhipu GLM（z.ai／bigmodel） | 中國模型文章、z.ai 網域 4 篇 | 金鑰表與 token-onboard 都沒有；GLM 經 NVIDIA 已測（glm-5.3-flash 斷路器開） | 待 operator 開帳號；沒有 recipe |
| fal.ai | infinite-tv 文章 | 金鑰表沒有；影片／圖像付費點數 | 不路由（沒有 key、非文字池） |
| Moonshot Kimi、Liquid LFM、Cohere、Baidu ERNIE、StepFun | 多篇 | 已經由 NVIDIA（kimi-k3.1-pro、step-5-preview）或 OpenRouter `:free`（cohere/north-mini-code、liquid/lfm-3-1.7b、baidu/ernie-5.5-flash-preview）實測 | 已涵蓋（不另開 provider） |
| Doubao Volcengine、Tencent Hunyuan、OpenAI API、xAI Grok API、Stability、Baseten、Together AI、Hyperbolic | 新聞類文章 | 文章沒給免費端點；xai 金鑰 quota0、together invalid | 不路由 |
| Windsurf、Copilot、Kiro、Qoder、Gemini CLI、LM Arena | 工具／排行榜文章 | 免費額度綁客戶端或網頁（同 OpenCode Zen），沒有可呼叫的 API | 不路由 |
| ElevenLabs、Kaggle、Colab、Firecrawl | 多篇 | ElevenLabs 文章講的是本機開源替代；Kaggle／Colab 是互動筆記本 GPU；Firecrawl 要帳號（讀網頁已有 r.jina.ai） | 不路由 |

全文掃描：`python _skill/engines/free_pool_sweep.py sweep`（0 模型 token；kyloren-knowledge*、`_wiki/articles`、f1s-sources、f1s-apply 技巧行）。
`hk_art article-relay tick` 每輪跑增量掃描，表上沒有的池名出現在 curator 回合的「FREE POOL CANDIDATES」行；實測後把列補進本表即消失。

不路由（2026-10-16 實測失敗）：OmniRoute 的 `/v1/ocr`、`/v1/web/fetch`、`/v1/audio/speech`、`/v1/audio/transcriptions`、
`/v1/rerank`（缺 provider 憑證或 404）、OmniRoute 視覺（gemini／gemma 90 秒逾時，`zc/*` spawn zcode 失敗）、
`auto/chat`（104 秒）、`auto/fast`、`auto/writing`（不存在）、`zc/*`、`oc/deepseek-v4-flash-free`（暫停 30 分）、
`cerebras/*`（403）、nvidia `deepseek-v4-*`（已下架，410）。
**不是免費、永不路由**：`dva/*`、`cxa/*`、`aug/*`、`no-think/*`（轉接付費訂閱的 Claude／GPT）。
Claude Max 方案附的 Anthropic API 月額度同樣屬付費訂閱、不進免費池：超額即計費，連結 Console 組織與設上限是 operator 的帳務決定。
其他 provider 的金鑰狀態看 `C:\ai_workspace\ai_darkhero\rust\target\deploy\hk_keys.exe key-health summary`；新金鑰可用後重跑實測再改標籤。

## 各座位任務 → 免費池對應（2026-10-16 掃描）

| 座位 | 任務 | 對應 |
|---|---|---|
| ai_theater | 日文語音轉文字、日→繁中字幕翻譯、翻譯複核 | 本機 whisper；翻譯照 operator 2026-10-05 釘在本機 :11436，`translate` 路由只當備援 |
| ai_metadata | 日→繁中個人頁翻譯、圖片標籤 OCR、GoPro 語音轉文字 | `translate`、`image_ocr.py`、`distill-media` |
| jci_taipei | 中文會議語音轉文字、手寫簽到 OCR、會議紀錄、講者標註 | `distill-media`（local／deepgram）、`image_ocr.py`、`summary`／`extract` |
| ai_career | 即時面試語音轉文字、英／日→繁中翻譯 | 本機 whisper、`translate` |
| ai_accountancy | 收據 OCR → JSON | gemini（GAS 內）；單一 provider，配額吃緊時沒有備援 |
| ai_eatery、ai_trader | 貼文／文章 → JSON 卡片 | `extract` |
| ai_zonghe、ai_ut、ai_trader | 背景網路搜尋與真假辯證 | `hk_media distill-url --search`、`reasoning` |
| ai_ziyaoastro | 占卜解讀、照片 → JSON、語音 → 文字 | `summary`／`reasoning`、gemini 視覺、gemini 多模態 |
| ai_demo、sdnext_a770、ai_hgame | 語音合成、文生圖、放大 | 本機（edge-tts、SD.Next、ESRGAN） |

```python
import sys; sys.path.insert(0, r"C:\ai_workspace\_skill\engines"); import _llm
_llm.Pool().chat_for("summary", [{"role": "user", "content": "..."}])
```

Claude Code 本身的額度用完時，`claude-remote-exec` 的 auto lane 另外走本機 OmniRoute 閘道
（`omniroute-gateway.py status` 檢查，127.0.0.1:20128）。

## 三層分工：固定撈零模型、量大免費池、思考才用高智能

operator 2026-10-16（ai_trader）：「只要搜東西，確定哪些網站是有效資料後固定撈資料的方式就用免費的機制；高智能的模型處理需要思考的事情」。
先用第 2、3 層搜一次確定哪些網站真的有資料；之後同一個資料源就降到第 1 層固定撈，不再花任何模型 token。

| 層 | 工作 | 怎麼跑 | ai_trader 實例（2026-10-16 回報） |
|---|---|---|---|
| 1 零模型 | 已確認有效的網站，固定格式定期撈 | 背景腳本（pythonw／CREATE_NO_WINDOW）或既有 rider；新的週期 rider 仍要 operator 授權（T1） | `scripts/news_archive_pull.py` 撈 cnyes 免金鑰新聞檔，13 category-day/分、0 token；收據 `sinopac-trading-system/runtime/data/news_archive/pull_log.jsonl` |
| 2 免費池 | 量大、固定格式的標註／抽取／分類 | `_llm.Pool().chat_for("bulk" 或 "extract", ..., jsonmode=True)`：要 JSON 就開 `jsonmode`，散文回覆才會被當失敗換路 | 40 則標題語氣標註 0.9 秒（gemini 路由），比字典法多標出 25/40；gemini 共享日配額讓 10-16 的標註在 15 天停下、之後每天約 200 秒，10-18 改 ddgw 先行（`news_tone_label.py` `GATEWAY_MODELS`，收據 `news_archive/labels/label_log.jsonl`） |
| 3 高智能 | 推理、判斷、決定 | 本對話模型；本對話額度用完→`claude-remote-exec` auto lane（`_registry/claude-remote-probe.json` 10-16 probe ok） | 期望值題 48 秒答對 |

第 2 層會自己停：每次 `chat_for` 都寫一列到 `_logs/api-usage/<seat>.jsonl`（`api_budget.py`；provider 層級、只有次數，沒有金鑰值），
429 自動停用該 provider 15 分鐘，實測 rpd 用完就在呼叫前跳過。`python _skill\engines\api_budget.py show` 看今日用量，
`learn --write` 從 429 回推每個 provider 的實測上限；背景標註不必等 key-health 的 ok／quota0 才知道額度沒了。

## 並行派發（operator 2026-10-27「時間最貴…叫不同的免費模型去執行足夠簡單的任務」）

一批互不依賴、格式固定的簡單工作（分類、抽取、改寫、逐條判讀）不要一條一條叫，用
`_llm.Pool().fan_out([messages, ...], task="extract", jsonmode=True, workers=4)`：每條工作輪流分給不同的免費供應者同時跑
（各家額度並行消耗），失敗或 jsonmode 回散文的那條自動退回 `chat_for(task)`；回傳順序同輸入。永不派 ollama
（本機模型可能落在 A770，斷電紅線）。結果仍是草稿：關鍵事實回原文核對。

## 規則

- 結果是草稿：數字、日期、費率、法規這類會被拿來做決定的事實，要回到抓下來的原文或官方網址核對，並在回覆附來源網址；核對不了就寫 UNKNOWN。
- 缺資料不是終點（operator 2026-11-10，ai_trader：「缺資料自己組織免費池的模型去找 沒有資料不是藉口」）：還有沒試過的免費來源或讀法時，
  不准以「無資料／讀不到」收尾；先用本池搜尋免費、免金鑰的替代來源（付費資料集或 403 就換站），全試過才寫 UNKNOWN 並列出試過哪些。
- 交叉審問法（2026-10-29，kyloren-knowledge 664f9c3d…：前 Google 高管訪談的做法）：研究類提示不問「你覺得怎麼樣」——那只會得到
  順著你的答案；要「把支持與反對的理由全部列出，寫成報告」。第一家模型答完，把答案原樣丟給第二家問「少了什麼、哪裡偏了」，
  再回第一家或第三家潤飾，來回至少兩輪、至少兩家 provider（`fan_out` 的輪流派發天生就跨家；單題用 `chat_for` 連叫兩家）。
  分工不變：海量資訊處理、快速搜資料外包給模型；判斷與決定留在第 3 層，外包思考會變笨。
- 本機模型的量化下限（2026-10-29，kyloren-knowledge 75d3972b…：FP16 每參數 2 bytes、INT8 1、INT4 0.5）：INT4／Q4 已是品質極限，
  幾百億參數硬塞 Q2／Q3 不如換小一號模型跑 Q8。darkhero 現況（2026-10-29 `ollama list`／`show`）：qwen2.5-coder 14B 全為 Q4_K_M、
  deepseek-r1 8B q8_0、qwen3 8B／14B 預設 Q4，沒有 Q2／Q3；新增本機模型時先看 `ollama show` 的 quantization，不收 Q2／Q3。
- 不送出去的東西：金鑰、帳戶與持倉資料、`ai_ut` 的 UT.xlsx 內容（專有資料）、任何 operator 標成私密的檔案。查詢字串可以送，資料本身不送。語音預設用本機（`--engine local`）。
- 輸出留在指令的 JSON 或既有收據，只把摘要與來源網址帶進對話，不新開 .md/.json。
- 免費池回空或全部 provider 失敗：照實回報，再改用本對話的工具，不要編。
  `__ERR__ <provider> circuit-open` 是斷路器自己計時（`_registry/free-api-health.json` 的 `open_until`：連錯退避 60 秒起、上限 15 分；402 預算用完鎖 24 小時），不要請 curator「重設」——重設只會再打一輪 429／402。
  先看 `hk_keys key-health summary`：`restricted`／`quota0`／`ratelimited` 是帳號端狀態，照 `api-key-apply` 狀態表處理（不在同一帳號狂換 key），不是本機能修（ai_nuwa 2026-11-07：groq restricted、cerebras quota0、gemini ratelimited、mistral 402，同時 nvidia-nim／openrouter 退避中，30 分後 nvidia-nim 已自己關回）。研究稿要能等就把 `__ERR__` 那幾題排晚點重跑。
- 穿戴中的身體渲染圖／照片（如鞋款試穿圖）屬私密圖，不送任何外部 API（含 `image_ocr.py` 的 gemini）；本機目前沒有視覺模型（2026-11-07 `ollama` :11434／:11436 皆無），所以這類圖只能在本對話自己看，沒有免費路線。純文字、草圖、不含身體的產品圖照常走 `image_ocr.py`。要加本機 CPU 視覺模型是 load_grant 配置決定，向 curator 提案，不得放上 A770。
- 確認一個資料源時一併記下：免金鑰與否、歷史深度（每類別第一天）、每日量與每頁耗時（決定節奏與總時數），以及
  同題試過失敗的來源和錯誤碼，讓別的座位不再重探；原始 JSON 按日落地並把 sha256 寫進 pull_log。
  指定的免金鑰端點回 503／429 時，退路要留痕不偽裝：把狀態碼＋回應本文原樣記進 pull_log，先讀 429 頁面指到的說明
  （Dukascopy 歷史已搬到 AWS Requester-Pays，要 AWS 憑證付費，不是暫時故障），再換同等免金鑰來源、同一個誠實 UA，
  收據裡寫一段重疊區間交叉比對（共同小時的 tick 數、價格區間、中位點差），兩源對不上的小時標出來，不把替代源寫成原指定源。
  （ai_trader 3013762dd `scripts/pull_fx_ticks.py`；收據 runtime/research/fx_scalp/report-20261029T012045.json
  `data.dukascopy_cross_check`／`data.journal_errors`）ai_trader 2026-10-16：
  cnyes `api.cnyes.com/media/api/v1/newslist/category/<cat>?startAt=&endAt=&limit=30&page=N` 免金鑰、帶日期與個股標籤
  （headline 2012 起、tw_stock／us_stock／wd_stock 2015 起，約 0.7 秒一頁、一個類別一年約 8 分鐘）；同題 GDELT 這台 IP 429、
  FinMind 新聞無 token 400、Google News RSS 只存約 2 天。
- 抓到的「內文」只是裸網址或登入牆殼（IG/Threads 登出頁的選單字）不算讀過：長度門檻擋不住它，要比對頁面是否含
  真內容；讀不到就改用內建瀏覽器 `get_page_text` 或標 UNKNOWN（ai_trader owner-links 2026-10-12：73 項裡 63 項是殼）。
- 免金鑰世界總經第 1 層來源（ai_trader 2026-10-28 實測，`scripts/pull_world_macro.py`，commit ff5159dc6，332 區 2,353 序列）：
  FRED `fredgraph.csv?id=<id>`（一次一個 id，多 id 回 zip）、IMF WEO DataMapper `api/v1/<indicator>`（全經濟體 1980–2031）、
  World Bank api v2（`per_page=20000`，一指標一頁）、OECD SDMX（CLI 用 `DSD_STES@DF_CLI`，`format=csvfilewithlabels`）、
  BIS stats api v2（`WS_CBPOL` 政策利率 36 區含 TW）、ECB data-api（`FM.B.U2.EUR.4F.KR.MRR_FR.LEV`）。stooq 對每個代號都回
  robots 頁，不要路由過去。這些不需金鑰，`f1s-harvest.py api` 查不到是正常的（它只登記金鑰／API host）。
- 長錄音轉文字（ai_trader 2026-10-29，4 小時餐廳錄音，faster-whisper medium int8 CPU）：
  兩支不同手機的錄音先比 PCM（ffmpeg 解成 16k 單聲道逐點相減，max|A−B|=0 就是同源，只轉一支；sha256 不同、大小相同不代表不同聲音）。
  單程序 4 執行緒約 2.7 倍即時，8 程序並行加總卻沒有線性放大（記憶體頻寬飽和；run_log 24 塊、約 14,493 秒音訊花約 2.5 小時，
  每塊 234–6,992 秒不等），所以要快是切 10 分鐘塊、最需要的時段先跑、每塊逐段 flush JSONL，先交出要用的部分；開跑前照
  windows-runtime-pitfalls 先拿 load grant。講者分群：pyannote 管線要 HF token 不能離線，但快取的 `wespeaker-voxceleb-resnet34-LM`
  可離線在 CPU 載入；whisper 段落取 embedding 後 `AgglomerativeClustering` 用 cosine/average 會把約 90% 併成一群，
  `linkage="ward"`、`n_clusters=人數` 才分得開；基頻中位數猜性別（>165 Hz 女）只能標「推定」。
- 錄音／逐字稿要「統整、琢磨」別人說的話（操盤手、顧問、會議發言）時，交付物是逐條主張帳本，不是再一份摘要
  （ai_trader 2026-10-29：34 條，6 條被本 seat 已登記的回測否定、11 條事實成立、3 條純自述）：每條標講者、原句時間戳與
  evidence_status ∈ TESTED_POS／TESTED_NEG／FACT_OK／UNTESTED／SELF_REPORT／UNKNOWN；TESTED 要指向本 seat 的測試或收據，FACT 要指向
  能開的來源，自述與未測的不得寫成事實。講者由內容判定（聲紋分群會把一個人的話標到別人頭上，疑點回原音）；先找講話者自己
  數字互相矛盾的地方。對方推薦的平台／券商／供應商另列來源表，附主管機關態度、評分網站的 pay-to-rate 報導與投訴數，結論寫在
  使用者所在地的法律保護下。之後再有人引用這段錄音，直接用帳本的 evidence_status 回答。
  UNTESTED 而現有資料量得動的主張，用講者自己講的數字當預先登記門檻（supported_if 寫進收據、附 design_sha256）直接量：收據 JSON
  進該 seat 的 runtime/research/，結果回寫帳本該列，不另開 .md（ai_trader 505d100c6 scripts/research_voice_claims.py；
  runtime/research/voice_claims/report-20261030T194453Z.json：c6 台指 1 分鐘振幅中位數落 [70,80]、c23 四組外匯 D1 方向性）。
  同一套做法適用任何進來的語音訊息、會議錄音、聊天建議。先用 seat 手上已有的檔案結清，不為一條主張新拉資料；講者的數字要
  掃 seat 有的每個解析度（1／5／15／30／60 分）再判：判決只看他說的單位，但數字真正吻合的解析度寫進該列（ai_trader order #22：
  70–80 點是 60 分鐘中位數 78，不是 1 分鐘的 9，c6 仍 TESTED_NEG）。結清後仍 UNTESTED 的每列要寫「還缺什麼資料」（帳本 note 欄，
  例「需要 owner 實際標點位的資料集；目前沒有」），下次資料到了直接量，不必重讀錄音。
  回報第一句講使用者的結果帳本（成交／帳戶／實際產出）動了沒，研究判決只是附註（ztm-verify-before-done 「進度」規則）。
- 固定撈腳本的 User-Agent 用誠實的工具名（例 `ai_trader-research-pull/1.0`），不要裝成瀏覽器：只有 OS 字串、沒有其他瀏覽器
  標頭的假瀏覽器 UA 讓 FRED 讀取逾時、IMF 回 403，誠實 UA 兩者都 2 秒內回（ai_trader 2026-10-28，10 組 UA×端點）。

## 2026-10-15 修掉的搜尋問題（ai_ut、ai_trader 實用回報）

- DuckDuckGo 兩個後端都回 0 筆、Bing 回無關頁：改成 gemini 搜尋優先，抓取的關鍵字結果要和查詢有交集才保留。
- Bing `ck/a` 轉址沒解：已解成真網址。
- 「taifex.com」被當成「x.com」擋掉、`<header>` 被當成 `<head>` 刪掉整頁：期交所保證金表現在抓得到。
- `--json` 在 cp950 主控台崩潰、輸出混入記錄行：已改成 UTF-8、記錄改走 stderr，標準輸出只剩 JSON。

## 封鎖源的退路階梯（2026-10-20 實測，查人物／百科類時常遇到）

查百科、人物、事件背景時，單一來源常被擋，別因為第一條失敗就回報查無：

- 百度百科：`hk_media distill-url` 與 WebFetch 常回 403／安全驗證殼；改用內建瀏覽器 `get_page_text`（本回合這樣讀到嚴弘森、
  中新網 2014 汪正揚專訪全文）。
- 維基百科：直接猜的消歧義標題會 404（本回合 `汪正揚_(黑客)` 404）；改用 MediaWiki API 先搜標題再取全文——
  `https://zh.wikipedia.org/w/api.php?action=query&list=search&srsearch=<詞>&format=json`，再
  `action=query&prop=extracts&explaintext=1&titles=<命中標題>&redirects=1`。搜尋也可能把近音詞排到前面（本回合把
  「汪正揚」配到不相關條目），命中標題要先核對是不是同一個人再採用。
- DuckDuckGo／Gemini 搜尋整批回 0 或 429 時，Bing 網頁搜尋（內建瀏覽器開 `bing.com/search?q=`）通常仍可列出
  官方媒體原文連結；Bing 的 `ck/a` 轉址要用 `li.b_algo h2 a` 的 href 或頁面文字裡的真網址，別把轉址當來源。
- 原始影片的轉述會變形：本回合第二支影片把 METR／OpenAI 事件講成「700 個 AI 聯手攻擊人類系統」，但原文
  （metr.org 2026-08-26）說那是評測內 agent 想規避評分器、對單一平台 Hugging Face 的入侵，且多數規避並未成功。
  影片＝指標不是事實，load-bearing 的主張一律回官方原文核對後才寫（本段強化既有「結果是草稿」規則）。

## 驗收（2026-10-15 實測）

- `hk_media distill-url --search "微型臺指期貨 保證金 期交所 2026"`：7 秒，回傳來源網址與摘要；保證金 35,050 元和期交所數字一致。
- `image_ocr.py <截圖>`：正確讀出側欄標題。
- OmniRoute：健康，可路由 1102 個模型，只綁 127.0.0.1。

## Jev 車道：挑選／排序時用型別化問題，不用自由文字（2026-10-31）

F1S 的「Jev 只在挑選或排序時建議」有引擎了：`_skill/engines/jev_systemone.py`。它照 TypeSafe System One 的介面問
型別化問題——`choice`（選項索引＋每個選項的機率＋信心）、`score`（0–1＋信心）、`noul`（陳述為真的機率）——答案是結構
化 JSON，不產生文字。預設 `--provider pool` 在免費池上跑（`_llm.Pool.chat_for("extract", jsonmode=True)`，機率會正規化、
信心會夾在 0–1，缺答或壞 JSON 一律 `type:"unknown"`、不補造）；`--provider typesafe` 走真正的 Jev
（`POST https://api.typesafe.ai/v1/systemone`，模型釘 `jev-1.14.0`，輸入 $0.042/Mtok、輸出免費，無免費層），本機沒有
金鑰時回 UNKNOWN，不會偷換成池的答案；金鑰照 hk_keys token-onboard 上線，`--provider auto` 有鑰走 Jev、無鑰走池。
用法：要在幾個車道／候選／版本之間挑一個，或替一批候選排序時，先把現況寫成 state、把選項寫成 choice，讀回機率再決定；
機率是建議不是證據（F1S ④），verdict 仍要本回合證據。官方技能 `typesafe-jev`（typesafe-ai/skills，MIT）已過
fleet-skill-vet 的 SkillSpector 閘進 canon，寫 state／questions 的手法看它。
hub 既有的 Jev 顧問（`_harness/runtime/jev_skill_advisor.py`、`jev_phase_advisor.py`、`jev_turn_router.py`，2026-09-22 起）只認 TypeSafe 憑證、沒鑰就走本機路由；它們的 transport 可注入，`jev_systemone.pool_transport(request)` 用 TypeSafe 的線路格式回答，讓同一套顧問無鑰也能在免費池上建議（池答不出就 raise，顧問記 provider error，不補造）。
`python _skill/engines/jev_systemone.py probe` 看哪個 provider 可答；
`python _skill/engines/jev_systemone.py ask --state '{...}' --choice lane "a770|cpu|free pool" --noul idle "the machine is idle"`。
