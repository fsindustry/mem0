"""Token 用量后台写入器。

出网点 → 事件总线 → 本模块的有界队列 → 批量写 MySQL。

三条硬约束（见《设计方案》3.6 / 3.8.5）：
1. 绝不同步写库：DB 抖动不得拖慢模型调用路径；
2. best-effort：写失败只丢本批并计数，不重试、不阻塞；
3. 关闭时排空队列，已有批次写完再退出，避免尾部丢失。

实现 `start / join / is_alive / stop`，可直接交给 ThreadWatchdog 守护。
"""

import logging
import queue
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .records import TokenUsageEvent
from .store import TokenMetricsStore

logger = logging.getLogger(__name__)

DEFAULT_QUEUE_SIZE = 10000
DEFAULT_BATCH_SIZE = 500
DEFAULT_FLUSH_INTERVAL = 2.0


class TokenMetricsWriter:
    def __init__(
        self,
        store: TokenMetricsStore,
        stop_event: Optional[threading.Event] = None,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
    ):
        self._store = store
        self._stop_event = stop_event or threading.Event()
        self._queue: queue.Queue = queue.Queue(maxsize=max(int(queue_size), 1))
        self._batch_size = max(int(batch_size), 1)
        self._flush_interval = max(float(flush_interval), 0.2)
        self._thread: Optional[threading.Thread] = None
        self._dropped = 0
        self._unset = 0
        self._written = 0
        self._last_flush_at: Optional[datetime] = None

    # ------------------------------------------------------------------
    # watchdog 契约
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="token-metrics-writer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ------------------------------------------------------------------
    # 投递
    # ------------------------------------------------------------------

    def enqueue(self, event: TokenUsageEvent) -> None:
        """事件总线订阅者入口；永不阻塞、永不抛异常。"""
        if event.usage_tag == "unset":
            self._unset += 1
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # 丢弃最旧，保留最新（近期数据更有价值）
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(event)
            except (queue.Empty, queue.Full):
                pass
            self._dropped += 1

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _run(self) -> None:
        logger.info("[token_metrics] writer started queue=%s", self._queue.maxsize)
        while not self._stop_event.is_set():
            batch = self._collect()
            if not batch:
                continue
            self._flush(batch)
        # 停机：排空剩余事件
        while True:
            batch = self._collect(blocking=False)
            if not batch:
                break
            self._flush(batch)
        logger.info("[token_metrics] writer stopped")

    def _collect(self, blocking: bool = True) -> List[TokenUsageEvent]:
        batch: List[TokenUsageEvent] = []
        try:
            if blocking:
                batch.append(self._queue.get(timeout=self._flush_interval))
            else:
                batch.append(self._queue.get_nowait())
        except queue.Empty:
            return batch
        while len(batch) < self._batch_size:
            try:
                batch.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _flush(self, batch: List[TokenUsageEvent]) -> None:
        try:
            written = self._store.write_batch(batch)
        except Exception as exc:
            # 审计数据可丢，业务不可失败：只记日志并计数，不重试。
            self._dropped += len(batch)
            logger.warning("[token_metrics] flush failed, dropped %d events: %s", len(batch), exc)
            return
        self._written += written
        self._last_flush_at = datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        return {
            "unset_total": self._unset,
            "dropped_total": self._dropped,
            "written_total": self._written,
            "queue_depth": self._queue.qsize(),
            "last_flush_at": self._last_flush_at.isoformat() if self._last_flush_at else None,
            "writer_alive": self.is_alive(),
        }

    def flush_now(self, timeout: float = 3.0) -> None:
        """测试与优雅关闭辅助：等待队列排空（不含未入队事件）。"""
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)
