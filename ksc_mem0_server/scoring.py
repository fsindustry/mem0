"""
KSC Mem0 Extensions — Scoring utilities for hybrid retrieval.

Provides:
- **score_and_rank**: Two-source RRF (semantic + BM25) with entity boost (backward compat).
- **score_and_rank_multi**: N-source RRF for merging arbitrary rank lists.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional


logger = logging.getLogger(__name__)


RRF_K = 60


def _resolve_weights(
    weights: Optional[List[float]], n_sources: int
) -> List[float]:
    """校验并解析 RRF 权重，返回最终生效的权重列表（长度 == n_sources）。

    项目默认策略统一为"纯语义"（第 0 路 semantic 权重 1，其余路 0），以下三种情况都走此默认：
    - None（未指定权重）→ 纯语义，与项目默认 1:0 一致。
    - 长度不匹配 / 含负值或 None → 降级纯语义，打 error 日志暴露问题，不抛异常中断检索。

    返回 list 长度恒 == n_sources，调用方无需再判 None，直接按下标取值。
    """
    fallback = [1.0] + [0.0] * (n_sources - 1) if n_sources else []

    if weights is None:
        return fallback

    if len(weights) != n_sources:
        logger.error(
            "RRF weights length %d != rank_sources length %d; "
            "falling back to semantic-only (first source weight 1, rest 0). "
            "Check RRF_KEYWORD_WEIGHT config.",
            len(weights), n_sources,
        )
        return fallback

    bad = [(i, w) for i, w in enumerate(weights) if w is None or float(w) < 0]
    if bad:
        logger.error(
            "RRF weights contain negative/None values %s; "
            "falling back to semantic-only (first source weight 1, rest 0). "
            "Weights must be non-negative.",
            bad,
        )
        return fallback

    return weights


def score_and_rank_multi(
    rank_sources: List[List[Dict[str, Any]]],
    entity_boosts: Optional[Dict[str, float]] = None,
    threshold: float = 0.1,
    top_k: int = 10,
    weights: Optional[List[float]] = None,
) -> List[Dict[str, Any]]:
    """Score candidates using multi-source weighted RRF with optional entity boost.

    Each rank source is sorted independently, then RRF fuses by rank position:
        rrf(d) = Σ w_i / (RRF_K + rank_i(d))  over sources i where d appears

    weights 控制各路相对重要性，None 时按项目默认走纯语义（第 0 路 1，其余 0）。权重对
    norm 尺度不变（同乘 c 分子分母同变），只有比例生效，故 1:0 等价 100:0。

    Normalisation: norm = rrf / max_possible, where max = Σ w_i / (RRF_K + 1)
    over non-empty sources (空 source 过滤时同步过滤对应权重).

    Entity boosts are a post-RRF multiplicative bonus:
        final(d) = norm_rrf(d) * (1 + boost(d))

    Args:
        rank_sources: Each element is a list of {"id": str, "score": float, "payload": dict}.
        entity_boosts: Dict mapping memory_id → boost in [0, 0.5].
        threshold: Minimum normalised score for inclusion.
        top_k: Number of results to return.
        weights: Per-source RRF weight. None → 项目默认纯语义（第 0 路 1，其余 0）。校验/降级
            见 _resolve_weights（长度不匹配或负值也降级纯语义 + error 日志，不中断检索）。

    Returns:
        List of {"id": str, "score": float, "payload": dict} sorted descending.
        权重全 0 时 max_rrf=0，返回 []（防除零，语义即"不排序"）。
    """
    if not rank_sources:
        return []

    # 权重校验与降级统一由 _resolve_weights 处理：返回长度 == n_sources 的权重 list，
    # 调用方无需判 None，直接按下标取值。
    weights = _resolve_weights(weights, len(rank_sources))

    # 配对 (source, weight)，过滤空 source 时同步过滤权重。
    paired = []
    for idx, source in enumerate(rank_sources):
        if source:  # 仅保留非空 source 及其权重
            paired.append((source, float(weights[idx])))
    if not paired:
        return []

    max_rrf = sum(w / (RRF_K + 1) for _, w in paired)
    if max_rrf <= 0:
        # 所有权重为 0：无法归一化，语义即"不排序"。
        return []

    # Build per-source rank maps and collect all payloads
    source_ranks: List[Dict[str, int]] = []
    source_weights: List[float] = []
    payloads: Dict[str, Any] = {}

    for source, w in paired:
        sorted_source = sorted(source, key=lambda x: x.get("score", 0), reverse=True)
        rank_map: Dict[str, int] = {}
        for rank, result in enumerate(sorted_source):
            mem_id = str(result.get("id", ""))
            if not mem_id:
                continue
            rank_map[mem_id] = rank + 1
            if mem_id not in payloads and result.get("payload") is not None:
                payloads[mem_id] = result.get("payload")
        source_ranks.append(rank_map)
        source_weights.append(w)

    # Collect all candidate IDs
    all_ids: set = set()
    for rm in source_ranks:
        all_ids |= rm.keys()

    scored: List[Dict[str, Any]] = []
    for mem_id in all_ids:
        rrf_score = 0.0
        for rm, w in zip(source_ranks, source_weights):
            if mem_id in rm:
                rrf_score += w / (RRF_K + rm[mem_id])

        norm_score = rrf_score / max_rrf
        if norm_score < threshold:
            continue

        boost = entity_boosts.get(mem_id, 0.0) if entity_boosts else 0.0
        final_score = norm_score * (1.0 + boost)

        scored.append({
            "id": mem_id,
            "score": final_score,
            "payload": payloads.get(mem_id),
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def score_and_rank(
    semantic_results: List[Dict[str, Any]],
    keyword_results: Optional[List[Dict[str, Any]]] = None,
    entity_boosts: Optional[Dict[str, float]] = None,
    threshold: float = 0.1,
    top_k: int = 10,
    semantic_weight: float = 1.0,
    keyword_weight: float = 1.0,
) -> List[Dict[str, Any]]:
    """Two-source weighted RRF (semantic + BM25) with entity boost.

    算法层通用：semantic_weight/keyword_weight 双参数，默认等权（1:1）保持 RRF 原始语义
    与裸调用兼容。项目策略（语义固定 1.0、仅调 keyword）由 _search_store 传入——
    _search_store 固定 semantic_weight=1.0，keyword_weight 取 config.rrf_keyword_weight。
    """
    sources = [semantic_results]
    weights = [semantic_weight]
    if keyword_results is not None:
        sources.append(keyword_results)
        weights.append(keyword_weight)
    return score_and_rank_multi(
        rank_sources=sources,
        entity_boosts=entity_boosts,
        threshold=threshold,
        top_k=top_k,
        weights=weights,
    )
