"""相关性打分的纯逻辑：LLM 输出归一化、payload 组装。"""

from __future__ import annotations

from typing import Any, Dict, Mapping

from .levels import coerce_level_score


def normalize_memory_relevance(
    raw_scores: Any,
    enabled_keys: frozenset[str] | set[str],
) -> Dict[str, float] | None:
    """校验单条记忆的 relevance 输出。

    - 只保留 enabled_keys；未知字段丢弃；
    - 三档标签（none/relevant/primary）映射为 0/0.6/1.0；
    - 历史 mentioned 容错为 relevant；旧版数值吸附到最近档位，非数值/NaN/inf 丢弃；
    - 显式 0 保留；
    - 无有效分数返回 None。
    """
    if not isinstance(raw_scores, dict):
        return None
    scores: Dict[str, float] = {}
    for key, value in raw_scores.items():
        if not isinstance(key, str) or key not in enabled_keys:
            continue
        score = coerce_level_score(value)
        if score is None:
            continue
        scores[key] = score
    return scores or None


def build_relevance_payload(
    scores: Dict[str, float],
    field_ids: Mapping[str, str],
    strategy_id: str,
) -> Dict[str, Any]:
    """组装写入 fact payload 的 relevance 对象（策略 ID + 字段 ID + 分数）。

    `scores` 必须来自 ``normalize_memory_relevance``；这里再按 ``field_ids``
    裁剪一次，保证 ``scores`` 与 ``field_ids`` 的键集一致，避免落库悬空分数。
    """
    if not isinstance(strategy_id, str) or not strategy_id:
        raise ValueError("strategy_id 必须是非空字符串")
    kept = {key: value for key, value in scores.items() if key in field_ids}
    return {
        "strategy_id": strategy_id,
        "field_ids": {key: field_ids[key] for key in kept},
        "scores": kept,
    }
