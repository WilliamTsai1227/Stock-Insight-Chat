"""Agent 進度回報（取代上游以 rich 畫終端機表格的版本）。

上游的 `progress` 是全域單例，CLI 一次只跑一個流程所以沒問題；放進 web 後端後，
多位使用者同時執行時進度會互相串台。這裡改成：

- `progress.update_status(...)` 的呼叫介面與上游完全相同（21 支 agent 不必改）。
- 真正的接收者是「當前執行緒所屬的 `RunContext`」，透過 `contextvars` 傳遞。
  `asyncio.to_thread` 會自動複製 context；runner 自己開的 thread pool 也用
  `contextvars.copy_context().run` 送出，所以每個 agent thread 都知道自己屬於哪一次執行。
- 每次回報都先檢查取消旗標：使用者關掉頁面後，下一個 `update_status` 或 LLM 呼叫就會
  丟出 `RunCancelled`，不再繼續花 token。
"""

from __future__ import annotations

import contextvars
import threading
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple


class RunCancelled(Exception):
    """使用者中斷（關閉頁面／斷線）或額度用完時，由執行中的 agent 丟出。"""


class RunContext:
    """單次執行（分析或回測）的共享狀態：事件出口、取消旗標、模型設定、token 用量。"""

    def __init__(
        self,
        *,
        emit: Callable[[str, Dict[str, Any]], None],
        model: str,
        reasoning_effort: str = "",
        output_language: str = "zh-TW",
    ) -> None:
        self._emit = emit
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.output_language = output_language
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._usage: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
        self._active_threads = 0
        self._idle = threading.Event()
        self._idle.set()

    # ── 取消 ────────────────────────────────────────────────
    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise RunCancelled()

    # ── 事件 ────────────────────────────────────────────────
    def emit(self, event: str, data: Dict[str, Any]) -> None:
        try:
            self._emit(event, data)
        except Exception:  # 事件出口壞掉不該讓 agent 掛掉
            pass

    # ── token 用量（每次 LLM 回應後累加，由 API 層定期結算入帳）──
    def add_usage(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        with self._lock:
            bucket = self._usage[model]
            bucket[0] += int(prompt_tokens or 0)
            bucket[1] += int(completion_tokens or 0)

    def drain_usage(self) -> Dict[str, Tuple[int, int]]:
        """取出並歸零目前累積的用量：{model: (prompt, completion)}。"""
        with self._lock:
            out = {m: (p, c) for m, (p, c) in self._usage.items() if p or c}
            self._usage.clear()
        return out

    # ── thread 追蹤：斷線後要等仍在跑的 thread 結束，才能把最後的用量入帳 ──
    def thread_started(self) -> None:
        with self._lock:
            self._active_threads += 1
            self._idle.clear()

    def thread_finished(self) -> None:
        with self._lock:
            self._active_threads = max(0, self._active_threads - 1)
            if self._active_threads == 0:
                self._idle.set()

    def wait_idle(self, timeout: float) -> bool:
        return self._idle.wait(timeout)

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """在本 context 下執行 fn（給 thread 入口用）。"""
        token = _current_run.set(self)
        self.thread_started()
        try:
            return fn(*args, **kwargs)
        finally:
            self.thread_finished()
            _current_run.reset(token)


_current_run: contextvars.ContextVar[Optional[RunContext]] = contextvars.ContextVar(
    "hedge_fund_run", default=None
)


def current_run() -> Optional[RunContext]:
    return _current_run.get()


class AgentProgress:
    """與上游同名同介面；不畫終端機，改把狀態送往當前的 RunContext。"""

    def start(self) -> None:  # 上游 CLI 用；保留以相容
        pass

    def stop(self) -> None:
        pass

    def update_status(
        self,
        agent_name: str,
        ticker: Optional[str] = None,
        status: str = "",
        analysis: Optional[str] = None,
    ) -> None:
        ctx = current_run()
        if ctx is None:
            return
        ctx.check_cancelled()
        payload: Dict[str, Any] = {
            "agent": agent_name,
            "ticker": ticker,
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if analysis:
            payload["analysis"] = analysis
        ctx.emit("progress", payload)


progress = AgentProgress()
