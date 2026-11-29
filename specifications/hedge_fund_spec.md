# AI 對沖基金（Hedge Fund）規格

移植自 [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund)（MIT，出處與修改清單見
[third_party/ai-hedge-fund/](../third_party/ai-hedge-fund/README.md)）。目前是**獨立功能**：
側欄「AI 對沖基金」進入，不與聊天、RAG、Qdrant、Postgres 業務表共用流程，只共用
OpenAI 金鑰、一般對話的模型白名單與 token 配額。產品如何整合尚未決定（見文末「待決事項」）。

## 1. 做什麼

1. **分析**：使用者選 1–5 檔美股與若干分析師 →
   19 位分析師平行分析（13 位投資大師人設 + 6 位量化）→ 風控經理依波動度與相關性算出每檔部位上限 →
   投組經理彙整訊號，在部位上限內給出 buy / sell / short / cover / hold 與股數。
2. **回測**：在一段區間內逐個交易日重跑上述流程、模擬成交，計算報酬、Sharpe、Sortino、最大回撤，並與 SPY 買進持有比較。

只產生模擬決策，不會下單。前端常駐免責聲明。

## 2. 架構

```
前端 hedge-fund.js ──POST (SSE)──▶ api/hedge_fund.py
                                     │ 驗證、單人單任務鎖、全站併發上限、配額 preflight
                                     │ asyncio.to_thread
                                     ▼
                                 hedge_fund/runner.py   (取代上游 LangGraph 圖)
                                     ├─ ThreadPool：所選分析師平行（agents/*.py，上游原檔）
                                     ├─ risk_manager（上游原檔）
                                     └─ portfolio_manager（上游原檔）
                                 agents ─▶ tools/api.py ─▶ Financial Datasets（美股）
                                        ─▶ utils/llm.py ─▶ OpenAI（JSON mode）
```

- **為什麼不用上游的 LangGraph**：上游需要 langgraph 0.2 / langchain 0.3；本專案釘在 0.0.32 / 0.1.x
  （升級會牽動 openai-agents、mcp，見 requirements.txt 註解）。上游的圖沒有分支或迴圈，用 thread pool 即可重現同樣拓樸。
- **執行緒與事件**：每次執行建立一個 `RunContext`（`utils/progress.py`），經 `contextvars` 傳到每個 agent thread。
  agent 呼叫的 `progress.update_status` 與 `call_llm` 介面與上游相同，事件以 `loop.call_soon_threadsafe` 送進 SSE queue。
- **取消**：前端斷線 → SSE 生產者被 cancel → `RunContext.cancel()`；agent 下一次回報進度或呼叫 LLM 時丟出 `RunCancelled`。
- **記憶體**：`hedge_fund` 套件（pandas + 21 支 agent）只在第一次呼叫 API 時才 import；財務資料快取有 LRU + TTL 上限。

## 3. API

| 方法 | 路徑 | 說明 |
|---|---|---|
| GET | `/api/hedge-fund/config` | 分析師清單（含中文名）、預設分析師、可選模型、上限、資料來源狀態 |
| POST | `/api/hedge-fund/runs` | 單次分析，SSE |
| POST | `/api/hedge-fund/backtests` | 回測，SSE |

請求本文（兩者相同；回測的 `analysts` 預設較少）：

```json
{ "tickers": ["AAPL","MSFT"], "analysts": ["warren_buffett","technical_analyst"],
  "start_date": "2026-01-01", "end_date": "2026-03-31",
  "initial_cash": 100000, "margin_requirement": 0, "model": "gpt-5.6-luna" }
```

SSE 事件：

| 事件 | runs | backtests | 內容 |
|---|---|---|---|
| `start` | ✓ | ✓ | 正規化後的參數（回測含交易日清單） |
| `progress` | ✓ | ✓ | `{agent, ticker, status, analysis?}` |
| `analyst_done` | ✓ | | `{agent, key, signals: {ticker: {signal, confidence, reasoning}}}` |
| `risk` | ✓ | | 每檔現價、部位上限、波動度、相關性 |
| `decisions` | ✓ | | `{ticker: {action, quantity, confidence, reasoning}}` |
| `day` | | ✓ | `{date, rows[], summary}` |
| `usage` | | ✓ | 目前累計 tokens |
| `done` | ✓ | ✓ | 完整結果 + `usage`；回測另有 `stopped_reason`（`quota` 表示額度用完提前結束） |
| `error` | ✓ | ✓ | `{message}` |

`reasoning` 對 LLM 型 agent 是字串（繁中），對量化型 agent（技術、基本面、估值…）是巢狀物件。

錯誤：參數不合 422；同一使用者已有任務 409；額度已滿 429。

## 4. 計費與限制

- 每次 LLM 回應的 usage 累加在 RunContext；分析結束時、回測每個交易日結束時入帳到
  `token_usage_logs`，`chat_id = NULL`，`caller = hedge_fund` / `hedge_fund_backtest`。
- 失敗或中途斷線仍入帳：等仍在跑的 worker thread 結束（最多 180 秒）後再結算。
- 回測每天結算後檢查額度，用完就提前結束（`stopped_reason = "quota"`）。
- 成本量級：一次分析約「分析師數 × 檔數 + 1」次 LLM 呼叫（部分量化分析師不呼叫 LLM）；回測再乘上交易日數。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `FINANCIAL_DATASETS_API_KEY` | 無 | 沒設時只能用 AAPL / GOOGL / MSFT / NVDA / TSLA |
| `HEDGE_FUND_MAX_TICKERS` | 5 | 一次最多檔數 |
| `HEDGE_FUND_MAX_RANGE_DAYS` | 366 | 分析資料區間上限 |
| `HEDGE_FUND_BACKTEST_MAX_DAYS` | 20 | 回測交易日上限 |
| `HEDGE_FUND_BACKTEST_MAX_ANALYSTS` | 6 | 回測分析師上限 |
| `HEDGE_FUND_MAX_CONCURRENT_RUNS` | 2 | 全站同時執行數 |
| `HEDGE_FUND_MAX_WORKERS` | 4 | 單次執行的分析師平行數 |
| `HEDGE_FUND_REASONING_EFFORT` | low | 依模型世代自動對齊（同一般對話） |
| `HEDGE_FUND_OUTPUT_LANGUAGE` | zh-TW | reasoning 的輸出語言；設 `en` 保留上游英文 |
| `HEDGE_FUND_LLM_TIMEOUT_SECONDS` | 90 | 單次 LLM 呼叫逾時 |
| `HEDGE_FUND_HTTP_TIMEOUT_SECONDS` | 30 | Financial Datasets 逾時 |
| `HEDGE_FUND_RATE_LIMIT_RETRIES` / `_DELAY_SECONDS` | 2 / 15 | 429 線性退避 |
| `HEDGE_FUND_CACHE_MAX_ENTRIES` / `_TTL_SECONDS` | 200 / 21600 | 每類資料快取上限 |

## 5. 前端

`app/frontend/js/hedge-fund.js`、`css/hedge-fund.css`，`index.html` 的 `#hedge-fund-view`。

- 分頁「分析」「回測」，共用代號、初始資金、模型與分析師選擇（偏好存在 localStorage `hedgeFund.prefs`）。
- 分析結果：每檔決策卡（動作、股數、信心、現價、部位上限、年化波動、多空共識條），以及分析師 × 代號的訊號矩陣（點一列展開理由）。
- 回測結果：指標卡、淨值折線（與初始資金比較）、每日決策表。
- 結果不存 DB，離開頁面不中斷執行，但重新整理後結果消失。
- 配色依台股慣例：看多／買進紅、看空／賣出綠。

## 6. 測試

`test/backend/test_hedge_fund.py`：假造 Financial Datasets 與 OpenAI，跑完整 19 位分析師流程、取消、回測、
LLM 降級、快取上限、參數驗證，以及兩個 SSE 端點（含入帳）。

## 7. 待決事項（產品整合）

- **台股**：資料層只有 Financial Datasets（美股）。要支援台股需替換 `tools/api.py`
  的 5 個函式（價格、財務指標、財報科目、內部人交易、新聞）為台股來源（如 FinMind／Zentra），
  `data/models.py` 的欄位可沿用。
- **結果保存**：目前不寫 DB；若要能回看或分享，需新增資料表。
- **與聊天整合**：可做成股市 Agent 的工具，或改寫為 `@巴菲特` 之類的 skill。
- **法遵**：輸出含「買進 N 股」等字樣，正式對外前需確認是否涉及投顧規範。
