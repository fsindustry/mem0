"""Observer association and ingress adapter edge cases."""

import pytest
from ksc_mem0_server.sensitive.ingress import bind_task, digest_scope, filter_model
from ksc_mem0_server.sensitive.observer import (
    current_observation,
    observation_scope,
    observe_targets,
    restore_observation,
)
from pydantic import BaseModel, Field

# --- observer.target/result -------------------------------------------------


def observe(runtime):
    prepared = runtime.prepare_fields({"messages": [{"role": "user", "content": "手机号：13812345678"}]}, source="v3")
    return prepared.observer


def test_observer_targets_keep_entire_generated_snapshot(runtime):
    observer = observe(runtime)
    long_text = "介绍😀" * 150 + "手机号：13812345678。" * 200 + "末尾✅"
    observer.targets([{"memory_id": "m1", "memory_type": "fact", "text": long_text}])
    record = runtime.store.get_record(observer.record_id)
    target = record["related_targets"][0]
    assert target["preview_status"] == "available"
    assert target["preview_truncated"] is False
    assert target["preview"] == long_text
    assert len(target["preview"]) > 256


def test_observer_targets_zero_targets(runtime):
    observer = observe(runtime)
    observer.targets([])
    record = runtime.store.get_record(observer.record_id)
    assert record.get("related_targets") == []
    assert record["association_status"] == "OBSERVED"


def test_observer_targets_dedup_by_memory_id_and_type(runtime):
    observer = observe(runtime)
    target = {"memory_id": "m1", "memory_type": "fact", "text": "手机号：13812345678"}
    # Cross-call dedup: a second observe with the same key does not duplicate.
    observer.targets([target])
    observer.targets([target])
    record = runtime.store.get_record(observer.record_id)
    assert len(record["related_targets"]) == 1


def test_observer_result_infers_fact_type_after_episode(runtime):
    observer = observe(runtime)
    observer.result(
        {"results": [{"id": "e1", "memory": "ep"}, {"id": "f1", "memory": "fact text"}]},
        default_type="episode",
    )
    record = runtime.store.get_record(observer.record_id)
    types = [t["memory_type"] for t in record["related_targets"]]
    assert types == ["episode", "fact"]


def test_observer_result_falls_back_to_default_for_non_episode(runtime):
    observer = observe(runtime)
    observer.result({"results": [{"id": "x1", "memory": "a"}]}, default_type="raw")
    record = runtime.store.get_record(observer.record_id)
    assert record["related_targets"][0]["memory_type"] == "raw"


def test_observer_result_non_dict_input_does_not_raise(runtime):
    observer = observe(runtime)
    observer.result(None)
    observer.result("not a dict")
    record = runtime.store.get_record(observer.record_id)
    assert record.get("related_targets") == []


def test_observer_targets_preview_exception_retains_id(runtime):
    observer = observe(runtime)
    # A non-string text triggers the preview builder's safe path; id is kept.
    observer.targets([{"memory_id": "m1", "memory_type": "fact", "text": None}])
    record = runtime.store.get_record(observer.record_id)
    target = record["related_targets"][0]
    assert target["memory_id"] == "m1"
    assert target["preview_status"] == "unavailable"


# --- observe_targets / observation_scope / restore --------------------------


def test_observe_targets_uses_current_contextvar(runtime):
    observer = observe(runtime)
    with observation_scope(observer):
        observe_targets([{"memory_id": "m1", "memory_type": "fact", "text": "手机号：13812345678"}])
    record = runtime.store.get_record(observer.record_id)
    assert len(record["related_targets"]) == 1


def test_observe_targets_noop_without_observer():
    assert current_observation() is None
    observe_targets([{"memory_id": "x", "memory_type": "fact", "text": "y"}])  # must not raise


def test_restore_obsersion_version_mismatch_still_binds(runtime):
    observer = observe(runtime)
    observer.runtime.store.records[observer.record_id]["event_id"] = "evt-1"
    with restore_observation("event_id", "evt-1") as restored:
        assert restored is not None
        assert restored.record_id == observer.record_id
        observe_targets([{"memory_id": "m1", "memory_type": "fact", "text": "手机号：13812345678"}])
    record = runtime.store.get_record(observer.record_id)
    assert len(record["related_targets"]) == 1


def test_restore_observation_missing_binding_returns_none(runtime):
    with restore_observation("event_id", "no-such-event") as restored:
        assert restored is None


# --- ingress.digest_scope / filter_model / bind_task ------------------------


def test_digest_scope_user_branch():
    assert digest_scope("user", "u1") == {"user_id": "u1"}
    assert digest_scope("users", "u1") == {"user_id": "u1"}


def test_digest_scope_agent_branch():
    assert digest_scope("agent", "a1") == {"agent_id": "a1"}


class _Model(BaseModel):
    model_config = {"extra": "forbid"}
    # max_length=15 admits the 15-char input "手机号：13812345678" but not its
    # 21-char redacted form "手机号：<手机号_138****5678>".
    name: str = Field(max_length=15)


def test_filter_model_rejects_when_replacement_violates_field_constraint(runtime):
    from fastapi import HTTPException

    assert _Model(name="手机号：13812345678").name == "手机号：13812345678"  # input itself is valid
    with pytest.raises(HTTPException) as error:
        filter_model(_Model(name="手机号：13812345678"), ["name"], source="v1", scope={})
    assert error.value.status_code == 400


def test_filter_model_passes_short_safe_value_without_observer(runtime):
    safe, observer = filter_model(_Model(name="普通文本"), ["name"], source="v1", scope={})
    assert safe.name == "普通文本" and observer is None


def test_bind_task_none_observer_is_noop(runtime):
    # Must not raise when observer is None.
    bind_task(None, "task-1")


def test_bind_task_attaches_task_id(runtime):
    observer = observe(runtime)
    bind_task(observer, "task-99")
    record = runtime.store.get_record(observer.record_id)
    assert record["task_id"] == "task-99"
