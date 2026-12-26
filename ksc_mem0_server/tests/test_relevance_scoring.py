"""相关性字段 schema / 四档级别映射 / 打分纯逻辑测试。"""

import pytest

from ksc_mem0_server.relevance.levels import (
    LEVEL_SCORES,
    coerce_level_score,
    normalize_level,
    snap_score,
)
from ksc_mem0_server.relevance.prompt import render_relevance_prompt
from ksc_mem0_server.relevance.schema import (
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
from ksc_mem0_server.relevance.scoring import build_relevance_payload, normalize_memory_relevance


def test_key_validation():
    assert normalize_key("purchase_intent") == "purchase_intent"
    for bad in ("Purchase", "1abc", "a-b", "", "x" * 65, "user_id"):
        with pytest.raises(RelevanceFieldError):
            normalize_key(bad)


def test_label_optional_defaults_to_key():
    normalized = normalize_strategy_fields([
        {"key": "purchase_intent", "description": "是否购买", "weight": 0.8},
    ])
    assert normalized[0]["label"] == "purchase_intent"
    prompt = render_relevance_prompt((
        StrategyField("fid-a", "purchase_intent", "purchase_intent", "是否购买", 0.8),
    ))
    assert "purchase_intent（weight=0.8）：是否购买" in prompt


def test_label_description_weight():
    assert normalize_label(" 采购意向 ") == "采购意向"
    assert normalize_description(" 是否表达购买意图 ") == "是否表达购买意图"
    with pytest.raises(RelevanceFieldError):
        normalize_label("")
    with pytest.raises(RelevanceFieldError):
        normalize_description("")
    assert normalize_weight(0.8) == 0.8
    assert normalize_weight(0) == 0.0
    assert normalize_weight(1) == 1.0
    for bad in (1.5, -0.1, True, "0.5", float("nan"), 0.125):
        with pytest.raises(RelevanceFieldError):
            normalize_weight(bad)


def test_coerce_level_score_rejects_non_finite_and_huge_ints():
    assert coerce_level_score(float("nan")) is None
    assert coerce_level_score(float("inf")) is None
    assert coerce_level_score(10 ** 400) is None
    assert snap_score(float("nan")) == 0.0
    assert snap_score(10 ** 400) == 0.0


def test_normalize_level_accepts_fullwidth_enum():
    assert normalize_level("ＮＯＮＥ") == "none"
    assert normalize_level("ＰＲＩＭＡＲＹ") == "primary"


def test_field_errors_share_base_and_codes():
    """API 只捕获 RelevanceFieldError；子类必须继承它才能返回 400。"""
    assert issubclass(RelevanceFieldDuplicateError, RelevanceFieldError)
    assert issubclass(RelevanceFieldLimitError, RelevanceFieldError)
    assert RelevanceFieldDuplicateError("dup").code == "RELEVANCE_FIELD_DUPLICATE"
    assert RelevanceFieldLimitError("limit").code == "RELEVANCE_FIELD_LIMIT"
    assert RelevanceFieldError("bad").code == "RELEVANCE_FIELD_INVALID"


def test_label_description_reject_control_only():
    for bad in ("\x00", "\x01\x02", " \x00 "):
        with pytest.raises(RelevanceFieldError):
            normalize_label(bad)
        with pytest.raises(RelevanceFieldError):
            normalize_description(bad)


def test_parse_strategy_fields_drops_dirty_rows():
    valid = {"field_id": "f4", "key": "ok", "label": "L", "description": "d", "weight": 0.6}
    dirty = [
        {"field_id": "f1", "key": "Good", "label": "L", "description": "d", "weight": 0.6},
        {"field_id": "f2", "key": "user_id", "label": "L", "description": "d", "weight": 0.6},
        {"field_id": "f3", "key": "ok2", "label": "L", "description": "d", "weight": 1.5},
        {"field_id": "f5", "key": "ok3", "label": "L", "description": "d", "weight": True},
    ]
    assert parse_strategy_fields(dirty) == []
    assert [f.key for f in parse_strategy_fields([valid])] == ["ok"]


def test_parse_strategy_fields_maps_legacy_priority():
    legacy = [{"field_id": "f1", "key": "pi", "label": "L", "description": "d", "priority": 2}]
    fields = parse_strategy_fields(legacy)
    assert len(fields) == 1 and fields[0].weight == 1.0


def test_normalize_strategy_fields_preserves_existing_ids():
    existing = parse_strategy_fields([
        {"field_id": "fid-a", "key": "purchase_intent", "label": "采购意向",
         "description": "是否购买", "weight": 0.9},
    ])
    normalized = normalize_strategy_fields(
        [
            {"key": "purchase_intent", "label": "采购意向", "description": "是否购买", "weight": 0.9},
            {"key": "technical_depth", "label": "技术关注点", "description": "是否技术", "weight": 0.4},
        ],
        existing=existing,
    )
    assert normalized[0]["field_id"] == "fid-a"
    assert normalized[1]["field_id"] != "fid-a"
    assert normalized[1]["key"] == "technical_depth"
    assert normalized[1]["weight"] == 0.4


def test_normalize_level_accepts_enum_and_aliases():
    for level in ("none", "relevant", "primary"):
        assert normalize_level(level) == level
    assert normalize_level("  PRIMARY ") == "primary"
    assert normalize_level("核心信息") == "primary"
    assert normalize_level("明确相关") == "relevant"
    # 历史四档 mentioned 容错为 relevant
    assert normalize_level("mentioned") == "relevant"
    assert normalize_level("提及") == "relevant"
    for bad in ("", "high", 3, 0.9, None, True):
        assert normalize_level(bad) is None


def test_level_scores_are_three_discrete_values():
    assert LEVEL_SCORES == {"none": 0.0, "relevant": 0.6, "primary": 1.0}


def test_coerce_level_score_maps_enum_and_snaps_numbers():
    assert coerce_level_score("none") == 0.0
    assert coerce_level_score("relevant") == 0.6
    assert coerce_level_score("primary") == 1.0
    # 旧版数值 / 模型漂移：吸附到最近档位
    assert coerce_level_score(0.0) == 0.0
    assert coerce_level_score(0.2) == 0.0
    assert coerce_level_score(0.4) == 0.6
    assert coerce_level_score(0.9) == 1.0
    assert coerce_level_score(1.5) == 1.0
    for bad in (True, "0.8", None, "unknown", [0.5]):
        assert coerce_level_score(bad) is None


def test_snap_boundaries_are_nearest_level():
    assert snap_score(0.29) == 0.0
    assert snap_score(0.3) == 0.6
    assert snap_score(0.79) == 0.6
    assert snap_score(0.8) == 1.0


def test_normalize_scores_filters_unknown_and_clamps():
    normalized = normalize_memory_relevance(
        {"a": 1.5, "b": "none", "c": "0.8", "d": True, "e": "primary", "unknown": 0.9},
        frozenset({"a", "b", "c", "d", "e"}),
    )
    # "0.8" 不是合法级别；布尔被拒；1.5 吸附到 1.0
    assert normalized == {"a": 1.0, "b": 0.0, "e": 1.0}


def test_normalize_returns_none_without_valid_scores():
    assert normalize_memory_relevance(None, frozenset({"a"})) is None
    assert normalize_memory_relevance(["0.5"], frozenset({"a"})) is None
    assert normalize_memory_relevance({"b": "primary"}, frozenset({"a"})) is None
    assert normalize_memory_relevance({"a": "unknown"}, frozenset({"a"})) is None


def test_build_payload_only_contains_scores_without_evidence():
    normalized = normalize_memory_relevance({"a": "primary"}, frozenset({"a"}))
    payload = build_relevance_payload(normalized, {"a": "fid-a", "b": "fid-b"}, "s1")
    assert payload == {
        "strategy_id": "s1",
        "field_ids": {"a": "fid-a"},
        "scores": {"a": 1.0},
    }


def test_build_payload_drops_scores_without_field_id():
    payload = build_relevance_payload({"a": 1.0, "b": 0.6}, {"a": "fid-a"}, "s1")
    assert payload["scores"] == {"a": 1.0}
    assert payload["field_ids"] == {"a": "fid-a"}


def test_build_payload_rejects_empty_strategy_id():
    for bad in (None, "", 123):
        with pytest.raises(ValueError):
            build_relevance_payload({"a": 1.0}, {"a": "fid-a"}, bad)


def test_prompt_requests_three_level_enum():
    fields = (
        StrategyField("fid-a", "purchase_intent", "采购意向", "是否表达购买意图", 2),
    )
    prompt = render_relevance_prompt(fields)
    assert '"none"' in prompt
    assert '"relevant"' in prompt
    assert '"primary"' in prompt
    assert '"mentioned"' not in prompt
    assert "三选一" in prompt
    assert "禁止输出数字" in prompt
    assert "判断步骤" in prompt
    assert "关键词命中不得判" in prompt
    assert "不要外溢" in prompt
    assert '"relevance":{"purchase_intent":"primary"' in prompt
    assert render_relevance_prompt(()) == ""
