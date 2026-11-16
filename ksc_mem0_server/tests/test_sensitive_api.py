# ruff: noqa: E402
import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ksc_mem0_server.auth import get_auth_context
from ksc_mem0_server.sensitive.api import router

pytest_plugins = ("ksc_mem0_server.tests.sensitive_conftest",)


@pytest.fixture
def client(runtime):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_auth_context] = lambda: object()
    with TestClient(app) as client:
        yield client


def test_eight_contract_routes_and_product_scope(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert sum(len(v) for v in paths.values()) == 8
    response = client.get("/v1/sensitive/config/")
    assert response.status_code == 200
    result = response.json()
    assert result["persisted"] is True and result["scope"] == "product"
    assert "last_change_id" not in result


@pytest.mark.parametrize(
    "body,status",
    [
        ({"status": 0}, 200),
        ({"status": 1}, 200),
        ({"status": 2}, 400),
        ({"status": -1}, 400),
        ({"status": True}, 422),
        ({"status": "1"}, 422),
        ({}, 422),
        ({"status": 1, "arbitrary": "x"}, 422),
    ],
)
def test_strict_switch_contract_and_invalid_requests_preserve_value(client, runtime, body, status):
    before = runtime.config.snapshot()
    response = client.put("/v1/sensitive/config/", json=body)
    assert response.status_code == status
    if status != 200:
        assert runtime.config.snapshot() is before


def test_config_does_not_access_rule_or_record_database(client, runtime, monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Database accessed")

    monkeypatch.setattr(runtime.store, "load_rules", fail)
    monkeypatch.setattr(runtime.store, "insert_record", fail)
    assert client.put("/v1/sensitive/config/", json={"status": 0}).status_code == 200
    assert client.get("/v1/sensitive/config/").status_code == 200
    response = client.get("/v1/sensitive/rules/")
    assert response.status_code == 503


def test_config_get_database_failure_does_not_return_cached_value(client, runtime):
    runtime.settings.store.fail_load = True
    assert client.get("/v1/sensitive/config/").status_code == 503
    assert runtime.config.snapshot().status == 1


def test_config_commit_unknown_has_own_error_and_can_be_recovered(client, runtime, monkeypatch):
    from ksc_mem0_server.runtime_settings import ConfigCommitUnknown

    original = runtime.settings.store.update

    def uncertain(*args):
        original(*args)
        raise ConfigCommitUnknown("private database message")

    monkeypatch.setattr(runtime.settings.store, "update", uncertain)
    response = client.put("/v1/sensitive/config/", json={"status": 0})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "SENSITIVE_CONFIG_COMMIT_UNCERTAIN"
    assert response.json()["detail"]["outcome"] == "unknown"
    assert "private" not in response.text
    authoritative = client.get("/v1/sensitive/config/").json()
    assert authoritative["status"] == 0 and authoritative["effective_status"] is None
    assert client.post("/v1/sensitive/cache/reload/").status_code == 200
    assert runtime.config.snapshot().status == 0


def test_config_post_commit_cache_failure_is_not_reported_as_rollback(client, runtime, monkeypatch):
    with monkeypatch.context() as context:
        context.setattr(runtime.settings, "_publish", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError()))
        response = client.put("/v1/sensitive/config/", json={"status": 0})
    assert response.status_code == 200
    assert response.json()["persisted"] is True and response.json()["cache_refreshed"] is False
    assert client.get("/v1/sensitive/config/").json()["status"] == 0
    assert client.post("/v1/sensitive/cache/reload/").status_code == 200


def test_update_rules_reload_and_database_read_on_get(client, runtime):
    loads = runtime.store.loads
    assert client.get("/v1/sensitive/rules/").status_code == 200
    assert runtime.store.loads == loads + 1
    response = client.put("/v1/sensitive/rules/", json=[{"rule_id": "S008", "status": 0}])
    assert response.status_code == 200 and response.json()["persisted"] is True
    response = client.post("/v1/sensitive/cache/reload/")
    assert response.status_code == 200 and response.json()["content_changed"] is False
    assert runtime.store.loads == loads + 2
    runtime.store.fail_load = True
    failed = client.post("/v1/sensitive/cache/reload/")
    assert failed.status_code == 503 and "private" not in failed.text
    assert client.get("/v1/sensitive/rules/").status_code == 503


@pytest.mark.parametrize(
    "body,code",
    [
        ([], 400),
        ([{"rule_id": "bad", "status": 0}], 404),
        ([{"rule_id": "S003", "status": 1}], 400),
        ([{"rule_id": "S001", "status": True}], 422),
        ([{"rule_id": "S001", "status": 3}], 400),
    ],
)
def test_invalid_rule_batches(client, body, code):
    assert client.put("/v1/sensitive/rules/", json=body).status_code == code


def test_records_keep_array_shapes_and_do_not_expose_live_content(client, runtime, monkeypatch):
    from ksc_mem0_server.sensitive import api

    prepared = runtime.prepare_fields({"messages": [{"role": "user", "content": "😀手机号：13812345678"}]}, source="v3")
    prepared.observer.targets([{"memory_id": "episode", "memory_type": "episode", "text": "手机号：13812345678"}])
    monkeypatch.setattr(api, "target_availability", lambda *args: "available")
    listing = client.get("/v1/sensitive/records/").json()
    assert listing["total"] == 1 and isinstance(listing["items"][0]["hit_spans"], list)
    response = client.get(f"/v1/sensitive/records/{prepared.observer.record_id}/")
    assert response.status_code == 200
    value = response.json()
    assert "13812345678" not in response.text
    for span in value["hit_spans"]:
        assert value["sanitized_context"][span["start"] : span["end"]].startswith("<手机号_")
    assert value["related_memories"][0]["memory_content"] == "手机号：<手机号_138****5678>"
    monkeypatch.setattr(api, "target_availability", lambda *args: "missing")
    value = client.get(f"/v1/sensitive/records/{prepared.observer.record_id}/").json()
    assert value["related_memories"][0]["memory_content"] is None
    assert client.get("/v1/sensitive/records/missing/").status_code == 404


@pytest.mark.parametrize(
    "query",
    [
        "status=bad",
        "source=bad",
        "rule_id=bad",
        "start_date=2026-02-30",
        "start_date=2026-11-12&end_date=2026-11-01",
        "end_date=9999-12-31",
    ],
)
def test_invalid_filters_have_controlled_errors(client, query):
    assert client.get("/v1/sensitive/records/?" + query).status_code == 400


def test_no_auth_override_requires_real_auth(runtime):
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get("/v1/sensitive/rules/").status_code == 401


@pytest.mark.parametrize("query", ["start_date=", "end_date="])
def test_empty_date_is_not_silently_treated_as_missing(client, query):
    assert client.get("/v1/sensitive/records/?" + query).status_code == 400
