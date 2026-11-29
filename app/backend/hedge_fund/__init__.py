"""AI 對沖基金（多位投資大師 agent 協作分析）— 移植自 virattt/ai-hedge-fund（MIT）。

這是一個獨立功能，不與聊天、RAG、Qdrant 共用任何流程；只共用 OpenAI 金鑰、
模型白名單與 token 配額。出處與授權見 third_party/ai-hedge-fund/。
規格見 specifications/hedge_fund_spec.md。

目錄對應上游 src/：
- agents/        19 位分析師 + risk_manager + portfolio_manager（原檔，只改 import 路徑）
- tools/api.py   Financial Datasets API（原檔；429 退避、timeout 改為網頁可用）
- data/          pydantic 資料模型（原檔）、快取（加上 LRU + TTL 上限）
- utils/         analysts（原檔）、api_key（原檔）、llm / progress（改寫，見各檔說明）
- graph/state.py AgentState（原檔）
- runner.py      取代上游 main.py 的 LangGraph 圖
- backtesting/   回測（engine 改寫，其餘原檔）
"""
