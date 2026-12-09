"""进程内 Token 用量事件总线。

出网点只负责 emit，不认识存储与查询。多个订阅者（写库、日志、未来对账）
各自独立失败，互不影响。与 OpenViking 的 ObservabilityEventBus 同构，
但只承载这一种事件，保持极薄。

约定：
- `publish()` 永不向调用方抛异常；
- 订阅者异常只记 debug 日志，不影响其他订阅者；
- 未注册订阅者时事件直接丢弃（等价于采集关闭）。
"""

import logging
import threading
from typing import Callable, Dict

from .records import TokenUsageEvent

logger = logging.getLogger(__name__)

Subscriber = Callable[[TokenUsageEvent], None]

_SUBSCRIBERS: Dict[str, Subscriber] = {}
_LOCK = threading.RLock()


def register(name: str, subscriber: Subscriber) -> None:
    """注册（或替换）一个具名订阅者。"""
    with _LOCK:
        _SUBSCRIBERS[str(name)] = subscriber


def unregister(name: str) -> None:
    with _LOCK:
        _SUBSCRIBERS.pop(str(name), None)


def clear() -> None:
    """清空订阅者（测试与进程关闭使用）。"""
    with _LOCK:
        _SUBSCRIBERS.clear()


def publish(event: TokenUsageEvent) -> None:
    """best-effort 投递：任何异常都不得冒出到业务调用栈。"""
    with _LOCK:
        subscribers = list(_SUBSCRIBERS.items())
    if not subscribers:
        return
    for name, subscriber in subscribers:
        try:
            subscriber(event)
        except Exception as exc:
            logger.debug("token metric subscriber %s failed: %s", name, exc)


def subscriber_count() -> int:
    with _LOCK:
        return len(_SUBSCRIBERS)
