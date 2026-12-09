"""
统计缓存管理

简单的内存缓存，带 TTL 过期机制。
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class StatsCache:
    """缓存已序列化的统计响应，合并同一事件循环内的并发刷新。"""
    ttl_seconds: int = 60
    _data: Any = field(default=None, repr=False)
    _expires_at: float = 0
    _refresh_task: asyncio.Task[Any] | None = field(default=None, init=False, repr=False)

    def get(self) -> Any:
        """获取缓存数据，过期返回 None"""
        if self._data is not None and time.time() < self._expires_at:
            return self._data
        return None

    def set(self, data: Any) -> None:
        """设置缓存数据"""
        self._data = data
        self._expires_at = time.time() + self.ttl_seconds

    def clear(self) -> None:
        """清空缓存"""
        self._data = None
        self._expires_at = 0

    async def get_or_refresh(self, build_response: Callable[[], Any]) -> Any:
        """读取缓存，缓存过期时让并发调用等待同一次后台统计。"""
        cached = self.get()
        if cached is not None:
            return cached

        task = self._refresh_task
        if task is None or task.done():
            task = asyncio.create_task(self._refresh(build_response))
            self._refresh_task = task
            task.add_done_callback(self._finish_refresh)
        return await asyncio.shield(task)

    async def _refresh(self, build_response: Callable[[], Any]) -> Any:
        data = await asyncio.to_thread(build_response)
        self.set(data)
        return data

    def _finish_refresh(self, task: asyncio.Task[Any]) -> None:
        if self._refresh_task is task:
            self._refresh_task = None
        if not task.cancelled():
            task.exception()


_cache = StatsCache()


def get_stats_cache() -> StatsCache:
    """获取全局缓存实例"""
    return _cache
