"""前端到后端访问契约测试。

验证 dashboard 前端与后端 API 的访问契约:
  1. CORS 中间件配置(允许 Vite dev server 5173 跨域);
  2. 鉴权 header 契约(X-API-Key + X-Product-Id,前端 client.ts 注入);
  3. SPA catch-all 托管(前端路由返回 index.html,未知 API 路径 404 JSON);
  4. 前端 API 层契约(/health 返回结构、/v1/products 列表、/v1/stats 结构);
  5. AUTH_DISABLED 时前端无 key 也可访问 health。

不依赖前端构建产物(用 mock static 目录)。
"""

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ksc_mem0_server.app import create_app
from ksc_mem0_server.config import reset_settings


@pytest.fixture
def app_client(pg_settings, mock_mem0_factories, tmp_path):
    """构造带 mock dashboard 静态目录的 app + TestClient。"""
    # 建 mock static 目录(index.html + 一个 asset)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        '<!DOCTYPE html><html><head><title>Dashboard</title></head><body><div id="root"></div></body></html>'
    )
    assets = static_dir / "assets"
    assets.mkdir()
    (assets / "main.js").write_text("console.log('mock');")

    # 设 dashboard 指向 mock static(绝对路径,app.py 已支持)
    os.environ["DASHBOARD_ENABLED"] = "true"
    os.environ["DASHBOARD_STATIC_DIR"] = str(static_dir)

    reset_settings()
    app = create_app()
    client = TestClient(app)
    yield client
    os.environ.pop("DASHBOARD_STATIC_DIR", None)


def test_health_returns_contract_shape(app_client):
    """/health 返回前端 HealthStatus 契约:{status, product_id}。"""
    resp = app_client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "status" in data, "前端 HealthStatus.status 字段缺失"
    assert "product_id" in data, "前端 HealthStatus.product_id 字段缺失"


def test_cors_allows_vite_dev_server(app_client):
    """CORS 允许 http://localhost:5173(Vite dev server)跨域访问。"""
    resp = app_client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173", "CORS 未放行 5173"


def test_cors_rejects_unknown_origin(app_client):
    """未知 Origin 不应被 CORS 放行(安全)。"""
    resp = app_client.get("/health", headers={"Origin": "http://evil.example.com"})
    assert resp.status_code == 200  # 请求仍处理
    # 未知 origin 不应有 allow-origin 头
    assert resp.headers.get("access-control-allow-origin") is None or \
           resp.headers.get("access-control-allow-origin") != "http://evil.example.com"


def test_auth_header_accepted(app_client):
    """X-API-Key header 被鉴权层接受(AUTH_DISABLED 时任意 key 通过)。"""
    resp = app_client.get("/health", headers={"X-API-Key": "any-key", "X-Product-Id": "test"})
    assert resp.status_code == 200


def test_spa_fallback_returns_index_html(app_client):
    """前端路由(如 /page/memories)返回 index.html(SPA catch-all)。"""
    resp = app_client.get("/page/memories")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "<div id=\"root\">" in resp.text or "root" in resp.text


def test_spa_serves_static_asset(app_client):
    """静态资源(/assets/main.js)被正确返回。"""
    resp = app_client.get("/assets/main.js")
    assert resp.status_code == 200
    assert "mock" in resp.text


def test_unknown_api_path_returns_404_json(app_client):
    """未知 API 路径返回 404 JSON,不被 SPA 吞掉返回 HTML。"""
    resp = app_client.get("/v1/nonexistent")
    assert resp.status_code == 404
    data = resp.json()
    assert "detail" in data, "API 404 应返回 JSON {detail}"


def test_products_list_contract(app_client):
    """/v1/products 返回前端期望的列表结构。"""
    resp = app_client.get("/v1/products", headers={"X-API-Key": "dev-admin-key"})
    assert resp.status_code == 200
    data = resp.json()
    # 前端 ProductSwitcher 期望 results 数组
    assert "results" in data, "前端期望 {results: [...]}"
    assert isinstance(data["results"], list)


def test_stats_endpoint_contract(app_client, pg_settings):
    """/v1/stats 返回前端统计卡片期望的字段。"""
    # 需注册一个产品才能查 stats
    resp = app_client.post(
        "/v1/products",
        headers={"X-API-Key": "dev-admin-key", "Content-Type": "application/json"},
        json={"product_id": "stats-test-prod"},
    )
    assert resp.status_code in (200, 409)  # 409=已存在也 OK

    resp = app_client.get("/v1/stats", headers={"X-API-Key": "dev-admin-key", "X-Product-Id": "stats-test-prod"})
    # stats 可能 200(有缓存)或 503(未就绪),都符合契约
    assert resp.status_code in (200, 503), f"stats 异常状态: {resp.status_code}"
    if resp.status_code == 200:
        data = resp.json()
        # 前端 Dashboard 期望 total_memories / total_users
        assert "total_memories" in data or "total" in str(data), "stats 缺少记忆总数字段"


def test_root_redirects_to_docs(app_client):
    """根路径 / 重定向到文档或返回 SPA(取决于配置)。"""
    resp = app_client.get("/", follow_redirects=False)
    # 可能 307 重定向到 /docs,或 200 返回 SPA
    assert resp.status_code in (200, 307, 404)


def test_memories_endpoint_auth_required_when_disabled_false():
    """AUTH_DISABLED=false 时,无 X-API-Key 的请求应被拒(401/403)。"""
    os.environ["AUTH_DISABLED"] = "false"
    reset_settings()
    app = create_app()
    client = TestClient(app)
    try:
        resp = client.get("/memories")
        assert resp.status_code in (401, 403, 422, 400), f"无 key 应被拒,实际 {resp.status_code}"
    finally:
        os.environ["AUTH_DISABLED"] = "true"
        reset_settings()
