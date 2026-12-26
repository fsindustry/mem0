"""历史三档优先级到字段权重的兼容映射。

字段现在由用户直接配置 0~1 的小数权重；旧数据里的 ``priority`` 0/1/2
读取时映射为 0.3/0.6/1.0。
"""

from __future__ import annotations

from typing import Any

LEGACY_PRIORITY_WEIGHTS = {0: 0.3, 1: 0.6, 2: 1.0}


def legacy_priority_weight(value: Any) -> float | None:
    """历史 priority → 权重；非法值返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        priority = int(value)
    except (TypeError, ValueError):
        return None
    return LEGACY_PRIORITY_WEIGHTS.get(priority)
