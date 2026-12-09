"""A2 e2e:feat add/update 路径接入 per-product SensitiveRuntime 后,真正执行脱敏 + 审计关联。

复用 sensitive_conftest.MemoryStore(内存 DAO + DEFINITIONS 规则)构造启用态 SensitiveRuntime,
挂到 mock ProductRuntime.sensitive;facts 用 MagicMock 接 add 返回值,验证:
  - messages 内容被脱敏(<手机号_138****5678>)后传给 facts.add,原文不变;
  - 生成 FILTERED sensitive record;
  - observer 把产出的 memory ID 关联到 record(related_targets,memory_type=raw)。
  - update 路径同理(data 脱敏 + record)。
关闭态(enabled=False)原样透传、无 record、observer=None。
"""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from ksc_mem0_server.api.memories import get_runtime as memories_get_runtime
from ksc_mem0_server.app import create_app
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.tests.sensitive_conftest import MemoryStore

PHONE = "手机号：13812345678"
SANITIZED = "手机号：<手机号_138****5678>"


def _build_sensitive(enabled=True):
    store = MemoryStore()
    runtime = SensitiveRuntime(store, config_store=store.config_store, enabled=enabled)
    runtime.initialize()
    return runtime


@pytest.fixture
def sensitive_enabled():
    runtime = _build_sensitive(enabled=True)
    yield runtime
    runtime.cache.stop()
    runtime.cache.join(1)


@pytest.fixture
def sensitive_disabled():
    runtime = _build_sensitive(enabled=False)
    yield runtime
    runtime.cache.stop()
    runtime.cache.join(1)


def _mock_runtime(sensitive):
    mock_facts = MagicMock()
    mock_facts.add.return_value = {"results": [{"id": "mem-1", "memory": SANITIZED, "event": "ADD"}]}
    mock_facts._atomic_fact_enabled = False  # 显式设,避免 MagicMock-truthy 干扰 kind 判定
    rt = MagicMock()
    rt.facts = mock_facts
    rt.sensitive = sensitive
    rt.get_fact_prompt.return_value = None
    return rt, mock_facts


def _post(client, payload):
    return client.post("/memories", json=payload, headers={"X-Product-Id": "p1"})


def test_add_memories_sanitizes_and_records(sensitive_enabled, pg_settings):
    rt, mock_facts = _mock_runtime(sensitive_enabled)
    app = create_app()
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = _post(client, {"messages": [{"role": "user", "content": PHONE}], "user_id": "u1", "infer": False})

    assert r.status_code == 200
    # 1) 传给 facts.add 的 messages 已脱敏
    sent = mock_facts.add.call_args.args[0]
    assert sent[0]["content"] == SANITIZED
    # 2) 生成 FILTERED record
    records = list(sensitive_enabled.store.records.values())
    assert len(records) == 1
    assert records[0]["status"] == "FILTERED"
    assert records[0]["source"] == "v1"
    # 3) observer 关联产出 memory ID(infer=False → kind=raw)
    targets = records[0].get("related_targets") or []
    assert any(t["memory_id"] == "mem-1" and t["memory_type"] == "raw" for t in targets)


def test_add_memories_uses_episode_kind_when_atomic_and_infer(sensitive_enabled, pg_settings):
    rt, mock_facts = _mock_runtime(sensitive_enabled)
    mock_facts._atomic_fact_enabled = True
    # 两步抽取:首条 episode + 后续 fact(均带 id)
    mock_facts.add.return_value = {"results": [{"id": "ep-1", "memory": "ep"}, {"id": "f-1", "memory": "f"}]}
    app = create_app()
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = _post(client, {"messages": [{"role": "user", "content": PHONE}], "user_id": "u1", "infer": True})

    assert r.status_code == 200
    record = next(iter(sensitive_enabled.store.records.values()))
    targets = record.get("related_targets") or []
    # episode kind + atomic enabled + infer:首条 episode,后续 fact(observer.result 语义)
    assert targets[0]["memory_id"] == "ep-1" and targets[0]["memory_type"] == "episode"
    assert targets[1]["memory_id"] == "f-1" and targets[1]["memory_type"] == "fact"


def test_update_memory_sanitizes_data(sensitive_enabled, pg_settings):
    rt, mock_facts = _mock_runtime(sensitive_enabled)
    app = create_app()
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = client.put("/memories/m-1", json={"data": PHONE}, headers={"X-Product-Id": "p1"})

    assert r.status_code == 200
    # data 脱敏后传给 facts.update
    assert mock_facts.update.call_args.kwargs["data"] == SANITIZED
    record = next(iter(sensitive_enabled.store.records.values()))
    assert record["source"] == "update" and record["status"] == "FILTERED"


def test_add_memories_passthrough_when_disabled(sensitive_disabled, pg_settings):
    rt, mock_facts = _mock_runtime(sensitive_disabled)
    app = create_app()
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = _post(client, {"messages": [{"role": "user", "content": PHONE}], "user_id": "u1", "infer": False})

    assert r.status_code == 200
    # 关闭态:原样透传,无脱敏,无 record,无 observer
    sent = mock_facts.add.call_args.args[0]
    assert sent[0]["content"] == PHONE
    assert len(sensitive_disabled.store.records) == 0
