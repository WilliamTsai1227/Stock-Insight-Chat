"""執行流程：取代上游 `src/main.py` 的 LangGraph StateGraph。

上游的圖是：start → (所選分析師，平行) → risk_management_agent → portfolio_manager → END。
圖本身沒有條件分支或迴圈，所以這裡直接用 thread pool 重現同樣的拓樸，
不必為此把本專案的 langgraph 0.0.32 / langchain 0.1.x 升到上游要求的 0.2 / 0.3
（升級會連帶牽動 openai-agents、mcp，見 requirements.txt 註解）。

全部是同步函式（上游 agent 用 requests + pandas），由 API 層用 `asyncio.to_thread`
放到 worker thread 執行，不會卡住 event loop。
"""

from __future__ import annotations

import contextvars
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.messages import HumanMessage

from app.backend.hedge_fund.agents.portfolio_manager import portfolio_management_agent
from app.backend.hedge_fund.agents.risk_manager import risk_management_agent
from app.backend.hedge_fund.utils.analysts import ANALYST_CONFIG
from app.backend.hedge_fund.utils.progress import RunCancelled, current_run

_MAX_WORKERS = max(1, int(os.getenv("HEDGE_FUND_MAX_WORKERS", "4")))

RISK_AGENT_ID = "risk_management_agent"
PM_AGENT_ID = "portfolio_manager"


def to_jsonable(obj: Any) -> Any:
    """把 agent 輸出（可能含 numpy / pandas / datetime / NaN）轉成可 JSON 序列化的值。"""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if hasattr(obj, "item") and callable(obj.item):  # numpy scalar
        try:
            return to_jsonable(obj.item())
        except Exception:
            pass
    if hasattr(obj, "model_dump"):
        return to_jsonable(obj.model_dump())
    if hasattr(obj, "to_dict"):
        return to_jsonable(obj.to_dict())
    return str(obj)


def build_portfolio(tickers: Sequence[str], initial_cash: float, margin_requirement: float = 0.0) -> Dict[str, Any]:
    """與上游 main.py `__main__` 相同的空倉投組。"""
    return {
        "cash": float(initial_cash),
        "margin_requirement": float(margin_requirement),
        "margin_used": 0.0,
        "positions": {
            t: {"long": 0, "short": 0, "long_cost_basis": 0.0, "short_cost_basis": 0.0, "short_margin_used": 0.0}
            for t in tickers
        },
        "realized_gains": {t: {"long": 0.0, "short": 0.0} for t in tickers},
    }


def _run_analyst(key: str, state: Dict[str, Any]) -> str:
    agent_id = f"{key}_agent"
    ANALYST_CONFIG[key]["agent_func"](state, agent_id=agent_id)
    return agent_id


def run_hedge_fund(
    *,
    tickers: List[str],
    start_date: str,
    end_date: str,
    portfolio: Dict[str, Any],
    selected_analysts: List[str],
    emit_signals: bool = True,
) -> Dict[str, Any]:
    """跑一次完整流程，回傳 {"decisions", "analyst_signals"}（與上游 run_hedge_fund 相同形狀）。

    必須在 RunContext 下呼叫（`ctx.run(run_hedge_fund, ...)`）。
    `emit_signals=False` 給回測用：每天都推送 19 位分析師的完整理由太吵。
    """
    ctx = current_run()
    state: Dict[str, Any] = {
        "messages": [HumanMessage(content="Make trading decisions based on the provided data.")],
        "data": {
            "tickers": tickers,
            "portfolio": portfolio,
            "start_date": start_date,
            "end_date": end_date,
            "analyst_signals": {},
        },
        "metadata": {"show_reasoning": False, "model_name": ctx.model if ctx else None, "model_provider": "OpenAI"},
    }

    # 1. 分析師平行執行（上游：start_node → 每位分析師）
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, max(1, len(selected_analysts)))) as pool:
        futures = {
            pool.submit(contextvars.copy_context().run, _run_analyst, key, state): key
            for key in selected_analysts
        }
        try:
            for fut in as_completed(futures):
                key = futures[fut]
                agent_id = f"{key}_agent"
                try:
                    fut.result()
                except RunCancelled:
                    raise
                except Exception as e:  # 單一分析師失敗不拖垮整體
                    print(f"[HEDGE_FUND] analyst {key} failed: {type(e).__name__}: {e}")
                    if ctx:
                        ctx.emit("progress", {"agent": agent_id, "ticker": None, "status": "Error", "error": str(e)[:300]})
                    continue
                if ctx and emit_signals:
                    ctx.emit(
                        "analyst_done",
                        {"agent": agent_id, "key": key, "signals": to_jsonable(state["data"]["analyst_signals"].get(agent_id, {}))},
                    )
        except RunCancelled:
            for f in futures:
                f.cancel()
            raise

    if ctx:
        ctx.check_cancelled()

    # 2. 風控（上游：所有分析師 → risk_management_agent）
    risk_management_agent(state, agent_id=RISK_AGENT_ID)
    if ctx and emit_signals:
        ctx.emit("risk", {"agent": RISK_AGENT_ID, "data": to_jsonable(state["data"]["analyst_signals"].get(RISK_AGENT_ID, {}))})

    # 3. 投組經理（上游：risk → portfolio_manager → END）
    result = portfolio_management_agent(state, agent_id=PM_AGENT_ID)
    last = result["messages"][-1].content
    try:
        decisions = json.loads(last)
    except (json.JSONDecodeError, TypeError):
        decisions = {}

    return {
        "decisions": to_jsonable(decisions),
        "analyst_signals": to_jsonable(state["data"]["analyst_signals"]),
        "current_prices": to_jsonable(state["data"].get("current_prices", {})),
    }
