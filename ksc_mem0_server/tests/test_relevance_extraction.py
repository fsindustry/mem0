"""抽取链路：策略私有相关性字段注入与 payload 落库测试。"""

from types import SimpleNamespace

from ksc_mem0_server.facts.manager import FactsMemory as KscMemory
from ksc_mem0_server.extraction.pipeline import ExtractionPipeline
from ksc_mem0_server.relevance.schema import StrategyField


def _fields():
    return (
        StrategyField("fid-a", "purchase_intent", "采购意向", "是否表达购买意图", 1.0),
        StrategyField("fid-b", "technical_depth", "技术关注点", "是否涉及技术细节", 0.6),
    )


class _StrategyStore:
    def get_enabled_fact_strategies(self):
        return [{"strategy_id": "s1", "name": "采购策略", "prompt": "只提取采购进展", "fields": _fields()}]


def _pipeline(weight: float):
    pipeline = object.__new__(ExtractionPipeline)
    pipeline.memory = SimpleNamespace(
        config=SimpleNamespace(retrieval_relevance_weight=weight),
        strategy_store=_StrategyStore(),
    )
    return pipeline


def test_default_worker_has_no_relevance():
    pipeline = _pipeline(0.2)
    specs = pipeline._build_worker_specs(SimpleNamespace(custom_instr=None))
    assert specs[0].system_prompt is None
    assert specs[0].relevance_fields == ()


def test_strategy_worker_prompt_includes_relevance_fields():
    pipeline = _pipeline(0.2)
    specs = pipeline._build_worker_specs(SimpleNamespace(custom_instr=None))
    custom = specs[1]
    assert "相关性字段打分" in custom.system_prompt
    assert "purchase_intent" in custom.system_prompt
    assert len(custom.relevance_fields) == 2


def test_weight_zero_still_injects_relevance_fields():
    """写时打分由策略字段决定,与检索权重无关。"""
    pipeline = _pipeline(0.0)
    specs = pipeline._build_worker_specs(SimpleNamespace(custom_instr=None))
    assert "相关性字段打分" in specs[1].system_prompt
    assert len(specs[1].relevance_fields) == 2


class _EmptyFieldStrategyStore:
    def get_enabled_fact_strategies(self):
        return [{"strategy_id": "s1", "name": "无字段策略", "prompt": "只提取事实", "fields": ()}]


def test_strategy_without_fields_skips_relevance_injection():
    pipeline = object.__new__(ExtractionPipeline)
    pipeline.memory = SimpleNamespace(config=SimpleNamespace(), strategy_store=_EmptyFieldStrategyStore())
    specs = pipeline._build_worker_specs(SimpleNamespace(custom_instr=None))
    assert "相关性字段打分" not in specs[1].system_prompt
    assert specs[1].relevance_fields == ()


def test_build_fact_records_writes_strategy_relevance_payload():
    memory = object.__new__(KscMemory)
    records = memory._build_fact_records(
        [{
            "text": "客户计划 Q3 采购 200 台服务器",
            "attributed_to": "user",
            "relevance": {"purchase_intent": "primary", "technical_depth": "relevant", "unknown": "primary"},
        }],
        metadata={"user_id": "u1", "created_at": "2026-12-15T00:00:00+00:00"},
        existing_results=[],
        embed_map={"客户计划 Q3 采购 200 台服务器": [0.1, 0.2]},
        episode_id="ep-1",
        strategy_id="s1",
        relevance_fields=_fields(),
    )
    payload = records[0][3]
    assert payload["relevance"]["strategy_id"] == "s1"
    assert payload["relevance"]["scores"] == {"purchase_intent": 1.0, "technical_depth": 0.6}
    assert payload["relevance"]["field_ids"] == {"purchase_intent": "fid-a", "technical_depth": "fid-b"}


def test_build_fact_records_snaps_legacy_numeric_scores():
    memory = object.__new__(KscMemory)
    records = memory._build_fact_records(
        [{
            "text": "旧版连续分记忆",
            "relevance": {"purchase_intent": 0.85, "technical_depth": "0.2"},
        }],
        metadata={"user_id": "u1"},
        existing_results=[],
        embed_map={"旧版连续分记忆": [0.1]},
        episode_id="ep-1",
        strategy_id="s1",
        relevance_fields=_fields(),
    )
    assert records[0][3]["relevance"]["scores"] == {"purchase_intent": 1.0}


def test_build_memory_payload_strips_caller_relevance():
    memory = object.__new__(KscMemory)
    payload = memory._build_memory_payload(
        "伪造 relevance 的调用方 metadata",
        {"user_id": "u1", "relevance": {"purchase_intent": 1.0}},
        "atomic",
    )
    assert "relevance" not in payload


def test_build_fact_records_skips_invalid_relevance_without_dropping_fact():
    memory = object.__new__(KscMemory)
    records = memory._build_fact_records(
        [{"text": "无相关性字段的事实", "relevance": {"unknown": 0.9}}],
        metadata={"user_id": "u1"},
        existing_results=[],
        embed_map={"无相关性字段的事实": [0.1]},
        episode_id="ep-1",
        strategy_id="s1",
        relevance_fields=_fields(),
    )
    assert len(records) == 1
    assert "relevance" not in records[0][3]