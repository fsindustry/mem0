"""PublisherWorker:全局后台线程,周期遍历各 product 调其 publishers.publish_round。

B5 接线启动 feat 既有但未启动的异步管线。feat 的 4 个 publisher(profile/summary/
shared_space/digests)各持有 product_id,原 run_forever 是 per-product 阻塞循环且从未启动。
本 worker 改为全局单线程遍历 registry.snapshot(),对每个 runtime 调各 publisher 的单轮
publish_round(已就绪事件入 GLOBAL_TASK_QUEUE),由 TaskConsumer 消费触发 review。

多 product:新 product 懒构造后,下一轮 snapshot() 自动覆盖,无需 per-product 线程。
digests_publisher.publish_round 内部已做 leader 租约守卫(非 leader 返回 0),worker 无脑调。
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

# 各 ProductRuntime 上的 publisher 属性名(均暴露 publish_round() -> int)。
_PUBLISHER_ATTRS = ("profile_publisher", "summary_publisher", "shared_space_publisher", "digests_publisher")


class PublisherWorker:
    def __init__(self, stop_event: threading.Event, registry, interval: float = 30.0) -> None:
        self._stop = stop_event
        self._registry = registry
        self._interval = interval
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="publisher-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def round_once(self) -> int:
        """单轮:遍历所有 product 的所有 publisher 调 publish_round。返回总入队数。"""
        total = 0
        for product_id, runtime in self._registry.snapshot().items():
            if self._stop.is_set():
                break
            for attr in _PUBLISHER_ATTRS:
                pub = getattr(runtime, attr, None)
                if pub is None:
                    continue
                try:
                    total += int(pub.publish_round() or 0)
                except Exception:
                    logger.exception("publish_round failed product=%s publisher=%s", product_id, attr)
        return total

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                n = self.round_once()
                if n:
                    logger.info("PublisherWorker enqueued %d tasks", n)
            except Exception:
                logger.exception("PublisherWorker round failed")
        logger.info("PublisherWorker stopped")
