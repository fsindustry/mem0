"""API 集成测试:health / products 登记 / 事实记忆端点(mock runtime)/ 鉴权 401。"""

import uuid
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from ksc_mem0_server.api.memories import get_runtime as memories_get_runtime
from ksc_mem0_server.app import create_app
from ksc_mem0_server.config import reset_settings


def _client():
    return TestClient(create_app())


def test_health(pg_settings):
    with _client() as client:
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["status"] == "healthy"


def test_products_register_and_list(pg_settings):
    pid = f"api-{uuid.uuid4().hex[:8]}"
    with _client() as client:
        r = client.post("/v1/products", json={"product_id": pid})
        assert r.status_code == 200
        assert r.json()["product_id"] == pid
        r = client.get("/v1/products")
        assert any(p["product_id"] == pid for p in r.json()["results"])

    # 重复登记 409
    with _client() as client:
        r = client.post("/v1/products", json={"product_id": pid})
        assert r.status_code == 409


def _mock_runtime():
    mock_facts = MagicMock()
    mock_facts.add.return_value = {"results": [{"id": "x", "memory": "m", "event": "ADD"}]}
    mock_facts.search.return_value = {"results": [{"id": "x", "memory": "m"}]}
    mock_facts.get.return_value = {"id": "x", "memory": "m"}
    mock_facts.get_all.return_value = {"results": []}
    mock_facts.update.return_value = {"message": "ok"}
    mock_facts.delete.return_value = {"message": "ok"}
    mock_facts.delete_all.return_value = {"message": "ok"}
    mock_facts.history.return_value = [{"id": "h1", "event": "ADD"}]
    rt = MagicMock()
    rt.facts = mock_facts
    return rt, mock_facts


def test_memories_endpoints_route_to_runtime(pg_settings):
    app = create_app()
    rt, mock_facts = _mock_runtime()
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    headers = {"X-Product-Id": "p1"}
    with TestClient(app) as client:
        r = client.post("/memories", json={"messages": [{"role": "user", "content": "hi"}], "user_id": "u1"}, headers=headers)
        assert r.status_code == 200
        mock_facts.add.assert_called_once()

        r = client.post("/search", json={"query": "q", "user_id": "u1"}, headers=headers)
        assert r.status_code == 200
        mock_facts.search.assert_called_once()
        assert mock_facts.search.call_args.kwargs["filters"]["user_id"] == "u1"

        r = client.get("/memories?user_id=u1", headers=headers)
        assert r.status_code == 200
        mock_facts.get_all.assert_called_once()
        assert mock_facts.get_all.call_args.kwargs["filters"]["user_id"] == "u1"

        r = client.get("/memories/x", headers=headers)
        assert r.status_code == 200
        mock_facts.get.assert_called_once_with("x")

        r = client.put("/memories/x", json={"data": "new"}, headers=headers)
        assert r.status_code == 200
        mock_facts.update.assert_called_once()

        r = client.delete("/memories/x", headers=headers)
        assert r.status_code == 200
        mock_facts.delete.assert_called_once_with("x")

        r = client.delete("/memories?user_id=u1", headers=headers)
        assert r.status_code == 200
        mock_facts.delete_all.assert_called_once()

        r = client.get("/memories/x/history", headers=headers)
        assert r.status_code == 200
        mock_facts.history.assert_called_once_with("x")


def test_missing_api_key_returns_401(pg_settings, monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")
    reset_settings()
    with _client() as client:
        r = client.post("/memories", json={"messages": [{"role": "user", "content": "hi"}]}, headers={"X-Product-Id": "p1"})
        assert r.status_code == 401
        r = client.post(
            "/memories",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Product-Id": "p1", "X-API-Key": "wrong"},
        )
        assert r.status_code == 401


def test_list_memories_paginated_single_user_newest_first(pg_settings):
    """分页模式:单用户按 created_at 倒序,DRF 风格 count/next/previous/results。"""
    from types import SimpleNamespace

    app = create_app()
    rt, _ = _mock_runtime()
    # mock vector_store.list 返回带 payload 的行,mock count 返回总数
    rt.facts.vector_store.list.return_value = [[
        SimpleNamespace(id="b", payload={"data": "b", "created_at": "2026-01-02T00:00:00Z", "user_id": "u1"}),
        SimpleNamespace(id="a", payload={"data": "a", "created_at": "2026-01-01T00:00:00Z", "user_id": "u1"}),
    ]]
    rt.facts.vector_store.count.return_value = 5
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = client.get("/memories?user_id=u1&page=1&page_size=2", headers={"X-Product-Id": "p1"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"count", "next", "previous", "results"}
        assert body["count"] == 5
        assert [item["id"] for item in body["results"]] == ["b", "a"]
        assert body["results"][0]["memory"] == "b"
        assert body["next"] == "/memories?page=2&page_size=2"
        assert body["previous"] is None
    # 单用户等值时传 order_by="created_at"
    call = rt.facts.vector_store.list.call_args
    assert call.kwargs["order_by"] == "created_at"
    assert call.kwargs["offset"] == 0
    assert call.kwargs["top_k"] == 2


def test_list_memories_paginated_last_page_no_next(pg_settings):
    from types import SimpleNamespace

    app = create_app()
    rt, _ = _mock_runtime()
    rt.facts.vector_store.list.return_value = [[
        SimpleNamespace(id="a", payload={"data": "a", "created_at": "2026-01-01T00:00:00Z", "user_id": "u1"}),
    ]]
    rt.facts.vector_store.count.return_value = 3
    app.dependency_overrides[memories_get_runtime] = lambda: rt
    with TestClient(app) as client:
        r = client.get("/memories?user_id=u1&page=2&page_size=2", headers={"X-Product-Id": "p1"})
        assert r.status_code == 200
        body = r.json()
        assert body["next"] is None
        assert body["previous"] == "/memories?page=1&page_size=2"
        assert call_kwargs_offset(rt) == 2


def call_kwargs_offset(rt):
    return rt.facts.vector_store.list.call_args.kwargs["offset"]

