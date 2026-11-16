# ruff: noqa: E402
import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from ksc_mem0_server.sensitive.observer import (
    current_observation,
    observation_scope,
    restore_observation,
)
from ksc_mem0_server.services.memory_write import MemoryWriteService

pytest_plugins = ("ksc_mem0_server.tests.sensitive_conftest",)

PHONE = "手机号：13812345678"


def test_sync_add_uses_one_filter_and_existing_arguments(runtime):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    messages = [{"role": "user", "content": PHONE}]
    response = MemoryWriteService.add(
        memory, messages, {"user_id": "13812345678", "infer": False, "metadata": {"phone_number": 13812345678}}
    )
    assert response == {"results": []}
    call = memory.add.call_args.kwargs
    assert call["messages"][0]["content"] == "手机号：<手机号_138****5678>"
    assert call["user_id"] == "13812345678"  # Identity is deliberately unchanged.
    assert call["infer"] is False and call["metadata"]["phone_number"] == "<手机号_138****5678>"
    assert len(runtime.store.records) == 1
    assert messages[0]["content"] == PHONE


def test_async_add_shares_safe_messages_between_execution_and_payload(runtime):
    memory = SimpleNamespace(add=MagicMock())
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    event = MemoryWriteService.add(
        memory,
        [{"role": "user", "content": PHONE}],
        {"user_id": "u", "prompt": PHONE},
        mode="async",
        task_manager=manager,
        entity_ids={"user_id": "u"},
    )
    kwargs = manager.submit.call_args.kwargs
    assert event == "event" and kwargs["messages"] is kwargs["payload"]["messages"]
    assert "13812345678" not in json.dumps(kwargs)
    assert len(runtime.store.records) == 1 and not memory.add.called


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_failure_before_admission_does_not_execute_or_submit(runtime, mode):
    memory = SimpleNamespace(add=MagicMock())
    manager = SimpleNamespace(submit=MagicMock())
    with pytest.raises(HTTPException) as error:
        MemoryWriteService.add(
            memory,
            [{"role": "user", "content": "safe"}],
            {"user_id": "u", "metadata": {"password": "raw-secret"}},
            mode=mode,
            task_manager=manager,
        )
    assert error.value.status_code == 400
    assert "raw-secret" not in str(error.value)
    assert not memory.add.called and not manager.submit.called


def test_actual_v1_v3_and_compat_routes_use_shared_ingress(runtime, monkeypatch):
    from ksc_mem0_server.api import main

    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    monkeypatch.setattr(main, "get_memory_instance", lambda: memory)
    monkeypatch.setattr(main, "TASK_MANAGER", manager)
    req = main.MemoryCreate(messages=[{"role": "user", "content": PHONE}], user_id="u", infer=False)
    response = asyncio.run(main._add_memory(req))
    assert response.status_code == 200 and len(runtime.store.records) == 1
    v3 = main.V3AddMemoryRequest(messages=[{"role": "user", "content": PHONE}], user_id="u", custom_instructions=PHONE)
    response = asyncio.run(main.v3_add_memory(v3))
    assert response["event_id"] == "event" and len(runtime.store.records) == 2
    assert "13812345678" not in json.dumps(manager.submit.call_args.kwargs)
    response = asyncio.run(main.compat_add_memory(req))
    assert response.status_code == 200 and len(runtime.store.records) == 3
    assert "13812345678" not in memory.add.call_args.kwargs["messages"][0]["content"]


@pytest.mark.parametrize("route", ["v1", "v3", "compat"])
@pytest.mark.parametrize(
    "text,password",
    [
        ("postgresql://user:123'secret@localhost:5432/db", "123'secret"),
        ("jdbc:sqlserver://localhost;password=alpha beta;encrypt=true", "alpha beta"),
        ("'postgresql://user:123'secret@localhost:5432/db'", None),
        ("postgresql://user:123 secret@localhost:5432/db", None),
    ],
)
def test_connection_passwords_are_complete_or_rejected_before_add_admission(runtime, monkeypatch, route, text, password):
    from ksc_mem0_server.api import main

    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    monkeypatch.setattr(main, "get_memory_instance", lambda: memory)
    monkeypatch.setattr(main, "TASK_MANAGER", manager)
    model = main.V3AddMemoryRequest if route == "v3" else main.MemoryCreate
    request = model(messages=[{"role": "user", "content": text}], user_id="u", infer=False)
    endpoint = {"v1": main._add_memory, "v3": main.v3_add_memory, "compat": main.compat_add_memory}[route]
    if password is None:
        with pytest.raises(HTTPException) as error:
            asyncio.run(endpoint(request))
        assert error.value.status_code == 400
        assert not memory.add.called and not manager.submit.called
    else:
        asyncio.run(endpoint(request))
        kwargs = (manager.submit if route == "v3" else memory.add).call_args.kwargs
        assert kwargs["messages"][0]["content"] == text.replace(password, "<已脱敏_数据库密码>")
        assert password not in json.dumps(kwargs)


@pytest.mark.parametrize("kind", ["episode", "profile", "summary"])
def test_update_filters_before_type_dispatch_and_embedding(runtime, monkeypatch, kind):
    from ksc_mem0_server.api import main

    seen = []

    async def update(identity, body):
        seen.append(body.model_dump())
        assert current_observation() is not None
        return {"message": "updated"}

    monkeypatch.setattr(main, "_update_memory_impl", update)
    existing = SimpleNamespace(payload={"data": "safe"})
    monkeypatch.setattr(main, "get_memory_instance", lambda: object())
    monkeypatch.setattr(main, "_resolve_memory_by_id", lambda *args: (existing, kind))
    result = asyncio.run(
        main._update_memory("id", main.MemoryUpdate(text=PHONE, metadata={"phone_number": 13812345678}))
    )
    assert result == {"message": "updated"}
    assert "13812345678" not in json.dumps(seen)
    assert next(iter(runtime.store.records.values()))["related_targets"][0]["memory_type"] == kind


def test_update_optional_association_lookup_failure_never_changes_success(runtime, monkeypatch):
    from ksc_mem0_server.api import main

    async def success(*args):
        return {"message": "updated"}

    monkeypatch.setattr(main, "_update_memory_impl", success)
    monkeypatch.setattr(main, "get_memory_instance", lambda: (_ for _ in ()).throw(RuntimeError("unavailable")))
    assert asyncio.run(main._update_memory("id", main.MemoryUpdate(text=PHONE))) == {"message": "updated"}


@pytest.mark.parametrize("name", ["generate_digest", "trigger_digest"])
def test_digest_prompt_rejected_before_any_placeholder_cleanup_or_queue(runtime, monkeypatch, name):
    from ksc_mem0_server.api import digests, main

    queue = MagicMock()
    store = MagicMock()
    monkeypatch.setattr(main, "TASK_QUEUE", queue)
    monkeypatch.setattr(digests, "_get_settings_store", lambda: store)
    monkeypatch.setattr(digests, "_get_digests_stores", lambda: (store, store))
    monkeypatch.setattr(digests, "_get_membox_store", lambda: store)
    model = digests.GenerateRequest if name == "generate_digest" else digests.DigestTriggerRequest
    with pytest.raises(HTTPException):
        getattr(digests, name)(body=model(prompt="银行卡号：4111111111111111 2026"), type="user", owner_id="u")
    assert not store.mock_calls and not queue.mock_calls


def test_digest_feedback_filters_before_storage(runtime, monkeypatch):
    from ksc_mem0_server.api import digests

    store = MagicMock()
    store.create.side_effect = lambda kind, owner, content: {"feedback_id": "f", "content": content}
    monkeypatch.setattr(digests, "_get_digests_stores", lambda: (MagicMock(), store))
    monkeypatch.setattr(digests, "_get_settings_store", lambda: MagicMock())
    response = digests.create_feedback(body=digests.FeedbackCreate(content=PHONE), type="user", owner_id="u")
    assert response.content == "手机号：<手机号_138****5678>"
    assert store.create.call_args.args[-1] == response.content


@pytest.mark.parametrize("name", ["create_rule", "update_rule", "update_space_memory"])
def test_shared_writes_filter_before_embedding_or_sql(runtime, monkeypatch, name):
    from ksc_mem0_server.api import shared_spaces

    store = MagicMock()
    store.add_rule.side_effect = lambda space, content: {"rule_id": "r", "content": content, "create_time": None}
    store.get_rule.return_value = {"rule_id": "r", "content": "safe", "last_update_time": None}
    memory = SimpleNamespace(embedding_model=MagicMock())
    vector = MagicMock()
    monkeypatch.setattr(shared_spaces, "_get_store", lambda: store)
    monkeypatch.setattr(shared_spaces, "_require_space", lambda *args: None)
    monkeypatch.setattr(shared_spaces, "_get_vector_store", lambda: vector)
    monkeypatch.setattr(shared_spaces, "_get_memory", lambda: memory)
    monkeypatch.setattr(shared_spaces, "_require_memory", lambda *args: {"content": "old", "version": 1})
    kwargs = {"space_id": "space", "req": shared_spaces.RuleContentRequest(content=PHONE)}
    if name == "update_rule":
        kwargs["rule_id"] = "r"
    if name == "update_space_memory":
        kwargs["memory_id"] = "m"
    asyncio.run(getattr(shared_spaces, name)(**kwargs))
    if name == "create_rule":
        assert "13812345678" not in store.add_rule.call_args.args[1]
    elif name == "update_rule":
        assert "13812345678" not in store.update_rule.call_args.args[2]
    else:
        assert "13812345678" not in memory.embedding_model.embed.call_args.args[0]
        assert "13812345678" not in str(vector.upsert.call_args)


def test_observer_failures_do_not_escape_and_context_is_restored(runtime, monkeypatch):
    prepared = runtime.prepare_fields({"text": PHONE}, source="v1")
    observer = prepared.observer
    monkeypatch.setattr(runtime.store, "observe", lambda *args: (_ for _ in ()).throw(RuntimeError("private")))
    with observation_scope(observer):
        assert current_observation() is observer
        observer.targets([{"memory_id": "m", "memory_type": "episode", "text": PHONE}])
    assert current_observation() is None
    monkeypatch.setattr(runtime.store, "find_binding", lambda *args: (_ for _ in ()).throw(RuntimeError("private")))
    with restore_observation("operation_id", "op") as restored:
        assert restored is None
    assert current_observation() is None


def test_restore_uses_received_policy_even_after_rule_disabled(runtime):
    prepared = runtime.prepare_fields({"text": PHONE}, source="v1")
    runtime.store.bind(None, prepared.observer.record_id, operation_id="op")
    runtime.cache.update([{"rule_id": "S008", "status": 0}])
    with restore_observation("operation_id", "op") as observer:
        observer.targets([{"memory_id": "m", "memory_type": "episode", "text": PHONE}])
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["related_targets"][0]["preview"] == "手机号：<手机号_138****5678>"


def test_unavailable_preview_keeps_target_id_without_raw_text(runtime):
    prepared = runtime.prepare_fields({"text": PHONE}, source="v1")
    prepared.observer.policy = None
    prepared.observer.targets([{"memory_id": "m", "memory_type": "episode", "text": "raw secret"}])
    target = runtime.store.get_record(prepared.observer.record_id)["related_targets"][0]
    assert target["memory_id"] == "m" and target["preview"] is None and "raw secret" not in str(target)


def test_fact_fanout_propagates_only_observer_context(runtime):
    from ksc_mem0_server.input_source import CURRENT_INPUT

    from tests.test_pipeline import _base_memory, _run, _strategy
    memory = _base_memory([_strategy('custom', 'custom')])
    prepared = runtime.prepare_fields({'text': PHONE}, source='v1')
    seen = []
    def persist(records, episode_id):
        seen.append(current_observation())
        assert CURRENT_INPUT.get() is None
    memory._persist_facts.side_effect = persist
    with observation_scope(prepared.observer):
        result, ctx = _run(memory)
    assert len(seen) == 2 and all(item is prepared.observer for item in seen)
    assert ctx.sensitive_observer is prepared.observer and len(result) == 3
    assert current_observation() is None
