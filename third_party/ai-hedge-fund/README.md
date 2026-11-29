# AI Hedge Fund — 授權與出處

`app/backend/hedge_fund/` 移植自 [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund)，
授權為 MIT License，全文（含著作權聲明）見同層 [`LICENSE`](LICENSE)。

來源 commit：`7bacd09a93cf199e0514c7f701c3022e280bbb37`（2026-09-19，取自 fork `iinoshirozheng/ai-hedge-fund`）。

## 沿用原檔（只改 import 路徑 `src.` → `app.backend.hedge_fund.`）

- `agents/*.py`：19 位分析師、`risk_manager.py`、`portfolio_manager.py`
- `data/models.py`、`graph/state.py`、`utils/analysts.py`、`utils/api_key.py`
- `backtesting/`：`types.py`、`portfolio.py`、`trader.py`、`metrics.py`、`valuation.py`、`benchmarks.py`、`controller.py`

## 修改或改寫

| 檔案 | 修改 |
|---|---|
| `tools/api.py` | 429 退避由 60s 起跳改為可設定（預設 15s、2 次）、可被取消；加 HTTP timeout；`print` 改 logger |
| `data/cache.py` | 無上限 dict → LRU + TTL（backend 記憶體上限 640m） |
| `utils/llm.py` | LangChain 多供應商 → OpenAI SDK JSON mode；用量計入本專案配額；reasoning 改繁中輸出 |
| `utils/progress.py` | rich 終端機表格 → 依執行緒 context 推送 SSE 事件，支援取消 |
| `runner.py` | 取代 `src/main.py` 的 LangGraph 圖（同樣拓樸，以 thread pool 實作） |
| `backtesting/engine.py` | 一次跑完並列印 → 逐日 `step()`，回傳結構化結果 |

## 未移植

- `app/`（上游的 React Flow 前端與 SQLAlchemy 後端）：改用本專案的前端區塊與 API。
- `src/cli`、`src/utils/display.py`、`visualize.py`、`ollama.py`、`docker.py`：CLI 專用。
- `src/llm/models.py`：多供應商模型清單；本專案只開放白名單內的 OpenAI 模型。
- `v2/`：上游標示為開發中、尚未整合進主程式。
