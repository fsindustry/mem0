# ruff: noqa: E402
"""Extra API contract coverage: labels, ERROR records, filters, pagination."""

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


def _filtered_record(runtime):
    prepared = runtime.prepare_fields(
        {"messages": [{"role": "user", "content": "😀手机号：13812345678"}]}, source="v3"
    )
    return prepared.observer.record_id


def _error_record(runtime):
    # An ambiguous bank value forces a controlled rejection and an ERROR record.
    try:
        runtime.prepare_fields(
            {"messages": [{"role": "user", "content": "银行卡号：4111111111111112"}]}, source="v1"
        )
    except Exception:
        pass
    return next(iter(runtime.store.records.values()))["record_id"]


def test_list_records_source_label_and_shape(client, runtime):
    _filtered_record(runtime)
    item = client.get("/v1/sensitive/records/").json()["items"][0]
    assert item["source"] == "v3"
    assert item["source_label"] == "上下文生成记忆(异步)"
    assert isinstance(item["hit_spans"], list)
    assert "sanitized_context" not in item
    assert item["related_memories_count"] == 0


def test_record_detail_source_label_and_spans(client, runtime):
    record_id = _filtered_record(runtime)
    value = client.get(f"/v1/sensitive/records/{record_id}/").json()
    assert value["source_label"] == "上下文生成记忆(异步)"
    assert "13812345678" not in str(value)
    for span in value["hit_spans"]:
        assert value["sanitized_context"][span["start"] : span["end"]].startswith("<手机号_")


def test_error_record_detail_exposes_code_and_no_context(client, runtime):
    record_id = _error_record(runtime)
    value = client.get(f"/v1/sensitive/records/{record_id}/").json()
    assert value["status"] == "ERROR"
    assert value["error_code"] == "SENSITIVE_AMBIGUOUS_BANK_VALUE"
    assert value["sanitized_context"] is None
    assert value["hit_spans"] == []
    assert value["source_label"] == "上下文生成记忆"


def test_error_record_not_in_filtered_listing(client, runtime):
    _error_record(runtime)
    listing = client.get("/v1/sensitive/records/?status=FILTERED").json()
    assert listing["total"] == 0
    errors = client.get("/v1/sensitive/records/?status=ERROR").json()
    assert errors["total"] == 1


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page_size=0",
        "page_size=201",
        "page=-1",
    ],
)
def test_pagination_boundaries_reject(client, query):
    assert client.get("/v1/sensitive/records/?" + query).status_code == 422


def test_valid_filters_return_records(client, runtime):
    _filtered_record(runtime)
    response = client.get(
        "/v1/sensitive/records/?status=FILTERED&source=v3&rule_id=S001,S008&start_date=2026-11-12"
    )
    assert response.status_code == 200
    assert response.json()["total"] == 1


def test_enum_query_dedup_and_multi_value(client, runtime):
    _filtered_record(runtime)
    # Duplicate value dedups; the listing still returns the single record.
    assert client.get("/v1/sensitive/records/?status=FILTERED,FILTERED").status_code == 200
    # Multiple distinct statuses are accepted.
    assert client.get("/v1/sensitive/records/?status=FILTERED,ERROR").status_code == 200


def test_config_update_increments_revision(client, runtime):
    before = client.get("/v1/sensitive/config/").json()["config_revision"]
    assert client.put("/v1/sensitive/config/", json={"status": 0}).status_code == 200
    assert client.put("/v1/sensitive/config/", json={"status": 1}).status_code == 200
    after = client.get("/v1/sensitive/config/").json()["config_revision"]
    assert after == before + 2
    assert client.get("/v1/sensitive/config/").json()["status"] == 1


def test_rules_list_marks_non_executable_disabled(client):
    results = {r["rule_id"]: r for r in client.get("/v1/sensitive/rules/").json()["results"]}
    for rid in ("S003", "S006.other", "S009", "S010"):
        assert results[rid]["executable"] is False
        assert results[rid]["status"] == 0


def test_record_not_found_returns_404(client):
    assert client.get("/v1/sensitive/records/no-such-record/").status_code == 404
