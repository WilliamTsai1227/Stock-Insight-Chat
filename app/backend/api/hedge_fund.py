"""
AI 對沖基金 API（移植自 virattt/ai-hedge-fund，見 app/backend/hedge_fund/）
=========================================================================
多位投資大師 agent 平行分析美股 → 風控算部位上限 → 投組經理給出模擬交易決策；
以及逐日回測。獨立功能，不寫 DB（結果只經 SSE 回傳），只共用 token 配額。

- GET  /api/hedge-fund/config     分析師清單、可選模型、上限、資料來源狀態
- POST /api/hedge-fund/runs       執行一次分析（SSE）
- POST /api/hedge-fund/backtests  逐日回測（SSE）

SSE 事件：
  runs：      start → progress* / analyst_done* → risk → decisions → done
  backtests： start → progress* → day* → done
  任何階段出錯送 `error` 後結束；`usage` 在每次入帳後送出（目前累計 token）。

資料來源是 Financial Datasets（美股）；沒設 FINANCIAL_DATASETS_API_KEY 時只有
免費的幾檔可用，送其他代號會直接 422。規格見 specifications/hedge_fund_spec.md。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import date, timedelta
from typing import Any, AsyncIterator, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.backend.agent.general_chat import (
    GENERAL_CHAT_MODEL_CATALOG,
    _normalize_reasoning_effort,
    resolve_general_chat_model,
)
from app.backend.module.jwt import get_current_user_id
from app.backend.module.token_usage import record_token_usage
from app.backend.module.usage_quota import assert_preflight_llm_quota, fetch_quota_status

router = APIRouter(prefix="/api/hedge-fund", tags=["Hedge Fund"])


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


MAX_TICKERS = _env_int("HEDGE_FUND_MAX_TICKERS", 5)
MAX_RANGE_DAYS = _env_int("HEDGE_FUND_MAX_RANGE_DAYS", 366)
BACKTEST_MAX_DAYS = _env_int("HEDGE_FUND_BACKTEST_MAX_DAYS", 20)
BACKTEST_MAX_ANALYSTS = _env_int("HEDGE_FUND_BACKTEST_MAX_ANALYSTS", 6)
MAX_CONCURRENT_RUNS = max(1, _env_int("HEDGE_FUND_MAX_CONCURRENT_RUNS", 2))
REASONING_EFFORT = os.getenv("HEDGE_FUND_REASONING_EFFORT", "low").strip().lower()
OUTPUT_LANGUAGE = os.getenv("HEDGE_FUND_OUTPUT_LANGUAGE", "zh-TW").strip()
# Financial Datasets 不需 API key 即可查詢的代號（官方免費方案）
FREE_TICKERS = ("AAPL", "GOOGL", "MSFT", "NVDA", "TSLA")

_HEARTBEAT_SECONDS = 15
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")

# 每位使用者同時只能跑一個（分析或回測）；全站同時最多 MAX_CONCURRENT_RUNS 個
_active_runs: set[str] = set()
_run_slots = asyncio.Semaphore(MAX_CONCURRENT_RUNS)
_cleanup_tasks: set[asyncio.Task] = set()

# 分析師的中文名稱與一句話說明（上游 ANALYST_CONFIG 只有英文）
ANALYST_ZH: Dict[str, Dict[str, str]] = {
    "aswath_damodaran": {"name": "達摩達蘭", "tagline": "估值教父：故事 × 數字的紀律估值"},
    "ben_graham": {"name": "班傑明・葛拉漢", "tagline": "價值投資之父：只買有安全邊際的便宜貨"},
    "bill_ackman": {"name": "比爾・艾克曼", "tagline": "激進投資人：集中持股、推動改變"},
    "cathie_wood": {"name": "凱西・伍德", "tagline": "成長女王：押注顛覆式創新"},
    "charlie_munger": {"name": "查理・蒙格", "tagline": "理性思考者：好公司、合理價"},
    "michael_burry": {"name": "麥可・貝瑞", "tagline": "大賣空：逆向尋找深度價值"},
    "mohnish_pabrai": {"name": "莫尼斯・帕伯萊", "tagline": "Dhandho：低風險、高報酬的翻倍機會"},
    "nassim_taleb": {"name": "納西姆・塔雷伯", "tagline": "黑天鵝：尾部風險、反脆弱、不對稱報酬"},
    "peter_lynch": {"name": "彼得・林區", "tagline": "十倍股獵人：買你看得懂的公司"},
    "phil_fisher": {"name": "菲利普・費雪", "tagline": "閒聊法：深入研究管理層與產品"},
    "rakesh_jhunjhunwala": {"name": "拉克什・瓊瓊瓦拉", "tagline": "印度大牛：總經視角找高成長"},
    "stanley_druckenmiller": {"name": "史丹利・朱肯米勒", "tagline": "總經大師：尋找不對稱機會"},
    "warren_buffett": {"name": "華倫・巴菲特", "tagline": "奧馬哈先知：護城河與合理價格"},
    "technical_analyst": {"name": "技術分析師", "tagline": "趨勢、均值回歸、動能、波動度"},
    "fundamentals_analyst": {"name": "基本面分析師", "tagline": "獲利能力、成長、財務體質、估值比率"},
    "growth_analyst": {"name": "成長分析師", "tagline": "成長趨勢與估值"},
    "news_sentiment_analyst": {"name": "新聞情緒分析師", "tagline": "以 LLM 判讀近期新聞情緒"},
    "sentiment_analyst": {"name": "市場情緒分析師", "tagline": "內部人交易＋新聞情緒"},
    "valuation_analyst": {"name": "估值分析師", "tagline": "DCF、業主盈餘、EV/EBITDA、剩餘收益"},
}

DEFAULT_ANALYSTS = ["warren_buffett", "ben_graham", "peter_lynch", "fundamentals_analyst", "technical_analyst", "valuation_analyst"]


def _analyst_config() -> Dict[str, Dict[str, Any]]:
    # 延遲 import：hedge_fund 會載入 pandas 與 21 支 agent，沒用到這個功能就不佔記憶體
    from app.backend.hedge_fund.utils.analysts import ANALYST_CONFIG

    return ANALYST_CONFIG


def _data_key_configured() -> bool:
    return bool(os.getenv("FINANCIAL_DATASETS_API_KEY", "").strip())


# ─────────────────────────────────────────────────────────────
# SSE（與 deep_research 相同：queue + 心跳；前端斷線時取消生產者）
# ─────────────────────────────────────────────────────────────
def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _stream_with_heartbeat(produce: Any) -> AsyncIterator[str]:
    queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
    task = asyncio.create_task(produce(queue))
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            yield item
    finally:
        if not task.done():
            task.cancel()


def _sse_response(produce: Any) -> StreamingResponse:
    return StreamingResponse(
        _stream_with_heartbeat(produce),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _spawn_cleanup(coro) -> None:
    task = asyncio.create_task(coro)
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)


# ─────────────────────────────────────────────────────────────
# 請求驗證
# ─────────────────────────────────────────────────────────────
class RunRequest(BaseModel):
    tickers: List[str] = Field(..., min_length=1)
    analysts: List[str] = Field(default_factory=lambda: list(DEFAULT_ANALYSTS))
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    initial_cash: float = Field(100_000.0, gt=0, le=1_000_000_000)
    margin_requirement: float = Field(0.0, ge=0, le=1)
    model: Optional[str] = None


def _validate_tickers(raw: List[str]) -> List[str]:
    tickers: List[str] = []
    for t in raw:
        sym = (t or "").strip().upper()
        if not sym:
            continue
        if not _TICKER_RE.match(sym):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"股票代號格式不正確：{t}")
        if sym not in tickers:
            tickers.append(sym)
    if not tickers:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "請至少輸入一檔股票代號")
    if len(tickers) > MAX_TICKERS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"一次最多 {MAX_TICKERS} 檔")
    if not _data_key_configured():
        locked = [t for t in tickers if t not in FREE_TICKERS]
        if locked:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"尚未設定 Financial Datasets API key，目前只能分析 {'、'.join(FREE_TICKERS)}（不支援：{'、'.join(locked)}）",
            )
    return tickers


def _validate_analysts(raw: List[str], limit: Optional[int] = None) -> List[str]:
    config = _analyst_config()
    picked: List[str] = []
    for key in raw:
        if key not in config:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"未知的分析師：{key}")
        if key not in picked:
            picked.append(key)
    if not picked:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "請至少選一位分析師")
    if limit is not None and len(picked) > limit:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"回測最多選 {limit} 位分析師（每個交易日都要全部跑一次）")
    return sorted(picked, key=lambda k: config[k]["order"])


def _validate_dates(start: Optional[str], end: Optional[str], *, default_days: int, max_days: int) -> tuple[str, str]:
    today = date.today()
    try:
        end_d = date.fromisoformat(end) if end else today
        start_d = date.fromisoformat(start) if start else end_d - timedelta(days=default_days)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "日期需為 YYYY-MM-DD")
    if end_d > today:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "結束日不可晚於今天")
    if start_d >= end_d:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "開始日需早於結束日")
    if (end_d - start_d).days > max_days:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"區間最長 {max_days} 天")
    return start_d.isoformat(), end_d.isoformat()


def _resolve_model(requested: Optional[str]) -> str:
    if requested and requested not in GENERAL_CHAT_MODEL_CATALOG:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"不支援的模型：{requested}")
    return resolve_general_chat_model(requested)


def _acquire_user_slot(user_key: str) -> None:
    # 檢查與佔位之間不能有 await（見 deep_research.create_research_run）
    if user_key in _active_runs:
        raise HTTPException(status.HTTP_409_CONFLICT, "您已有一個對沖基金分析正在執行，請等它完成或先停止。")
    _active_runs.add(user_key)


# ─────────────────────────────────────────────────────────────
# 執行共用：RunContext、用量入帳、取消後清理
# ─────────────────────────────────────────────────────────────
class _Run:
    """把同步 agent 的事件橋接到 asyncio queue，並負責用量入帳。"""

    def __init__(self, *, user_id: UUID, model: str, queue: asyncio.Queue, caller: str) -> None:
        from app.backend.hedge_fund.utils.progress import RunContext

        self.user_id = user_id
        self.model = model
        self.queue = queue
        self.caller = caller
        self.total_tokens = 0
        loop = asyncio.get_running_loop()

        def emit(event: str, data: Dict[str, Any]) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, _sse(event, data))

        self.ctx = RunContext(
            emit=emit,
            model=model,
            reasoning_effort=_normalize_reasoning_effort(model, REASONING_EFFORT),
            output_language=OUTPUT_LANGUAGE,
        )

    async def in_thread(self, fn, *args, **kwargs):
        return await asyncio.to_thread(self.ctx.run, fn, *args, **kwargs)

    async def settle(self) -> None:
        """把目前累積的 token 入帳（扣配額 + 寫 token_usage_logs）。"""
        for model, (p, c) in self.ctx.drain_usage().items():
            await record_token_usage(
                user_id=self.user_id, chat_id=None, message_id=None,
                model_name=model, prompt_tokens=p, completion_tokens=c, caller=self.caller,
            )
            self.total_tokens += p + c

    async def quota_exceeded(self) -> bool:
        used, limit, _, _ = await fetch_quota_status(self.user_id)
        return used >= limit

    async def final_settle_after_threads(self) -> None:
        """斷線時 worker thread 可能還在跑最後一個 LLM 呼叫；等它停下再入帳，避免漏記。"""
        self.ctx.cancel()
        await asyncio.to_thread(self.ctx.wait_idle, 180)
        await self.settle()


# ─────────────────────────────────────────────────────────────
# 1. 設定
# ─────────────────────────────────────────────────────────────
@router.get("/config")
async def get_hedge_fund_config(_user_id: UUID = Depends(get_current_user_id)):
    config = await asyncio.to_thread(_analyst_config)
    analysts = [
        {
            "key": key,
            "display_name": c["display_name"],
            "name_zh": ANALYST_ZH.get(key, {}).get("name", c["display_name"]),
            "tagline": ANALYST_ZH.get(key, {}).get("tagline", c["description"]),
            "description": c["description"],
            "investing_style": c["investing_style"],
            "kind": "quant" if key.endswith("_analyst") else "persona",
            "order": c["order"],
        }
        for key, c in sorted(config.items(), key=lambda kv: kv[1]["order"])
    ]
    return {
        "status": "success",
        "data": {
            "analysts": analysts,
            "default_analysts": DEFAULT_ANALYSTS,
            "models": [{"id": mid, **meta} for mid, meta in GENERAL_CHAT_MODEL_CATALOG.items()],
            "default_model": resolve_general_chat_model(None),
            "limits": {
                "max_tickers": MAX_TICKERS,
                "max_range_days": MAX_RANGE_DAYS,
                "backtest_max_days": BACKTEST_MAX_DAYS,
                "backtest_max_analysts": BACKTEST_MAX_ANALYSTS,
            },
            "data_source": {
                "name": "Financial Datasets",
                "market": "US",
                "api_key_configured": _data_key_configured(),
                "free_tickers": list(FREE_TICKERS),
            },
        },
    }


# ─────────────────────────────────────────────────────────────
# 2. 單次分析
# ─────────────────────────────────────────────────────────────
@router.post("/runs")
async def create_hedge_fund_run(body: RunRequest, user_id: UUID = Depends(get_current_user_id)):
    tickers = _validate_tickers(body.tickers)
    analysts = _validate_analysts(body.analysts)
    start_date, end_date = _validate_dates(body.start_date, body.end_date, default_days=90, max_days=MAX_RANGE_DAYS)
    model = _resolve_model(body.model)

    user_key = str(user_id)
    _acquire_user_slot(user_key)
    try:
        await assert_preflight_llm_quota(user_id)
    except BaseException:
        _active_runs.discard(user_key)
        raise

    async def produce(queue: asyncio.Queue) -> None:
        run: Optional[_Run] = None
        finished = False
        try:
            async with _run_slots:
                from app.backend.hedge_fund.runner import build_portfolio, run_hedge_fund

                run = _Run(user_id=user_id, model=model, queue=queue, caller="hedge_fund")
                await queue.put(_sse("start", {
                    "tickers": tickers, "analysts": analysts, "start_date": start_date,
                    "end_date": end_date, "model": model,
                }))
                result = await run.in_thread(
                    run_hedge_fund,
                    tickers=tickers,
                    start_date=start_date,
                    end_date=end_date,
                    portfolio=build_portfolio(tickers, body.initial_cash, body.margin_requirement),
                    selected_analysts=analysts,
                )
                await run.settle()
                await queue.put(_sse("decisions", result["decisions"]))
                await queue.put(_sse("done", {**result, "usage": {"total_tokens": run.total_tokens}}))
                finished = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[HEDGE_FUND] run failed user={user_key}: {type(e).__name__}: {e}")
            await queue.put(_sse("error", {"message": "分析過程發生錯誤，請稍後再試。"}))
        finally:
            _active_runs.discard(user_key)
            if run is not None and not finished:
                # 失敗或斷線：OpenAI 一樣收錢，仍要入帳（理由同 deep_research）
                _spawn_cleanup(run.final_settle_after_threads())
            queue.put_nowait(None)  # 無上限 queue，不會阻塞；被 cancel 時也不能 await

    return _sse_response(produce)


# ─────────────────────────────────────────────────────────────
# 3. 回測
# ─────────────────────────────────────────────────────────────
class BacktestRequest(RunRequest):
    analysts: List[str] = Field(default_factory=lambda: ["warren_buffett", "technical_analyst", "fundamentals_analyst"])


@router.post("/backtests")
async def create_hedge_fund_backtest(body: BacktestRequest, user_id: UUID = Depends(get_current_user_id)):
    tickers = _validate_tickers(body.tickers)
    analysts = _validate_analysts(body.analysts, limit=BACKTEST_MAX_ANALYSTS)
    # 營業日上限換算成日曆日（約 7/5），精確的營業日數在下面再檢查一次
    start_date, end_date = _validate_dates(
        body.start_date, body.end_date,
        default_days=14, max_days=int(BACKTEST_MAX_DAYS * 7 / 5) + 4,
    )
    model = _resolve_model(body.model)

    from app.backend.hedge_fund.backtesting.engine import WebBacktest

    engine = WebBacktest(
        tickers=tickers, start_date=start_date, end_date=end_date,
        initial_capital=body.initial_cash, margin_requirement=body.margin_requirement,
        selected_analysts=analysts,
    )
    days = engine.business_days()
    if len(days) > BACKTEST_MAX_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"回測最多 {BACKTEST_MAX_DAYS} 個交易日（目前 {len(days)} 天）")

    user_key = str(user_id)
    _acquire_user_slot(user_key)
    try:
        await assert_preflight_llm_quota(user_id)
    except BaseException:
        _active_runs.discard(user_key)
        raise

    async def produce(queue: asyncio.Queue) -> None:
        run: Optional[_Run] = None
        finished = False
        try:
            async with _run_slots:
                run = _Run(user_id=user_id, model=model, queue=queue, caller="hedge_fund_backtest")
                await queue.put(_sse("start", {
                    "tickers": tickers, "analysts": analysts, "start_date": start_date,
                    "end_date": end_date, "model": model, "days": days,
                }))
                await queue.put(_sse("progress", {"agent": "backtest", "ticker": None, "status": "預先抓取歷史資料"}))
                await run.in_thread(engine.prefetch)

                stopped_reason = None
                for i, day in enumerate(days):
                    await queue.put(_sse("progress", {"agent": "backtest", "ticker": None, "status": f"{day}（{i + 1}/{len(days)}）"}))
                    day_result = await run.in_thread(engine.step, day)
                    await run.settle()
                    if day_result:
                        await queue.put(_sse("day", day_result))
                    await queue.put(_sse("usage", {"total_tokens": run.total_tokens}))
                    if i < len(days) - 1 and await run.quota_exceeded():
                        stopped_reason = "quota"
                        break

                result = await run.in_thread(engine.result)
                await queue.put(_sse("done", {**result, "stopped_reason": stopped_reason, "usage": {"total_tokens": run.total_tokens}}))
                finished = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[HEDGE_FUND] backtest failed user={user_key}: {type(e).__name__}: {e}")
            await queue.put(_sse("error", {"message": "回測過程發生錯誤，請稍後再試。"}))
        finally:
            _active_runs.discard(user_key)
            if run is not None and not finished:
                _spawn_cleanup(run.final_settle_after_threads())
            queue.put_nowait(None)  # 無上限 queue，不會阻塞；被 cancel 時也不能 await

    return _sse_response(produce)
