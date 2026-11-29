"""回測引擎（改寫自上游 src/backtesting/engine.py）。

邏輯與上游 BacktestEngine.run_backtest 一致：逐個營業日用前一個月的資料跑一次完整
分析流程、依決策下單、估值、更新績效指標，並與 SPY 買進持有比較。

差異：
- 上游是一個 `run_backtest()` 跑到底、每天把整張表 print 到終端機；這裡拆成
  `prefetch()` + `step(date)`，由 API 層逐日驅動 —— 每天結束就推一筆 SSE、
  結算一次 token、檢查一次額度，使用者也能中途停止。
- 每日輸出改成結構化 dict（上游是給 tabulate 的字串列）。
- Portfolio / TradeExecutor / 績效計算 / 估值 / benchmark 沿用上游原檔。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd
from dateutil.relativedelta import relativedelta

from app.backend.hedge_fund.backtesting.benchmarks import BenchmarkCalculator
from app.backend.hedge_fund.backtesting.controller import AgentController
from app.backend.hedge_fund.backtesting.metrics import PerformanceMetricsCalculator
from app.backend.hedge_fund.backtesting.portfolio import Portfolio
from app.backend.hedge_fund.backtesting.trader import TradeExecutor
from app.backend.hedge_fund.backtesting.valuation import (
    calculate_portfolio_value,
    compute_exposures,
    compute_portfolio_summary,
)
from app.backend.hedge_fund.runner import run_hedge_fund, to_jsonable
from app.backend.hedge_fund.tools.api import (
    get_company_news,
    get_financial_metrics,
    get_insider_trades,
    get_price_data,
    get_prices,
)

BENCHMARK_TICKER = "SPY"


def _agent_adapter(*, tickers, start_date, end_date, portfolio, model_name, model_provider, selected_analysts):
    """AgentController 期待的簽名 → 本專案的 run_hedge_fund（模型由 RunContext 決定）。"""
    return run_hedge_fund(
        tickers=tickers,
        start_date=start_date,
        end_date=end_date,
        portfolio=portfolio,
        selected_analysts=selected_analysts,
        emit_signals=False,
    )


class WebBacktest:
    def __init__(
        self,
        *,
        tickers: List[str],
        start_date: str,
        end_date: str,
        initial_capital: float,
        margin_requirement: float,
        selected_analysts: List[str],
    ) -> None:
        self.tickers = tickers
        self.start_date = start_date
        self.end_date = end_date
        self.initial_capital = float(initial_capital)
        self.selected_analysts = selected_analysts

        self.portfolio = Portfolio(tickers=tickers, initial_cash=initial_capital, margin_requirement=margin_requirement)
        self._executor = TradeExecutor()
        self._controller = AgentController()
        self._perf = PerformanceMetricsCalculator()
        self._benchmark = BenchmarkCalculator()
        self.performance_metrics: Dict[str, Any] = {
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "max_drawdown": None,
            "max_drawdown_date": None,
        }
        self.portfolio_values: List[Dict[str, Any]] = []

    def business_days(self) -> List[str]:
        return [d.strftime("%Y-%m-%d") for d in pd.date_range(self.start_date, self.end_date, freq="B")]

    def prefetch(self) -> None:
        """與上游 _prefetch_data 相同：先把一年的價格與財報抓進快取。"""
        end_dt = datetime.strptime(self.end_date, "%Y-%m-%d")
        one_year_before = (end_dt - relativedelta(years=1)).strftime("%Y-%m-%d")
        for ticker in self.tickers:
            get_prices(ticker, one_year_before, self.end_date)
            get_financial_metrics(ticker, self.end_date, limit=10)
            get_insider_trades(ticker, self.end_date, start_date=self.start_date, limit=1000)
            get_company_news(ticker, self.end_date, start_date=self.start_date, limit=1000)
        get_prices(BENCHMARK_TICKER, self.start_date, self.end_date)

        days = self.business_days()
        if days:
            self.portfolio_values = [{"Date": pd.Timestamp(days[0]), "Portfolio Value": self.initial_capital}]

    def step(self, current_date_str: str) -> Optional[Dict[str, Any]]:
        """跑一個交易日；沒有價格（假日／停牌）回 None。"""
        current_date = pd.Timestamp(current_date_str)
        lookback_start = (current_date - relativedelta(months=1)).strftime("%Y-%m-%d")
        previous_date_str = (current_date - relativedelta(days=1)).strftime("%Y-%m-%d")
        if lookback_start == current_date_str:
            return None

        current_prices: Dict[str, float] = {}
        for ticker in self.tickers:
            try:
                price_data = get_price_data(ticker, previous_date_str, current_date_str)
            except Exception:
                return None
            if price_data.empty:
                return None
            current_prices[ticker] = float(price_data.iloc[-1]["close"])

        agent_output = self._controller.run_agent(
            _agent_adapter,
            tickers=self.tickers,
            start_date=lookback_start,
            end_date=current_date_str,
            portfolio=self.portfolio,
            model_name="",
            model_provider="OpenAI",
            selected_analysts=self.selected_analysts,
        )
        decisions = agent_output["decisions"]

        executed: Dict[str, int] = {}
        for ticker in self.tickers:
            d = decisions.get(ticker, {"action": "hold", "quantity": 0})
            executed[ticker] = self._executor.execute_trade(
                ticker, d.get("action", "hold"), d.get("quantity", 0), current_prices[ticker], self.portfolio
            )

        total_value = calculate_portfolio_value(self.portfolio, current_prices)
        exposures = compute_exposures(self.portfolio, current_prices)
        self.portfolio_values.append({"Date": current_date, "Portfolio Value": total_value, **exposures})

        positions = self.portfolio.get_positions()
        rows = []
        for ticker in self.tickers:
            pos = positions[ticker]
            price = current_prices[ticker]
            rows.append(
                {
                    "ticker": ticker,
                    "action": decisions.get(ticker, {}).get("action", "hold"),
                    "quantity": executed.get(ticker, 0),
                    "price": price,
                    "long": pos["long"],
                    "short": pos["short"],
                    "position_value": pos["long"] * price - pos["short"] * price,
                }
            )

        summary = compute_portfolio_summary(
            portfolio=self.portfolio,
            total_value=total_value,
            initial_value=self.initial_capital,
            performance_metrics=self.performance_metrics,
        )
        summary["benchmark_return_pct"] = self._benchmark.get_return_pct(BENCHMARK_TICKER, self.start_date, current_date_str)
        summary["exposures"] = exposures

        # 與上游相同的時機：輸出後才更新指標
        if len(self.portfolio_values) > 3:
            computed = self._perf.compute_metrics(self.portfolio_values)
            if computed:
                self.performance_metrics.update(computed)

        return to_jsonable({"date": current_date_str, "rows": rows, "summary": summary})

    def result(self) -> Dict[str, Any]:
        values = [
            {"date": p["Date"].strftime("%Y-%m-%d"), "value": p["Portfolio Value"]}
            for p in self.portfolio_values
        ]
        final_value = values[-1]["value"] if values else self.initial_capital
        return to_jsonable(
            {
                "initial_capital": self.initial_capital,
                "final_value": final_value,
                "return_pct": (final_value / self.initial_capital - 1.0) * 100.0 if self.initial_capital else 0.0,
                "metrics": self.performance_metrics,
                "values": values,
                "benchmark_return_pct": self._benchmark.get_return_pct(BENCHMARK_TICKER, self.start_date, self.end_date),
                "portfolio": self.portfolio.get_snapshot(),
            }
        )
