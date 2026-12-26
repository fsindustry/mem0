"""可重算的 cron 等待，供后台发布线程共用。

迁移自 v2.4 tasks/cron.py。feat 的 PublisherWorker 用 stop_event + interval 轮询
(非 cron 调度),当前不接线此模块。预留为工具函数:后续若引入 cron 触发的发布器
(需暴露 _stopped/_memory_provider/_sleep 接口),可直接调用 wait_for_cron。
"""

import time


def wait_for_cron(publisher, attribute: str, expression: str, seconds: float) -> bool:
    """等待 cron 触发时间，并在配置变化后通知调用者重新计算。

    Args:
        publisher: 发布器，提供配置读取(_memory_provider().config)、停止检查(_stopped)
            和可中断等待(_sleep)。
        attribute: MemoryConfig 中的 cron 配置属性名。
        expression: 本轮计算下一次触发时间所使用的 cron 表达式。
        seconds: 距离本轮触发时间的秒数。

    Returns:
        到达触发时间返回 True；配置改变或发布器停止返回 False。
    """
    deadline = time.monotonic() + max(0.0, seconds)
    while not publisher._stopped():
        current = str(getattr(publisher._memory_provider().config, attribute))
        if current != str(expression):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if not publisher._sleep(min(1.0, remaining)):
            return False
    return False
