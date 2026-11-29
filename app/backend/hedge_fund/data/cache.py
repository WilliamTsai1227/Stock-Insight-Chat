"""財務資料的行程內快取（上游 + 有上限）。

上游是無上限的 dict：CLI 跑完就結束所以無所謂，但 backend 容器 mem_limit 只有 640m、
而且長駐，所以這裡每類資料最多留 HEDGE_FUND_CACHE_MAX_ENTRIES 筆（LRU），
每筆最多 HEDGE_FUND_CACHE_TTL_SECONDS 秒（盤中資料會變）。
"""

import os
import threading
import time
from collections import OrderedDict

_MAX_ENTRIES = int(os.getenv("HEDGE_FUND_CACHE_MAX_ENTRIES", "200"))
_TTL_SECONDS = float(os.getenv("HEDGE_FUND_CACHE_TTL_SECONDS", str(6 * 3600)))


class _BoundedStore:
    """thread-safe 的 LRU + TTL；介面只用到 get(key) 與 __setitem__。"""

    def __init__(self, max_entries: int = _MAX_ENTRIES, ttl: float = _TTL_SECONDS):
        self._data: "OrderedDict[str, tuple[float, list]]" = OrderedDict()
        self._max = max(1, max_entries)
        self._ttl = ttl
        self._lock = threading.Lock()

    def get(self, key, default=None):
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return default
            stored_at, value = item
            if time.monotonic() - stored_at > self._ttl:
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return value

    def __setitem__(self, key, value):
        with self._lock:
            self._data[key] = (time.monotonic(), value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()


class Cache:
    """In-memory cache for API responses."""

    def __init__(self):
        self._prices_cache = _BoundedStore()
        self._financial_metrics_cache = _BoundedStore()
        self._line_items_cache = _BoundedStore()
        self._insider_trades_cache = _BoundedStore()
        self._company_news_cache = _BoundedStore()

    def _merge_data(self, existing: list[dict] | None, new_data: list[dict], key_field: str) -> list[dict]:
        """Merge existing and new data, avoiding duplicates based on a key field."""
        if not existing:
            return new_data

        # Create a set of existing keys for O(1) lookup
        existing_keys = {item[key_field] for item in existing}

        # Only add items that don't exist yet
        merged = existing.copy()
        merged.extend([item for item in new_data if item[key_field] not in existing_keys])
        return merged

    def get_prices(self, ticker: str) -> list[dict[str, any]] | None:
        """Get cached price data if available."""
        return self._prices_cache.get(ticker)

    def set_prices(self, ticker: str, data: list[dict[str, any]]):
        """Append new price data to cache."""
        self._prices_cache[ticker] = self._merge_data(self._prices_cache.get(ticker), data, key_field="time")

    def get_financial_metrics(self, ticker: str) -> list[dict[str, any]]:
        """Get cached financial metrics if available."""
        return self._financial_metrics_cache.get(ticker)

    def set_financial_metrics(self, ticker: str, data: list[dict[str, any]]):
        """Append new financial metrics to cache."""
        self._financial_metrics_cache[ticker] = self._merge_data(self._financial_metrics_cache.get(ticker), data, key_field="report_period")

    def get_line_items(self, ticker: str) -> list[dict[str, any]] | None:
        """Get cached line items if available."""
        return self._line_items_cache.get(ticker)

    def set_line_items(self, ticker: str, data: list[dict[str, any]]):
        """Append new line items to cache."""
        self._line_items_cache[ticker] = self._merge_data(self._line_items_cache.get(ticker), data, key_field="report_period")

    def get_insider_trades(self, ticker: str) -> list[dict[str, any]] | None:
        """Get cached insider trades if available."""
        return self._insider_trades_cache.get(ticker)

    def set_insider_trades(self, ticker: str, data: list[dict[str, any]]):
        """Append new insider trades to cache."""
        self._insider_trades_cache[ticker] = self._merge_data(self._insider_trades_cache.get(ticker), data, key_field="filing_date")  # Could also use transaction_date if preferred

    def get_company_news(self, ticker: str) -> list[dict[str, any]] | None:
        """Get cached company news if available."""
        return self._company_news_cache.get(ticker)

    def set_company_news(self, ticker: str, data: list[dict[str, any]]):
        """Append new company news to cache."""
        self._company_news_cache[ticker] = self._merge_data(self._company_news_cache.get(ticker), data, key_field="date")


# Global cache instance
_cache = Cache()


def get_cache() -> Cache:
    """Get the global cache instance."""
    return _cache
