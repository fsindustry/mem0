"""三因子（语义/时间/相关性）检索加权的纯逻辑测试。"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ksc_mem0_server.ranking import (
    RankingWeightError,
    RelevanceWeight,
    blend_scores,
    compute_relevance_score,
    compute_time_score,
    current_ranking_override,
    drop_relevance_weight,
    ranking_scope,
    resolve_ranking,
    validate_ranking_override,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def _config(**overrides):
    base = dict(
        retrieval_blend_enabled=True,
        retrieval_semantic_weight=0.8,
        retrieval_time_weight=0.1,
        retrieval_relevance_weight=0.1,
        retrieval_time_half_life_days=7.0,
        retrieval_time_anchor="updated",
        retrieval_missing_time_score=0.5,
        retrieval_decay_curve="exponential",
        retrieval_decay_power_alpha=0.3,
        retrieval_decay_power_t0=30.0,
        retrieval_decay_floor=0.1,
        retrieval_protect_days=0.0,
        retrieval_expire_days=0.0,
        retrieval_expired_score=0.0,
        retrieval_overfetch_max=3.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _field(field_id="fid-1", key="purchase_intent", factor=1.0):
    return RelevanceWeight(field_id=field_id, key=key, factor=factor)


def test_validate_weights_sum_and_semantic_floor():
    with pytest.raises(RankingWeightError):
        validate_ranking_override({"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.3})
    with pytest.raises(RankingWeightError):
        validate_ranking_override({"semantic_weight": 0.4, "time_weight": 0.3, "relevance_weight": 0.3})
    with pytest.raises(RankingWeightError):
        validate_ranking_override({"semantic_weight": 0.8, "bogus": 0.2})
    ok = validate_ranking_override({"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.1})
    assert ok == {"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.1}

    with_overfetch = validate_ranking_override(
        {"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.1, "overfetch_factor": 5}
    )
    assert with_overfetch["overfetch_factor"] == 5
    for bad in (0.5, 11, True, "3"):
        with pytest.raises(RankingWeightError):
            validate_ranking_override(
                {"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.1, "overfetch_factor": bad}
            )


def test_invalid_config_falls_back_to_semantic_only():
    decision = resolve_ranking(_config(retrieval_semantic_weight=0.1))
    assert decision.active is False
    assert decision.semantic_weight == 1.0


def test_override_applies_over_config():
    decision = resolve_ranking(
        _config(), {"semantic_weight": 0.8, "time_weight": 0.0, "relevance_weight": 0.2}
    )
    assert decision.relevance_weight == 0.2


def test_exponential_curve_half_life_7d():
    decision = resolve_ranking(_config())
    payload = {"updated_at": (NOW - timedelta(days=7)).isoformat()}
    assert compute_time_score(payload, NOW, decision) == pytest.approx(0.5)

    thirty = {"updated_at": (NOW - timedelta(days=30)).isoformat()}
    assert compute_time_score(thirty, NOW, decision) == pytest.approx(0.1)


def test_power_curve_still_supported():
    decision = resolve_ranking(
        _config(retrieval_decay_curve="power", retrieval_decay_floor=0.0)
    )
    payload = {"updated_at": (NOW - timedelta(days=30)).isoformat()}
    assert compute_time_score(payload, NOW, decision) == pytest.approx((1 + 30 / 30) ** -0.3)


def test_protection_and_expiry():
    decision = resolve_ranking(
        _config(retrieval_protect_days=7, retrieval_expire_days=365, retrieval_expired_score=0.0)
    )
    fresh = {"updated_at": (NOW - timedelta(days=3)).isoformat()}
    protected = {"updated_at": (NOW - timedelta(days=10)).isoformat()}
    expired = {"updated_at": (NOW - timedelta(days=400)).isoformat()}
    assert compute_time_score(fresh, NOW, decision) == 1.0
    assert compute_time_score(protected, NOW, decision) < 1.0
    assert compute_time_score(expired, NOW, decision) == 0.0


def test_missing_timestamp_is_neutral():
    decision = resolve_ranking(_config())
    assert compute_time_score({}, NOW, decision) == 0.5


def _payload(scores, field_ids=None):
    return {
        "strategy_id": "s1",
        "relevance": {
            "strategy_id": "s1",
            "field_ids": field_ids or {key: f"fid-{key}" for key in scores},
            "scores": scores,
        },
    }


def test_relevance_weighted_by_field_weight():
    fields = (_field("fid-a", "a", 1.0), _field("fid-b", "b", 0.3))
    payload = _payload({"a": 0.9, "b": 0.3})
    expected = (1.0 * 0.9 + 0.3 * 0.3) / (1.0 + 0.3)
    assert compute_relevance_score(payload, fields) == pytest.approx(expected)


def test_relevance_missing_field_not_in_denominator():
    fields = (_field("fid-a", "a", 1.0), _field("fid-b", "b", 0.6))
    payload = _payload({"a": 0.5})
    assert compute_relevance_score(payload, fields) == pytest.approx(0.5)


def test_relevance_stale_field_id_is_ignored():
    fields = (_field("new-id", "a", 1.0),)
    payload = _payload({"a": 0.9}, {"a": "old-id"})
    assert compute_relevance_score(payload, fields) == 0.0


def test_relevance_no_payload_is_zero():
    assert compute_relevance_score(None, (_field(),)) == 0.0
    assert compute_relevance_score({}, (_field(),)) == 0.0


def test_blend_relevance_lifts_memory():
    decision = resolve_ranking(
        _config(retrieval_semantic_weight=0.8, retrieval_time_weight=0.0, retrieval_relevance_weight=0.2)
    )
    results = [
        {"id": "x", "score": 0.9, "payload": {"updated_at": NOW.isoformat()}},
        {"id": "y", "score": 0.85, "payload": {
            "updated_at": NOW.isoformat(),
            "strategy_id": "s1",
            "relevance": {"strategy_id": "s1", "field_ids": {"a": "fid-a"}, "scores": {"a": 1.0}},
        }},
    ]
    blended = blend_scores(
        results, decision,
        strategy_fields={"s1": (_field("fid-a", "a", 1.0),)},
        now=NOW,
    )
    assert blended[0]["id"] == "y"
    assert blended[0]["score_components"]["relevance"] == pytest.approx(1.0)
    assert blended[1]["score_components"]["relevance"] == 0.0


def test_blend_disabled_is_noop():
    decision = resolve_ranking(
        _config(retrieval_semantic_weight=1.0, retrieval_time_weight=0.0, retrieval_relevance_weight=0.0)
    )
    results = [{"id": "a", "score": 0.2, "payload": {}}]
    assert blend_scores(results, decision, now=NOW) == results


def test_drop_relevance_weight_renormalizes_to_one():
    """相关性不可用时，权重按比例回退到语义/时间，保持和为 1。"""
    decision = resolve_ranking(_config(
        retrieval_semantic_weight=0.6, retrieval_time_weight=0.1, retrieval_relevance_weight=0.3,
    ))
    dropped = drop_relevance_weight(decision)
    assert dropped.relevance_weight == 0.0
    assert dropped.semantic_weight == pytest.approx(0.6 / 0.7)
    assert dropped.time_weight == pytest.approx(0.1 / 0.7)
    assert dropped.semantic_weight + dropped.time_weight == pytest.approx(1.0)
    # 已经是 0 时原样返回
    assert drop_relevance_weight(dropped) is dropped


def test_relevance_cross_strategy_isolation():
    """别的策略的 field_id 不能给本策略记忆打分。"""
    proc_fields = (_field("fid-proc", "purchase_intent", 1.0),)
    support_fields = (_field("fid-sup", "urgency", 1.0),)
    payload = _payload({"purchase_intent": 1.0}, {"purchase_intent": "fid-proc"})
    assert compute_relevance_score(payload, proc_fields) == pytest.approx(1.0)
    assert compute_relevance_score(payload, support_fields) == 0.0


def test_ranking_scope_is_context_local():
    """并发请求的 ranking override 互不串扰。"""
    import threading

    results: dict[str, float] = {}

    def run(name: str, rel: float):
        with ranking_scope({"semantic_weight": 1.0 - rel, "time_weight": 0.0, "relevance_weight": rel}):
            decision = resolve_ranking(_config(), current_ranking_override())
            results[name] = decision.relevance_weight

    threads = [threading.Thread(target=run, args=(f"t{i}", i / 10)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [results[f"t{i}"] for i in range(5)] == pytest.approx([i / 10 for i in range(5)])


def test_fetch_limit_is_fixed_3x_with_hard_cap():
    decision = resolve_ranking(
        _config(retrieval_semantic_weight=0.6, retrieval_time_weight=0.2, retrieval_relevance_weight=0.2)
    )
    assert decision.fetch_limit(10) == 30
    assert decision.fetch_limit(1) == 3
    assert decision.fetch_limit(10000) == 16384
    semantic_only = resolve_ranking(
        _config(retrieval_semantic_weight=1.0, retrieval_time_weight=0.0, retrieval_relevance_weight=0.0)
    )
    assert semantic_only.fetch_limit(10) == 10


def test_overfetch_factor_per_request_and_config_clamp():
    override = resolve_ranking(
        _config(), {"semantic_weight": 0.8, "time_weight": 0.1, "relevance_weight": 0.1, "overfetch_factor": 5}
    )
    assert override.overfetch_max == 5.0
    assert resolve_ranking(_config(retrieval_overfetch_max=100)).overfetch_max == 10.0
    assert resolve_ranking(_config(retrieval_overfetch_max=0.2)).overfetch_max == 1.0