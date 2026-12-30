"""会话列表 REST API 路由单元测试(api/sessions.py)— feat PG 架构适配版。

适配自 v2.4 test_sessions_api.py,主要变更:
  - 鉴权: dependency_overrides[get_runtime] 旁路(非 AuthContext/get_auth_context)
  - operations: runtime.input_operations(非 MEMORY_MANAGER._input_operations)
  - memory: runtime.facts(非 get_memory_instance())
  - vector_store: list() + 内存分页(非 list_paginated/count)
  - atomic_store: list() per-episode(非 {"episode_id": {"in": [...]}})
  - 无 503 持久化检查(runtime 总有 input_operations)→ 跳过 503 用例
  - 无 try/except 错误捕获 → 500 用例适配为 raise_server_exceptions=False + 响应体不泄露
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from ksc_mem0_server.api.sessions import (
    _format_session_memory_item,
    _parse_session_time_range,
    get_runtime,
)
from ksc_mem0_server.app import create_app

PRIVATE_TEXT = "synthetic upstream stack trace"


@pytest.fixture
def app_client():
    """TestClient with mocked ProductRuntime via dependency_overrides.

    Yields (client, mock_runtime) where mock_runtime.input_operations and
    mock_runtime.facts are MagicMocks that tests configure as needed.
    Does not trigger lifespan (no PG connection required).
    """
    app = create_app()
    rt = MagicMock()
    app.dependency_overrides[get_runtime] = lambda: rt
    test_client = TestClient(app, raise_server_exceptions=False)
    try:
        yield test_client, rt
    finally:
        test_client.close()
        app.dependency_overrides.clear()


def _session_row(operation_id="op-1", user_id="u-1", run_id="r-1", content=None, status="SUCCEEDED"):
    return {
        "id": operation_id,
        "user_id": user_id,
        "run_id": run_id,
        "content": content if content is not None else [{"role": "user", "content": "周末行程"}],
        "status": status,
        "created_at": "2026-12-15T01:55:00.000000Z",
    }


def _mem(mid, payload):
    """构造带 id/payload 的记忆对象,模拟 pgvector 输出行。"""
    return SimpleNamespace(id=mid, payload=payload)


def _episode(mid, *, data, strategy_id="default", created_at="2026-12-15T01:55:01Z", updated_at=None):
    return _mem(
        mid,
        {
            "data": data,
            "strategy_type": "episode",
            "strategy_id": strategy_id,
            "created_at": created_at,
            "updated_at": updated_at,
            "data_id": "op-1",
            "user_id": "u-1",
            "memory_type": "episode",
        },
    )


def _fact(mid, episode_id, *, data, strategy_id="custom-1"):
    return _mem(
        mid,
        {
            "data": data,
            "strategy_type": "fact",
            "strategy_id": strategy_id,
            "created_at": "2026-12-15T01:55:02Z",
            "updated_at": "2026-12-15T01:55:02Z",
            "episode_id": episode_id,
            "user_id": "u-1",
        },
    )


# --------------------------------------------------------------------------- #
# GET /v1/sessions/ — 会话列表
# --------------------------------------------------------------------------- #


def test_list_sessions_returns_drf_pagination_and_passes_filters(app_client):
    client, rt = app_client
    operations = rt.input_operations
    operations.list_sessions.return_value = {
        "count": 1,
        "next": None,
        "previous": None,
        "results": [_session_row()],
    }
    r = client.get(
        "/v1/sessions/",
        params={
            "user_id": "u-1",
            "run_id": "r-1",
            "id": "op-1",
            "text": "周末",
            "starttime": "2026-12-15T00:00:00Z",
            "endtime": "2026-12-16T00:00:00Z",
            "page": 1,
            "page_size": 20,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"count", "next", "previous", "results"}
    item = body["results"][0]
    assert set(item) == {"id", "user_id", "run_id", "content", "status", "created_at"}
    assert item["content"] == [{"role": "user", "content": "周末行程"}]
    operations.list_sessions.assert_called_once_with(
        user_id="u-1",
        run_id="r-1",
        operation_id="op-1",
        text="周末",
        start_time=datetime(2026, 12, 15),
        end_time=datetime(2026, 12, 16),
        page=1,
        page_size=20,
    )


def test_list_sessions_empty_results_array_when_no_match(app_client):
    client, rt = app_client
    rt.input_operations.list_sessions.return_value = {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }
    r = client.get("/v1/sessions/", params={"user_id": "nobody"})
    assert r.status_code == 200
    assert r.json() == {"count": 0, "next": None, "previous": None, "results": []}


def test_list_sessions_text_without_scope_is_400(app_client):
    client, rt = app_client
    r = client.get("/v1/sessions/", params={"text": "周末"})
    assert r.status_code == 400
    assert r.json()["detail"] == "text filter requires user_id, run_id, id, or a time range"
    rt.input_operations.list_sessions.assert_not_called()


@pytest.mark.parametrize("scope", ["user_id=u-1", "id=op-1"])
def test_list_sessions_text_with_scope_is_allowed(app_client, scope):
    client, rt = app_client
    rt.input_operations.list_sessions.return_value = {"count": 0, "next": None, "previous": None, "results": []}
    r = client.get("/v1/sessions/", params=f"text=周末&{scope}")
    assert r.status_code == 200
    rt.input_operations.list_sessions.assert_called_once()


def test_list_sessions_text_with_time_range_is_allowed(app_client):
    client, rt = app_client
    rt.input_operations.list_sessions.return_value = {"count": 0, "next": None, "previous": None, "results": []}
    r = client.get(
        "/v1/sessions/",
        params={"text": "周末", "starttime": "2026-12-15T00:00:00Z", "endtime": "2026-12-16T00:00:00Z"},
    )
    assert r.status_code == 200


@pytest.mark.parametrize(
    ("starttime", "endtime"),
    [("2026-12-15T00:00:00Z", None), (None, "2026-12-15T00:00:00Z")],
)
def test_list_sessions_time_range_must_be_paired_422(app_client, starttime, endtime):
    client, rt = app_client
    params = {}
    if starttime:
        params["starttime"] = starttime
    if endtime:
        params["endtime"] = endtime
    r = client.get("/v1/sessions/", params=params)
    assert r.status_code == 422
    assert "must be provided together" in r.json()["detail"]
    rt.input_operations.list_sessions.assert_not_called()


@pytest.mark.parametrize("starttime", ["not-a-date", "2026-13-40T00:00:00Z"])
def test_list_sessions_time_range_invalid_format_422(app_client, starttime):
    client, _ = app_client
    r = client.get("/v1/sessions/", params={"starttime": starttime, "endtime": "2026-12-16T00:00:00Z"})
    assert r.status_code == 422
    assert "invalid starttime" in r.json()["detail"]


def test_list_sessions_time_range_start_after_end_422(app_client):
    client, _ = app_client
    r = client.get(
        "/v1/sessions/", params={"starttime": "2026-12-16T00:00:00Z", "endtime": "2026-12-15T00:00:00Z"}
    )
    assert r.status_code == 422
    assert "must not be later than endtime" in r.json()["detail"]


def test_list_sessions_time_range_exceeds_30_days_400(app_client):
    client, _ = app_client
    r = client.get(
        "/v1/sessions/", params={"starttime": "2026-11-01T00:00:00Z", "endtime": "2026-12-15T00:00:00Z"}
    )
    assert r.status_code == 400
    assert "exceeds 30 days" in r.json()["detail"]


def test_list_sessions_time_range_normalizes_offsets_to_utc(app_client):
    client, rt = app_client
    rt.input_operations.list_sessions.return_value = {"count": 0, "next": None, "previous": None, "results": []}
    r = client.get(
        "/v1/sessions/", params={"starttime": "2026-12-15T08:00:00+08:00", "endtime": "2026-12-15T01:00:00Z"}
    )
    assert r.status_code == 200
    # +08:00 的 08:00 与 UTC 的 00:00 同一时刻,故 start(00:00Z) < end(01:00Z) 合法。
    rt.input_operations.list_sessions.assert_called_once_with(
        user_id=None,
        run_id=None,
        operation_id=None,
        text=None,
        start_time=datetime(2026, 12, 15),
        end_time=datetime(2026, 12, 15, 1),
        page=1,
        page_size=100,
    )


@pytest.mark.parametrize(("page", "page_size"), [("0", "10"), ("1", "0"), ("1", "201"), ("-1", "10")])
def test_list_sessions_rejects_invalid_pagination_422(app_client, page, page_size):
    client, rt = app_client
    r = client.get("/v1/sessions/", params={"page": page, "page_size": page_size})
    assert r.status_code == 422
    rt.input_operations.list_sessions.assert_not_called()


def test_list_sessions_503_when_input_persistence_disabled():
    """SKIP: feat 的 sessions.py 无持久化检查 — runtime 总有 input_operations。"""
    pytest.skip("feat sessions.py has no input-persistence-disabled 503 guard; runtime always has .input_operations")


def test_list_sessions_500_response_does_not_leak_internal_detail(app_client):
    """feat gap: sessions.py 无 try/except,错误直接传播为 Starlette 500。

    响应体不泄露内部细节(Starlette 返回 generic "Internal Server Error"),
    但 caplog 中 Starlette 会记录完整 traceback(含 PRIVATE_TEXT)— v2.4 的 caplog 断言不适用。
    """
    client, rt = app_client
    rt.input_operations.list_sessions.side_effect = RuntimeError(PRIVATE_TEXT)
    r = client.get("/v1/sessions/")
    assert r.status_code == 500
    assert PRIVATE_TEXT not in r.text


# --------------------------------------------------------------------------- #
# GET /v1/sessions/{id}/messages/ — 会话消息
# --------------------------------------------------------------------------- #


def test_get_session_messages_returns_original_messages(app_client):
    client, rt = app_client
    rt.input_operations.get_session_messages.return_value = {
        "count": 2,
        "next": "/v1/sessions/op-1/messages/?page=1&page_size=1",
        "previous": None,
        "results": [{"role": "user", "content": "请帮我安排周末行程。"}],
    }
    r = client.get("/v1/sessions/op-1/messages/", params={"page": 1, "page_size": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["results"][0] == {"role": "user", "content": "请帮我安排周末行程。"}
    rt.input_operations.get_session_messages.assert_called_once_with("op-1", page=1, page_size=1)


def test_get_session_messages_404_when_not_visible(app_client):
    client, rt = app_client
    rt.input_operations.get_session_messages.return_value = None
    r = client.get("/v1/sessions/missing/messages/")
    assert r.status_code == 404
    assert r.json()["detail"] == "Session not found or not visible"


def test_get_session_messages_503_when_persistence_disabled():
    """SKIP: feat 的 sessions.py 无持久化检查。"""
    pytest.skip("feat sessions.py has no input-persistence-disabled 503 guard")


def test_get_session_messages_500_response_does_not_leak_internal_detail(app_client):
    """feat gap: sessions.py 无 try/except — 错误传播为 Starlette 500,响应体不泄露。"""
    client, rt = app_client
    rt.input_operations.get_session_messages.side_effect = RuntimeError(PRIVATE_TEXT)
    r = client.get("/v1/sessions/op-1/messages/")
    assert r.status_code == 500
    assert PRIVATE_TEXT not in r.text


# --------------------------------------------------------------------------- #
# GET /v1/sessions/{id}/memories/ — 会话关联记忆
# --------------------------------------------------------------------------- #


def _setup_facts_mock(memory, facts_by_episode):
    """配置 memory.atomic_store.list 按 episode_id 返回不同 fact 列表。"""

    def mock_atomic_list(*, filters, top_k):
        return facts_by_episode.get(filters["episode_id"], [])

    memory.atomic_store.list.side_effect = mock_atomic_list


def test_get_session_memories_404_when_session_missing(app_client):
    client, rt = app_client
    rt.input_operations.get_session_target.return_value = None
    r = client.get("/v1/sessions/missing/memories/")
    assert r.status_code == 404
    assert r.json()["detail"] == "Session not found or not visible"


@pytest.mark.parametrize("status", ["PENDING", "RUNNING", "FAILED"])
def test_get_session_memories_409_when_not_succeeded(app_client, status):
    client, rt = app_client
    rt.input_operations.get_session_target.return_value = (status, None)
    r = client.get("/v1/sessions/op-1/memories/")
    assert r.status_code == 409
    assert r.json()["detail"] == "Session input has not succeeded"


def test_get_session_memories_returns_two_level_with_nested_facts(app_client):
    client, rt = app_client
    operations = rt.input_operations
    memory = rt.facts
    operations.get_session_target.return_value = ("SUCCEEDED", None)
    ep1, ep2 = _episode("ep-1", data="用户计划周六下午出发"), _episode("ep-2", data="用户想吃日料")
    memory.vector_store.list.return_value = [ep1, ep2]
    _setup_facts_mock(memory, {
        "ep-1": [_fact("f-1", "ep-1", data="用户计划周六出发"), _fact("f-2", "ep-1", data="周六下午出发")],
        "ep-2": [_fact("f-3", "ep-2", data="想吃日料")],
    })

    r = client.get("/v1/sessions/op-1/memories/")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2  # 一级 episode 数
    assert len(body["results"]) == 2
    # 一级 episode 格式:memory_type 取 strategy_type,去 categories,metadata 保留 strategy_type/strategy_id
    ep_item = body["results"][0]
    assert ep_item["id"] == "ep-1"
    assert ep_item["memory"] == "用户计划周六下午出发"
    assert ep_item["memory_type"] == "episode"
    assert "categories" not in ep_item
    assert ep_item["metadata"] == {"strategy_type": "episode", "strategy_id": "default"}
    # 内部字段不外露
    assert "data_id" not in ep_item and "user_id" not in ep_item
    # 二级 fact 按 episode_id 分组嵌套
    assert [f["id"] for f in ep_item["facts"]] == ["f-1", "f-2"]
    fact_item = ep_item["facts"][0]
    assert fact_item["memory_type"] == "fact"
    assert fact_item["metadata"] == {"strategy_type": "fact", "strategy_id": "custom-1"}
    assert body["results"][1]["facts"][0]["id"] == "f-3"


def test_update_id_reads_current_episode_and_facts_without_a_new_add(app_client):
    """UPDATE 场景:get_session_target 返回 (SUCCEEDED, ep-1),走 vector_store.get 而非 list。"""
    client, rt = app_client
    operations = rt.input_operations
    memory = rt.facts
    operations.get_session_target.return_value = ("SUCCEEDED", "ep-1")
    memory.vector_store.get.return_value = _episode("ep-1", data="updated")
    _setup_facts_mock(memory, {"ep-1": [_fact("f-1", "ep-1", data="current")]})

    path = "/v1/sessions/op-edit/memories/"
    response = client.get(path)
    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["memory"] == "updated" and item["facts"][0]["memory"] == "current"
    memory.vector_store.get.assert_called_once_with(vector_id="ep-1")
    memory.vector_store.list.assert_not_called()
    # page=2 时 update_target 分支不返回 episode(page != 1)
    assert client.get(path, params={"page": 2}).json()["results"] == []
    # get 返回 None 时 count=0
    memory.vector_store.get.return_value = None
    assert client.get(path).json()["count"] == 0


def test_get_session_memories_paginates_on_episode_boundary(app_client):
    """feat 用 vector_store.list 取全部 episode 后内存分页,而非 list_paginated+count。"""
    client, rt = app_client
    operations = rt.input_operations
    memory = rt.facts
    operations.get_session_target.return_value = ("SUCCEEDED", None)
    episodes = [_episode(f"ep-{i}", data=f"主题{i}") for i in range(3)]
    memory.vector_store.list.return_value = episodes
    memory.atomic_store.list.return_value = []  # 无 fact

    # page 1: 前 2 条
    r = client.get("/v1/sessions/op-1/memories/", params={"page": 1, "page_size": 2})
    body = r.json()
    assert body["count"] == 3
    assert len(body["results"]) == 2
    assert body["next"] == "/v1/sessions/op-1/memories/?page=2&page_size=2"
    assert body["previous"] is None

    # page 2: 最后 1 条
    r2 = client.get("/v1/sessions/op-1/memories/", params={"page": 2, "page_size": 2})
    body2 = r2.json()
    assert body2["count"] == 3
    assert len(body2["results"]) == 1
    assert body2["next"] is None
    assert body2["previous"] == "/v1/sessions/op-1/memories/?page=1&page_size=2"
    # 二级 fact 查询用本页 episode 的 id 做 per-episode 查询(非 {"in": [...]})
    memory.atomic_store.list.assert_called_with(filters={"episode_id": "ep-2"}, top_k=10000)


def test_get_session_memories_empty_when_no_episodes(app_client):
    client, rt = app_client
    rt.input_operations.get_session_target.return_value = ("SUCCEEDED", None)
    rt.facts.vector_store.list.return_value = []
    r = client.get("/v1/sessions/op-1/memories/")
    assert r.status_code == 200
    assert r.json() == {"count": 0, "next": None, "previous": None, "results": []}


def test_get_session_memories_503_when_persistence_disabled():
    """SKIP: feat 的 sessions.py 无持久化检查。"""
    pytest.skip("feat sessions.py has no input-persistence-disabled 503 guard")


def test_get_session_memories_500_response_does_not_leak_internal_detail(app_client):
    """feat gap: sessions.py 无 try/except — 错误传播为 Starlette 500,响应体不泄露。"""
    client, rt = app_client
    rt.input_operations.get_session_target.return_value = ("SUCCEEDED", None)
    rt.facts.vector_store.list.side_effect = RuntimeError(PRIVATE_TEXT)
    r = client.get("/v1/sessions/op-1/memories/")
    assert r.status_code == 500
    assert PRIVATE_TEXT not in r.text


# --------------------------------------------------------------------------- #
# 辅助函数直接单测
# --------------------------------------------------------------------------- #


def test_parse_session_time_range_none_when_both_absent():
    assert _parse_session_time_range(None, None) == (None, None)


def test_parse_session_time_range_strips_z_to_naive_utc():
    start, end = _parse_session_time_range("2026-12-15T00:00:00Z", "2026-12-16T00:00:00Z")
    assert start == datetime(2026, 12, 15)
    assert end == datetime(2026, 12, 16)
    assert start.tzinfo is None


def test_parse_session_time_range_normalizes_nonzero_offset():
    start, _ = _parse_session_time_range("2026-12-15T08:00:00+08:00", "2026-12-16T00:00:00Z")
    assert start == datetime(2026, 12, 15)


def test_format_session_memory_item_episode_strips_internal_keys():
    item = _format_session_memory_item(_episode("ep-1", data="正文"))
    assert item == {
        "id": "ep-1",
        "memory": "正文",
        "memory_type": "episode",
        "created_at": "2026-12-15T01:55:01Z",
        "metadata": {"strategy_type": "episode", "strategy_id": "default"},
    }


def test_format_session_memory_item_fact_memory_type_from_strategy_type():
    item = _format_session_memory_item(_fact("f-1", "ep-1", data="原子事实"))
    assert item["memory_type"] == "fact"
    assert item["metadata"]["strategy_type"] == "fact"


def test_format_session_memory_item_drops_none_values_and_absent_metadata():
    mem = SimpleNamespace(id="x", payload={"data": "only", "strategy_type": "episode"})
    item = _format_session_memory_item(mem)
    assert "created_at" not in item
    assert "updated_at" not in item
    assert item["metadata"] == {"strategy_type": "episode"}


def test_format_session_memory_item_falls_back_to_payload_id_and_memory_type():
    # 无 .id / .payload 属性的纯 dict:走 payload 回退,id 取自 payload["id"]。
    mem = {"id": "fallback-id", "data": "d", "memory_type": "atomic"}
    item = _format_session_memory_item(mem)
    assert item["id"] == "fallback-id"
    # strategy_type 缺失时回退 memory_type
    assert item["memory_type"] == "atomic"
