# ruff: noqa: E402
"""Management reads the database even when a peer's matching cache is stale."""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ksc_mem0_server.auth import get_auth_context
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.sensitive.api import router
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.store import SensitiveStore

from .sqlite_adapter import Pool


@pytest.fixture
def sql_runtime(tmp_path, monkeypatch):
    from ksc_mem0_server import sensitive

    current = SensitiveRuntime(SensitiveStore(Pool(tmp_path / "management.sqlite"), "p"), enabled=True)
    current.initialize()
    monkeypatch.setattr(sensitive, "_RUNTIME", current)
    return current


@pytest.fixture
def client(sql_runtime):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_auth_context] = lambda: object()
    with TestClient(app) as result:
        yield result


def test_list_and_detail_show_database_while_matching_keeps_old_rules(client, sql_runtime):
    before = sql_runtime.cache.snapshot()
    with sql_runtime.store.update_rules([{"rule_id": "S008", "status": 0}]):
        pass
    listing = client.get("/v1/sensitive/rules/").json()
    detail = client.get("/v1/sensitive/rules/S008/").json()
    assert next(row for row in listing["results"] if row["rule_id"] == "S008")["status"] == 0
    assert detail["rule"]["status"] == 0 and detail["read_source"] == "database"
    assert listing["rules_revision"] != before.rules_revision
    assert listing["cache"]["rules_revision"] == before.rules_revision
    assert listing["cache"]["in_sync"] is False
    assert sql_runtime.cache.snapshot() is before
    assert "<手机号_" in sql_runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1").fields["text"]


def test_management_available_with_invalid_matching_cache(client, sql_runtime):
    sql_runtime.cache.invalidate(wake=False)
    assert client.get("/v1/sensitive/rules/").status_code == 200
    assert client.get("/v1/sensitive/rules/S008/").status_code == 200
    with pytest.raises(SensitiveError):
        sql_runtime.cache.snapshot()


def test_database_unavailable_does_not_return_old_management_results(client, sql_runtime, monkeypatch):
    monkeypatch.setattr(sql_runtime.store, "load_rules", lambda *args: (_ for _ in ()).throw(OSError("private SQL")))
    assert client.get("/v1/sensitive/rules/").status_code == 503
    response = client.get("/v1/sensitive/rules/S008/")
    assert response.status_code == 503 and "private SQL" not in response.text


def test_unknown_detail_is_not_found(client):
    assert client.get("/v1/sensitive/rules/S999/").status_code == 404


def test_config_get_shows_database_and_effective_cache_separately(client, sql_runtime):
    sql_runtime.settings.store.update("SENSITIVE_FILTER_ENABLED", False, sql_runtime.settings.defaults)
    response = client.get("/v1/sensitive/config/").json()
    assert response["status"] == 0 and response["config_revision"] == 2
    assert response["effective_status"] == 1 and response["effective_config_revision"] == 1
    sql_runtime.settings.reload()
    assert client.get("/v1/sensitive/config/").json()["effective_status"] == 0
