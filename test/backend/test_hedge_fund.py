"""AI 對沖基金（移植自 virattt/ai-hedge-fund）：完整流程、取消、回測、LLM 降級、快取上限、API 驗證。

外部依賴全部假造：Financial Datasets 走假的 requests，OpenAI 走假的 client。
"""

import json
import re
from datetime import date, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest
from fastapi import HTTPException

from app.backend.hedge_fund.data.models import FinancialMetrics
from app.backend.hedge_fund.utils import llm as hf_llm
from app.backend.hedge_fund.utils.analysts import ANALYST_CONFIG
from app.backend.hedge_fund.utils.progress import RunCancelled, RunContext

TICKERS = ["AAPL", "MSFT"]


# ── 假的 Financial Datasets ─────────────────────────────────────────

class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _prices(ticker, start, end):
    days = pd.date_range(start, end, freq="B")
    base = 100 + (sum(map(ord, ticker)) % 50)
    return [
        {"open": base + i, "close": base + i * 1.01 + (i % 3), "high": base + i + 2, "low": base + i - 2,
         "volume": 1_000_000 + i * 1000, "time": d.strftime("%Y-%m-%dT00:00:00Z")}
        for i, d in enumerate(days)
    ]


def _metrics(ticker, limit, end):
    out = []
    for i in range(limit):
        row = {name: 0.12 + i * 0.01 for name in FinancialMetrics.model_fields}
        row.update(ticker=ticker, period="ttm", currency="USD",
                   report_period=(date.fromisoformat(end) - timedelta(days=90 * i)).isoformat(),
                   market_cap=2.5e12, enterprise_value=2.6e12, earnings_per_share=6.0 - i * 0.2,
                   book_value_per_share=4.0, free_cash_flow_per_share=6.5)
        out.append(row)
    return out


def _line_items(ticker, items, limit, end):
    rows = []
    for i in range(limit):
        row = {"ticker": ticker, "period": "ttm", "currency": "USD",
               "report_period": (date.fromisoformat(end) - timedelta(days=90 * i)).isoformat()}
        for j, name in enumerate(items):
            row[name] = 1e9 * (1 + j * 0.1) * (1 - i * 0.03)
        row["outstanding_shares"] = 1.5e10
        rows.append(row)
    return rows


def _fake_get(url, headers=None, timeout=None):
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    path = urlparse(url).path
    t = q.get("ticker", "AAPL")
    if path.startswith("/prices"):
        return _Resp({"ticker": t, "prices": _prices(t, q["start_date"], q["end_date"])})
    if path.startswith("/financial-metrics"):
        return _Resp({"financial_metrics": _metrics(t, int(q.get("limit", 10)), q["report_period_lte"])})
    if path.startswith("/insider-trades"):
        return _Resp({"insider_trades": [
            {"ticker": t, "issuer": t, "name": "X", "title": "CEO", "is_board_director": True,
             "transaction_date": "2026-01-02", "transaction_shares": -100.0 if i % 2 else 200.0,
             "transaction_price_per_share": 100.0, "transaction_value": 1e4,
             "shares_owned_before_transaction": 1e5, "shares_owned_after_transaction": 1e5,
             "security_title": "Common", "filing_date": "2026-01-03"} for i in range(5)]})
    if path.startswith("/news"):
        return _Resp({"news": [
            {"ticker": t, "title": f"{t} news {i}", "source": "wire", "date": "2026-01-05",
             "url": "https://example.com", "sentiment": ["positive", "negative", "neutral"][i % 3]} for i in range(6)]})
    if path.startswith("/company/facts"):
        return _Resp({"company_facts": {"ticker": t, "name": t, "market_cap": 2.5e12}})
    return _Resp({}, 404)


def _fake_post(url, headers=None, json=None, timeout=None):
    body = json or {}
    t = body["tickers"][0]
    return _Resp({"search_results": _line_items(t, body["line_items"], body.get("limit", 10), body["end_date"])})


# ── 假的 OpenAI ─────────────────────────────────────────────────────

class _FakeCompletions:
    def __init__(self, tickers, bad=False):
        self.tickers = tickers
        self.bad = bad
        self.calls = []

    def create(self, *, model, messages, **kwargs):
        self.calls.append({"model": model, "messages": messages, **kwargs})
        schema_msg = messages[-1]["content"]
        if self.bad:
            content = "not json at all"
        elif '"decisions"' in schema_msg:
            content = json.dumps({"decisions": {
                t: {"action": "buy", "quantity": 1, "confidence": 80, "reasoning": "測試買進"} for t in self.tickers}})
        else:
            content = json.dumps({"signal": "bullish", "confidence": 70, "reasoning": "測試理由"})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
        )


@pytest.fixture
def fake_world(monkeypatch):
    from app.backend.hedge_fund.data.cache import get_cache
    from app.backend.hedge_fund.tools import api as hf_api

    cache = get_cache()
    for store in vars(cache).values():
        store.clear()
    monkeypatch.setattr(hf_api.requests, "get", _fake_get)
    monkeypatch.setattr(hf_api.requests, "post", _fake_post)
    completions = _FakeCompletions(TICKERS)
    monkeypatch.setattr(hf_llm, "_get_client", lambda: SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    return completions


def _ctx():
    events = []
    ctx = RunContext(emit=lambda e, d: events.append((e, d)), model="gpt-5.6-luna", reasoning_effort="low")
    return ctx, events


# ── 完整流程 ───────────────────────────────────────────────────────

def test_full_pipeline_runs_all_analysts(fake_world):
    from app.backend.hedge_fund.runner import build_portfolio, run_hedge_fund

    ctx, events = _ctx()
    analysts = list(ANALYST_CONFIG)
    result = ctx.run(
        run_hedge_fund,
        tickers=TICKERS, start_date="2026-01-01", end_date="2026-03-31",
        portfolio=build_portfolio(TICKERS, 100_000), selected_analysts=analysts,
    )

    # 每位分析師、風控都有輸出，且兩檔都有決策
    for key in analysts:
        sig = result["analyst_signals"][f"{key}_agent"]
        assert set(sig) == set(TICKERS), key
        assert sig["AAPL"]["signal"] in {"bullish", "bearish", "neutral"}
    assert set(result["analyst_signals"]["risk_management_agent"]) >= set(TICKERS)
    for t in TICKERS:
        assert result["decisions"][t]["action"] in {"buy", "sell", "short", "cover", "hold"}

    done = [d["key"] for e, d in events if e == "analyst_done"]
    assert sorted(done) == sorted(analysts)
    assert any(e == "risk" for e, _ in events)
    json.dumps(result)  # 整包可序列化（numpy / NaN 都已轉換）
    json.dumps([d for _, d in events])

    usage = ctx.drain_usage()
    assert usage["gpt-5.6-luna"][0] > 0
    assert ctx.drain_usage() == {}  # drain 會歸零

    call = fake_world.calls[0]
    assert call["response_format"] == {"type": "json_object"}
    assert call["reasoning_effort"] == "low"
    assert "Traditional Chinese" in call["messages"][-1]["content"]


def test_cancelled_run_raises(fake_world):
    from app.backend.hedge_fund.runner import build_portfolio, run_hedge_fund

    ctx, _ = _ctx()
    ctx.cancel()
    with pytest.raises(RunCancelled):
        ctx.run(run_hedge_fund, tickers=["AAPL"], start_date="2026-01-01", end_date="2026-03-31",
                portfolio=build_portfolio(["AAPL"], 1000), selected_analysts=["warren_buffett"])
    assert ctx.wait_idle(1)


def test_backtest_steps_and_result(fake_world):
    from app.backend.hedge_fund.backtesting.engine import WebBacktest

    ctx, _ = _ctx()
    bt = WebBacktest(tickers=TICKERS, start_date="2026-03-02", end_date="2026-03-06",
                     initial_capital=100_000, margin_requirement=0.0, selected_analysts=["technical_analyst"])
    days = bt.business_days()
    assert days == ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-05", "2026-03-06"]
    ctx.run(bt.prefetch)
    outs = [ctx.run(bt.step, d) for d in days]
    outs = [o for o in outs if o]
    assert outs, "至少要有一天成功"
    assert {r["ticker"] for r in outs[0]["rows"]} == set(TICKERS)
    assert outs[0]["rows"][0]["action"] == "buy"

    result = ctx.run(bt.result)
    assert len(result["values"]) == len(outs) + 1
    assert result["final_value"] > 0
    json.dumps(result)


# ── LLM 降級 ───────────────────────────────────────────────────────

def test_llm_falls_back_to_default_on_bad_json(monkeypatch):
    from app.backend.hedge_fund.agents.warren_buffett import WarrenBuffettSignal

    completions = _FakeCompletions(TICKERS, bad=True)
    monkeypatch.setattr(hf_llm, "_get_client", lambda: SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    ctx, _ = _ctx()
    out = ctx.run(hf_llm.call_llm, "hi", WarrenBuffettSignal, agent_name="x",
                  default_factory=lambda: WarrenBuffettSignal(signal="neutral", confidence=0, reasoning="default"))
    assert out.reasoning == "default"
    assert len(completions.calls) == 3


def test_extract_json_from_wrapped_text():
    assert hf_llm.extract_json_from_response('好的：{"a": 1} 結束') == {"a": 1}
    assert hf_llm.extract_json_from_response('```json\n{"b": 2}\n```') == {"b": 2}


# ── 快取上限 ───────────────────────────────────────────────────────

def test_cache_is_bounded():
    from app.backend.hedge_fund.data.cache import _BoundedStore

    store = _BoundedStore(max_entries=3, ttl=60)
    for i in range(5):
        store[f"k{i}"] = [i]
    assert store.get("k0") is None and store.get("k4") == [4]
    expired = _BoundedStore(max_entries=3, ttl=-1)
    expired["a"] = [1]
    assert expired.get("a") is None


# ── API 驗證 ───────────────────────────────────────────────────────

def test_ticker_validation(monkeypatch):
    from app.backend.api import hedge_fund as api

    monkeypatch.delenv("FINANCIAL_DATASETS_API_KEY", raising=False)
    assert api._validate_tickers([" aapl", "MSFT", "AAPL"]) == ["AAPL", "MSFT"]
    for bad in (["AMD"], ["aa pl"], [""], ["AAPL"] * 0 + list("ABCDEF")):
        with pytest.raises(HTTPException) as exc:
            api._validate_tickers(bad)
        assert exc.value.status_code == 422
    monkeypatch.setenv("FINANCIAL_DATASETS_API_KEY", "k")
    assert api._validate_tickers(["AMD", "BRK.B"]) == ["AMD", "BRK.B"]


def test_analyst_and_date_validation():
    from app.backend.api import hedge_fund as api

    assert api._validate_analysts(["valuation_analyst", "warren_buffett"]) == ["warren_buffett", "valuation_analyst"]
    with pytest.raises(HTTPException):
        api._validate_analysts(["nobody"])
    with pytest.raises(HTTPException):
        api._validate_analysts(list(ANALYST_CONFIG), limit=6)

    s, e = api._validate_dates(None, "2026-03-31", default_days=90, max_days=366)
    assert (s, e) == ("2025-12-31", "2026-03-31")
    for bad in (("2026-03-31", "2026-01-01"), ("2020-01-01", "2026-01-01"), ("x", None),
                (None, (date.today() + timedelta(days=1)).isoformat())):
        with pytest.raises(HTTPException):
            api._validate_dates(*bad, default_days=90, max_days=366)


def test_every_analyst_has_chinese_label():
    from app.backend.api import hedge_fund as api

    assert set(api.ANALYST_ZH) == set(ANALYST_CONFIG)
    assert set(api.DEFAULT_ANALYSTS) <= set(ANALYST_CONFIG)
    assert re.fullmatch(r"[A-Z, ]+", ", ".join(api.FREE_TICKERS))


# ── SSE 端點（DB／配額／登入以假物件替換）─────────────────────────────

def _parse_sse(text):
    out = []
    for block in text.split("\n\n"):
        lines = [l for l in block.split("\n") if l and not l.startswith(":")]
        if not lines:
            continue
        ev = next(l[7:] for l in lines if l.startswith("event: "))
        data = json.loads(next(l[6:] for l in lines if l.startswith("data: ")))
        out.append((ev, data))
    return out


@pytest.fixture
def api_app(monkeypatch, fake_world):
    import uuid
    from fastapi import FastAPI
    from app.backend.api import hedge_fund as api
    from app.backend.module.jwt import get_current_user_id

    recorded = []

    async def _quota_ok(_uid):
        return None

    async def _record(**kw):
        recorded.append(kw)

    async def _status(_uid):
        return (0, 10**9, "free", None)

    monkeypatch.setattr(api, "assert_preflight_llm_quota", _quota_ok)
    monkeypatch.setattr(api, "record_token_usage", _record)
    monkeypatch.setattr(api, "fetch_quota_status", _status)
    monkeypatch.delenv("FINANCIAL_DATASETS_API_KEY", raising=False)
    app = FastAPI()
    app.include_router(api.router)
    uid = uuid.uuid4()
    app.dependency_overrides[get_current_user_id] = lambda: uid
    return app, recorded


async def test_runs_endpoint_streams_and_bills(api_app):
    import httpx

    app, recorded = api_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        cfg = (await client.get("/api/hedge-fund/config")).json()["data"]
        assert len(cfg["analysts"]) == 19 and cfg["data_source"]["api_key_configured"] is False

        res = await client.post("/api/hedge-fund/runs", json={
            "tickers": ["AAPL"], "analysts": ["warren_buffett", "technical_analyst"],
            "end_date": "2026-03-31", "model": "gpt-5.6-luna"})
        assert res.status_code == 200
        events = _parse_sse(res.text)
        names = [e for e, _ in events]
        assert names[0] == "start" and names[-1] == "done"
        assert names.count("analyst_done") == 2 and "risk" in names and "decisions" in names
        done = events[-1][1]
        assert done["decisions"]["AAPL"]["action"] == "buy"
        assert done["usage"]["total_tokens"] > 0
        assert recorded and recorded[0]["caller"] == "hedge_fund" and recorded[0]["chat_id"] is None

        bad = await client.post("/api/hedge-fund/runs", json={"tickers": ["AMD"]})
        assert bad.status_code == 422


async def test_backtests_endpoint_streams_days(api_app):
    import httpx

    app, recorded = api_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        res = await client.post("/api/hedge-fund/backtests", json={
            "tickers": ["AAPL"], "analysts": ["technical_analyst"],
            "start_date": "2026-03-02", "end_date": "2026-03-04"})
        events = _parse_sse(res.text)
        names = [e for e, _ in events]
        assert names[0] == "start" and names[-1] == "done", names
        assert names.count("day") >= 1
        assert events[-1][1]["stopped_reason"] is None
        assert {r["caller"] for r in recorded} == {"hedge_fund_backtest"}

        too_long = await client.post("/api/hedge-fund/backtests", json={
            "tickers": ["AAPL"], "start_date": "2026-01-01", "end_date": "2026-02-15"})
        assert too_long.status_code == 422
