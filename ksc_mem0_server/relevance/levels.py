"""三档相关性级别：模型输出离散标签，服务端映射为分数。

实验（见 docs/20261209_记忆增强与衰减/四档打分实验.md）显示 ``mentioned`` 档召回仅
19%，模型基本判成 ``none``，四档实际退化为三档。因此收敛为
``none / relevant / primary``：两端可靠、中间档可操作。
"""

from __future__ import annotations

import bisect
import math
import unicodedata
from typing import Any

RELEVANCE_LEVELS = ("none", "relevant", "primary")
LEVEL_SCORES = {"none": 0.0, "relevant": 0.6, "primary": 1.0}
LEVEL_LABELS = {
    "none": "完全没有提及该字段",
    "relevant": "明确相关",
    "primary": "核心信息或明确结论",
}

# 模型偶发回显中文时容错；英文枚举仍是唯一正式输出。
# 历史四档的 "mentioned"/"提及" 表示“有点相关”，容错映射为 relevant。
_LEVEL_ALIASES = {
    "无关": "none",
    "完全没有提及该字段": "none",
    "明确相关": "relevant",
    "核心": "primary",
    "核心信息": "primary",
    "核心信息或明确结论": "primary",
    "irrelevant": "none",
    "mentioned": "relevant",
    "提及": "relevant",
    "core": "primary",
}

# 数值漂移时按相邻档中点吸附到最近档位。
_SCORE_BOUNDARIES = (0.3, 0.8)
_LEVEL_BY_RANK = ("none", "relevant", "primary")


def normalize_level(value: Any) -> str | None:
    """把模型输出归一化为三档之一；无法识别返回 None。"""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFKC", value).strip().lower()
    if not text:
        return None
    if text in LEVEL_SCORES:
        return text
    return _LEVEL_ALIASES.get(text)


def snap_score(value: float) -> float:
    """把 0~1 连续分吸附到最近的档位分数（旧版数据/模型漂移的兜底）。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    score = max(0.0, min(1.0, number))
    return LEVEL_SCORES[_LEVEL_BY_RANK[bisect.bisect_right(_SCORE_BOUNDARIES, score)]]


def coerce_level_score(value: Any) -> float | None:
    """模型输出 → 档位分数。

    接受三档字符串（大小写/全角/中文/历史 mentioned 容错）以及旧版或漂移的数值；
    布尔、非数值、NaN/inf、超大整数返回 None。
    """
    if isinstance(value, bool):
        return None
    level = normalize_level(value)
    if level is not None:
        return LEVEL_SCORES[level]
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return snap_score(number)
    return None
