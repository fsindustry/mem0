"""检索三因子加权重排：语义 / 时间衰减 / 相关性。

设计要点：
- 权重和恒为 1，语义权重 >= 0.5（非语义项合计不超过一半），保证语义召回主导。
- 时间因子：``updated_at`` 沿用保护期 / 过期 / 指数或幂律 + floor 的衰减曲线。
- 相关性因子：用户配置的字段由 AI 在写入时从三档级别（none/relevant/primary →
  0/0.6/1.0）中选择，检索时按字段权重（用户配置的 0~1 小数）加权平均；
  没分数的字段不进分母。
- 只做重排：不改变召回集合与语义阈值，候选放大后再截断到请求 limit。
"""

from __future__ import annotations

import contextvars
import logging
import math
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Tuple

logger = logging.getLogger(__name__)

_WEIGHT_SUM_TOLERANCE = 1e-3
_MIN_SEMANTIC_WEIGHT = 0.5
# 内部候选上限（Milvus topK 上限 16384），防止极端 top_k 放大后打爆检索。
_MAX_CANDIDATES = 16384
_MIN_OVERFETCH = 1.0
_MAX_OVERFETCH = 10.0


class RankingWeightError(ValueError):
    """非法的每请求权重。API 层映射为 400 INVALID_RANKING_WEIGHTS。"""

    def __init__(self, message: str):
        self.code = "INVALID_RANKING_WEIGHTS"
        super().__init__(message)


@dataclass(frozen=True)
class RelevanceWeight:
    """检索时使用的字段权重快照（用户配置的 0~1 权重）。"""

    field_id: str
    key: str
    factor: float


@dataclass(frozen=True)
class RankingDecision:
    enabled: bool
    semantic_weight: float
    time_weight: float
    relevance_weight: float
    time_half_life_days: float = 7.0
    time_anchor: str = "updated"
    missing_time_score: float = 0.5
    decay_curve: str = "exponential"
    power_alpha: float = 0.3
    power_t0: float = 30.0
    decay_floor: float = 0.1
    protect_days: float = 0.0
    expire_days: float = 0.0
    expired_score: float = 0.0
    overfetch_max: float = 3.0

    @property
    def active(self) -> bool:
        return self.enabled and (
            self.time_weight > 0.0 or self.relevance_weight > 0.0
        )

    def fetch_limit(self, limit: int) -> int:
        """固定放大候选窗口（默认 3 倍），重排后再截断回请求 top_k。"""
        if not self.active or limit <= 0:
            return max(0, limit)
        target = math.ceil(limit * self.overfetch_max)
        return min(max(limit, target), _MAX_CANDIDATES)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "semantic_weight": self.semantic_weight,
            "time_weight": self.time_weight,
            "relevance_weight": self.relevance_weight,
            "overfetch_factor": self.overfetch_max,
        }


_RANKING_OVERRIDE: contextvars.ContextVar[Dict[str, Any] | None] = contextvars.ContextVar(
    "retrieval_ranking_override", default=None
)

_INCLUDE_EXPIRED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "retrieval_include_expired", default=False
)


def current_include_expired() -> bool:
    return bool(_INCLUDE_EXPIRED.get())


@contextmanager
def include_expired_scope(value: bool) -> Iterator[None]:
    """每请求放行过期记忆（默认排除）。"""
    token = _INCLUDE_EXPIRED.set(bool(value))
    try:
        yield
    finally:
        _INCLUDE_EXPIRED.reset(token)


def current_ranking_override() -> Dict[str, Any] | None:
    return _RANKING_OVERRIDE.get()


@contextmanager
def ranking_scope(ranking: Dict[str, Any] | None) -> Iterator[None]:
    """把每请求权重绑定到当前上下文。

    ``asyncio.to_thread`` 会复制 contextvars，API 在异步处理器里设置后，
    ``_search_store`` 在工作线程内可读到。
    """
    token = _RANKING_OVERRIDE.set(dict(ranking) if ranking else None)
    try:
        yield
    finally:
        _RANKING_OVERRIDE.reset(token)


def validate_ranking_override(raw: Dict[str, Any] | None) -> Dict[str, float] | None:
    """校验每请求权重；非法抛 RankingWeightError（API 返回 400）。

    ``overfetch_factor`` 可选，范围 [1, 10]；不传则用服务端配置。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RankingWeightError("ranking 必须是对象")
    allowed = {"semantic_weight", "time_weight", "relevance_weight", "overfetch_factor"}
    unknown = set(raw) - allowed
    if unknown:
        raise RankingWeightError(f"未知的 ranking 字段：{sorted(unknown)}")

    values: Dict[str, float] = {}
    for key, default in (
        ("semantic_weight", 1.0),
        ("time_weight", 0.0),
        ("relevance_weight", 0.0),
    ):
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RankingWeightError(f"{key} 必须是数值")
        value = float(value)
        if not math.isfinite(value) or value < 0.0 or value > 1.0:
            raise RankingWeightError(f"{key} 必须在 0~1 之间")
        values[key] = value

    total = values["semantic_weight"] + values["time_weight"] + values["relevance_weight"]
    if abs(total - 1.0) > _WEIGHT_SUM_TOLERANCE:
        raise RankingWeightError(f"三项权重之和必须为 1，当前为 {total:.2f}")
    if values["semantic_weight"] < _MIN_SEMANTIC_WEIGHT:
        raise RankingWeightError(
            f"semantic_weight 必须 >= {_MIN_SEMANTIC_WEIGHT}（时间/相关性合计不超过一半）"
        )

    if "overfetch_factor" in raw:
        factor = raw["overfetch_factor"]
        if isinstance(factor, bool) or not isinstance(factor, (int, float)):
            raise RankingWeightError("overfetch_factor 必须是数值")
        factor = float(factor)
        if not math.isfinite(factor) or factor < _MIN_OVERFETCH or factor > _MAX_OVERFETCH:
            raise RankingWeightError(
                f"overfetch_factor 必须在 {_MIN_OVERFETCH:g}~{_MAX_OVERFETCH:g} 之间"
            )
        values["overfetch_factor"] = factor
    return values


def _disabled_decision(
    protect_days: float = 0.0,
    expire_days: float = 0.0,
    expired_score: float = 0.0,
) -> RankingDecision:
    """纯语义降级：保留保护期/过期配置，避免配置错误时过期记忆静默回流。"""
    return RankingDecision(
        enabled=False,
        semantic_weight=1.0,
        time_weight=0.0,
        relevance_weight=0.0,
        protect_days=protect_days,
        expire_days=expire_days,
        expired_score=expired_score,
    )


def resolve_ranking(config: Any = None, override: Dict[str, Any] | None = None) -> RankingDecision:
    """合并配置默认值与每请求覆盖；配置非法时降级为纯语义并记 error。"""
    cfg = config
    try:
        semantic = float(getattr(cfg, "retrieval_semantic_weight", 1.0))
        time_w = float(getattr(cfg, "retrieval_time_weight", 0.0))
        relevance_w = float(getattr(cfg, "retrieval_relevance_weight", 0.0))
        enabled = bool(getattr(cfg, "retrieval_blend_enabled", True))
        protect_days = max(float(getattr(cfg, "retrieval_protect_days", 0.0)), 0.0)
        expire_days = max(float(getattr(cfg, "retrieval_expire_days", 0.0)), 0.0)
        overfetch = float(getattr(cfg, "retrieval_overfetch_max", 3.0))

        if override:
            validated = validate_ranking_override(override)
            semantic, time_w, relevance_w = (
                validated["semantic_weight"],
                validated["time_weight"],
                validated["relevance_weight"],
            )
            overfetch = validated.get("overfetch_factor", overfetch)

        total = semantic + time_w + relevance_w
        if (
            any(not math.isfinite(w) or w < 0.0 for w in (semantic, time_w, relevance_w))
            or abs(total - 1.0) > _WEIGHT_SUM_TOLERANCE
            or semantic < _MIN_SEMANTIC_WEIGHT
        ):
            raise ValueError(
                f"无效权重 semantic={semantic} time={time_w} relevance={relevance_w}"
            )
        if expire_days > 0 and expire_days <= protect_days:
            raise ValueError(
                f"expire_days({expire_days}) 必须大于 protect_days({protect_days})"
            )
    except RankingWeightError:
        raise
    except Exception as exc:
        logger.error("[ranking] invalid retrieval config (%s); falling back to semantic-only", exc)
        try:
            protect_days = max(float(getattr(cfg, "retrieval_protect_days", 0.0)), 0.0)
            expire_days = max(float(getattr(cfg, "retrieval_expire_days", 0.0)), 0.0)
            expired_score = float(getattr(cfg, "retrieval_expired_score", 0.0))
        except (TypeError, ValueError):
            protect_days = expire_days = expired_score = 0.0
        return _disabled_decision(protect_days, expire_days, expired_score)

    return RankingDecision(
        enabled=enabled,
        semantic_weight=semantic,
        time_weight=time_w,
        relevance_weight=relevance_w,
        time_half_life_days=max(_finite_or(getattr(cfg, "retrieval_time_half_life_days", 7.0), 7.0), 0.1),
        time_anchor=str(getattr(cfg, "retrieval_time_anchor", "updated") or "updated"),
        missing_time_score=min(max(_finite_or(getattr(cfg, "retrieval_missing_time_score", 0.5), 0.5), 0.0), 1.0),
        decay_curve=str(getattr(cfg, "retrieval_decay_curve", "exponential") or "exponential"),
        power_alpha=max(_finite_or(getattr(cfg, "retrieval_decay_power_alpha", 0.3), 0.3), 0.0),
        power_t0=max(_finite_or(getattr(cfg, "retrieval_decay_power_t0", 30.0), 30.0), 0.1),
        decay_floor=min(max(_finite_or(getattr(cfg, "retrieval_decay_floor", 0.1), 0.1), 0.0), 1.0),
        protect_days=protect_days,
        expire_days=expire_days,
        expired_score=min(max(_finite_or(getattr(cfg, "retrieval_expired_score", 0.0), 0.0), 0.0), 1.0),
        overfetch_max=min(
            max(_finite_or(overfetch, 3.0), _MIN_OVERFETCH),
            _MAX_OVERFETCH,
        ),
    )


def drop_relevance_weight(decision: RankingDecision) -> RankingDecision:
    """相关性不可用时，把相关性权重按比例回退到语义/时间，避免“全 0 相关性”稀释排序。"""
    if decision.relevance_weight <= 0:
        return decision
    base = decision.semantic_weight + decision.time_weight
    if base <= 0:
        return replace(decision, semantic_weight=1.0, time_weight=0.0, relevance_weight=0.0)
    return replace(
        decision,
        semantic_weight=decision.semantic_weight / base,
        time_weight=decision.time_weight / base,
        relevance_weight=0.0,
    )


def _finite_or(value: Any, default: float) -> float:
    """配置值 → 有限浮点；非法/NaN/inf 回退默认值。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _parse_iso_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _anchor_value(payload: Dict[str, Any], anchor: str) -> Any:
    if anchor == "created":
        return payload.get("created_at")
    if anchor == "accessed":
        return (
            payload.get("last_accessed_at")
            or payload.get("updated_at")
            or payload.get("created_at")
        )
    return payload.get("updated_at") or payload.get("created_at")


def compute_time_score(
    payload: Dict[str, Any] | None,
    now: datetime,
    decision: RankingDecision,
) -> float:
    """时间新鲜度 (0, 1]：保护期内 1，过期返回 expired_score，其余按曲线衰减。"""
    payload = payload or {}
    anchor = _parse_iso_utc(_anchor_value(payload, decision.time_anchor))
    if anchor is None:
        return float(max(0.0, min(1.0, decision.missing_time_score)))

    if decision.protect_days > 0:
        protect_until = anchor + timedelta(days=decision.protect_days)
        if now <= protect_until:
            return 1.0
    else:
        protect_until = None

    if decision.expire_days > 0:
        expires_at = anchor + timedelta(days=decision.expire_days)
        if now >= expires_at:
            return float(max(0.0, min(1.0, decision.expired_score)))

    start = protect_until or anchor
    age_days = max(0.0, (now - start).total_seconds() / 86400.0)
    if decision.decay_curve == "power":
        value = (1.0 + age_days / decision.power_t0) ** (-decision.power_alpha)
    else:
        value = 0.5 ** (age_days / decision.time_half_life_days)
    return float(max(max(0.0, min(1.0, decision.decay_floor)), min(1.0, value)))


def is_expired(
    payload: Dict[str, Any] | None,
    now: datetime,
    decision: RankingDecision,
) -> bool:
    """超过 expire_days 视为过期（调用方据此排除或 include_expired 放行）。"""
    if decision.expire_days <= 0:
        return False
    payload = payload or {}
    anchor = _parse_iso_utc(_anchor_value(payload, decision.time_anchor))
    if anchor is None:
        return False
    return now >= anchor + timedelta(days=decision.expire_days)


def compute_relevance_score(
    payload: Dict[str, Any] | None,
    fields: Tuple[RelevanceWeight, ...],
) -> float:
    """按字段权重加权平均；只统计“当前字段 + 该记忆有分 + field_id 匹配”。"""
    if not fields:
        return 0.0
    rel = (payload or {}).get("relevance")
    if not isinstance(rel, dict):
        return 0.0
    scores = rel.get("scores")
    field_ids = rel.get("field_ids")
    if not isinstance(scores, dict) or not isinstance(field_ids, dict):
        return 0.0

    num = den = 0.0
    for field in fields:
        if field_ids.get(field.key) != field.field_id:
            continue
        raw = scores.get(field.key)
        if raw is None:
            continue
        try:
            score = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        num += field.factor * max(0.0, min(1.0, score))
        den += field.factor
    return num / den if den > 0.0 else 0.0


def blend_scores(
    results: List[Dict[str, Any]],
    decision: RankingDecision,
    *,
    strategy_fields: Dict[str, Tuple[RelevanceWeight, ...]] | None = None,
    now: datetime | None = None,
) -> List[Dict[str, Any]]:
    """按三因子重排；相关性按每条记忆自己的 strategy_id 取字段。"""
    if not results or not decision.active:
        return results

    now = now or datetime.now(timezone.utc)
    finite_scores = [
        float(item.get("score") or 0.0)
        for item in results
        if math.isfinite(float(item.get("score") or 0.0))
    ]
    max_rel = max(finite_scores, default=0.0)
    if max_rel <= 0.0:
        return results

    strategy_fields = strategy_fields or {}
    for item in results:
        rel = float(item.get("score") or 0.0)
        s_sem = max(0.0, min(1.0, rel / max_rel)) if math.isfinite(rel) else 0.0
        s_time = compute_time_score(item.get("payload"), now, decision)
        payload = item.get("payload") or {}
        s_rel = (
            compute_relevance_score(
                payload, strategy_fields.get(str(payload.get("strategy_id")), ())
            )
            if decision.relevance_weight > 0
            else 0.0
        )
        blended = (
            decision.semantic_weight * s_sem
            + decision.time_weight * s_time
            + decision.relevance_weight * s_rel
        )
        item["rel_score"] = item.get("score")
        item["score"] = max(0.0, min(1.0, blended))
        item["score_components"] = {
            "semantic": s_sem,
            "time": s_time,
            "relevance": s_rel,
        }

    results.sort(
        key=lambda item: (-float(item.get("score") or 0.0), str(item.get("id", "")))
    )
    return results