"""策略级自定义相关性字段：schema、级别映射、提示词与打分。

相关性级别为三档：none / relevant / primary（0 / 0.6 / 1.0）；
字段权重由用户配置为 0~1 的小数。
"""

from .levels import (
    LEVEL_LABELS,
    LEVEL_SCORES,
    RELEVANCE_LEVELS,
    coerce_level_score,
    normalize_level,
    snap_score,
)
from .priority import LEGACY_PRIORITY_WEIGHTS, legacy_priority_weight
from .prompt import render_relevance_prompt
from .schema import (
    MAX_FIELDS_PER_STRATEGY,
    RelevanceFieldDuplicateError,
    RelevanceFieldError,
    RelevanceFieldLimitError,
    StrategyField,
    normalize_description,
    normalize_key,
    normalize_label,
    normalize_strategy_fields,
    normalize_weight,
    parse_strategy_fields,
)
from .scoring import build_relevance_payload, normalize_memory_relevance

__all__ = [
    "LEGACY_PRIORITY_WEIGHTS",
    "LEVEL_LABELS",
    "LEVEL_SCORES",
    "MAX_FIELDS_PER_STRATEGY",
    "RELEVANCE_LEVELS",
    "RelevanceFieldDuplicateError",
    "RelevanceFieldError",
    "RelevanceFieldLimitError",
    "StrategyField",
    "build_relevance_payload",
    "coerce_level_score",
    "legacy_priority_weight",
    "normalize_description",
    "normalize_key",
    "normalize_label",
    "normalize_level",
    "normalize_memory_relevance",
    "normalize_strategy_fields",
    "normalize_weight",
    "parse_strategy_fields",
    "render_relevance_prompt",
    "snap_score",
]
