"""策略级相关性字段：常量、校验与数据结构。

字段挂在自定义 fact 策略上；一条策略一套字段，写入/检索都按 strategy_id 隔离。
字段权重由用户直接配置为 ``[0, 1]`` 的小数（最多 2 位）；历史 ``priority`` 0/1/2 读取时兼容映射。
单策略最多 20 个字段。
"""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence

from .priority import legacy_priority_weight

MAX_FIELDS_PER_STRATEGY = 20
MAX_KEY_LENGTH = 64
MAX_LABEL_LENGTH = 128
MAX_DESCRIPTION_LENGTH = 512
MAX_WEIGHT_DECIMALS = 2
MIN_FIELD_WEIGHT = 0.0  # 含
MAX_FIELD_WEIGHT = 1.0  # 含

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

RESERVED_KEYS = frozenset({
    "id", "text", "attributed_to", "relevance", "memory",
    "data", "hash", "created_at", "updated_at", "episode_id",
    "strategy_id", "strategy_type", "strategy_name", "memory_type",
    "user_id", "agent_id", "run_id", "actor_id", "role",
    "raw_input", "sensitive_record_id", "observation_timestamp",
})


class RelevanceFieldError(ValueError):
    """字段定义非法。API 映射 400。"""

    code = "RELEVANCE_FIELD_INVALID"

    def __init__(self, message: str):
        super().__init__(message)


class RelevanceFieldLimitError(RelevanceFieldError):
    code = "RELEVANCE_FIELD_LIMIT"


class RelevanceFieldDuplicateError(RelevanceFieldError):
    code = "RELEVANCE_FIELD_DUPLICATE"


@dataclass(frozen=True)
class StrategyField:
    """一个策略内的相关性字段（快照内使用）。"""

    field_id: str
    key: str
    label: str
    description: str
    weight: float


def normalize_key(value: str) -> str:
    if not isinstance(value, str):
        raise RelevanceFieldError("key 必须是字符串")
    key = value.strip()
    if not key or len(key) > MAX_KEY_LENGTH or not _KEY_RE.match(key):
        raise RelevanceFieldError(
            f"key 必须匹配 {_KEY_RE.pattern}（小写字母开头，仅字母数字下划线，≤{MAX_KEY_LENGTH}）"
        )
    if key in RESERVED_KEYS:
        raise RelevanceFieldError(f"key {key!r} 是保留字")
    return key


def _strip_control(value: str) -> str:
    """去掉除换行/制表符外的控制字符。"""
    return "".join(ch for ch in value if ch >= " " or ch in "\n\t")


def normalize_label(value: str) -> str:
    if not isinstance(value, str):
        raise RelevanceFieldError("label 不能为空")
    label = _strip_control(value).strip()
    if not label:
        raise RelevanceFieldError("label 不能为空")
    if len(label) > MAX_LABEL_LENGTH:
        raise RelevanceFieldError(f"label 长度不能超过 {MAX_LABEL_LENGTH}")
    return label


def normalize_description(value: str) -> str:
    if not isinstance(value, str):
        raise RelevanceFieldError("description 不能为空（会直接进入打分提示词）")
    description = _strip_control(value).strip()
    if not description:
        raise RelevanceFieldError("description 不能为空（会直接进入打分提示词）")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise RelevanceFieldError(f"description 长度不能超过 {MAX_DESCRIPTION_LENGTH}")
    return description


def normalize_weight(value: Any) -> float:
    """字段权重：``[0, 1]`` 之间、最多 2 位小数的小数。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RelevanceFieldError("weight 必须是 0~1 之间的小数")
    weight = float(value)
    if not math.isfinite(weight) or weight < MIN_FIELD_WEIGHT or weight > MAX_FIELD_WEIGHT:
        raise RelevanceFieldError("weight 必须在 0~1 之间")
    if round(weight, MAX_WEIGHT_DECIMALS) != weight:
        raise RelevanceFieldError(f"weight 最多 {MAX_WEIGHT_DECIMALS} 位小数")
    return weight


def _resolve_weight(item: Dict[str, Any]) -> float:
    """读取 weight；缺省时兼容历史 priority 0/1/2。"""
    raw = item.get("weight")
    if raw is not None:
        return normalize_weight(raw)
    legacy = legacy_priority_weight(item.get("priority"))
    if legacy is None:
        raise RelevanceFieldError("weight 不能为空（0~1 之间的小数）")
    return legacy


def normalize_strategy_fields(
    raw_fields: Any,
    *,
    existing: Sequence[StrategyField] = (),
) -> List[Dict[str, Any]]:
    """校验并归一化策略字段列表。

    更新时按 key 保留已有 field_id；新增字段生成新的 field_id。
    返回可直接 JSON 落库的 list[dict]。
    """
    if raw_fields is None:
        return []
    if not isinstance(raw_fields, list):
        raise RelevanceFieldError("fields 必须是数组")
    if len(raw_fields) > MAX_FIELDS_PER_STRATEGY:
        raise RelevanceFieldLimitError(f"单策略字段数不能超过 {MAX_FIELDS_PER_STRATEGY}")

    existing_ids = {field.key: field.field_id for field in existing}
    seen: set[str] = set()
    normalized: List[Dict[str, Any]] = []
    for item in raw_fields:
        if not isinstance(item, dict):
            raise RelevanceFieldError("fields 的元素必须是对象")
        key = normalize_key(item.get("key"))
        if key in seen:
            raise RelevanceFieldDuplicateError(f"字段 key {key!r} 重复")
        seen.add(key)
        normalized.append({
            "field_id": existing_ids.get(key) or str(uuid.uuid4()),
            "key": key,
            # label 仅用于展示/提示词可读性，可省略，默认等于 key。
            "label": normalize_label(item.get("label") or key),
            "description": normalize_description(item.get("description")),
            "weight": _resolve_weight(item),
        })
    return normalized


def parse_strategy_fields(raw: Any) -> List[StrategyField]:
    """从策略表 JSON 列解析字段快照；非法行丢弃。

    读取路径同样做 key/label/description/weight 校验，避免历史或直写库的
    脏数据（大写 key、保留字、非法 weight）进入提示词。
    """
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, list):
        return []
    fields: List[StrategyField] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            fields.append(StrategyField(
                field_id=str(item["field_id"]),
                key=normalize_key(item["key"]),
                label=normalize_label(item.get("label") or item["key"]),
                description=normalize_description(item.get("description") or ""),
                weight=_resolve_weight(item),
            ))
        except (KeyError, TypeError, ValueError, RelevanceFieldError):
            continue
    return fields
