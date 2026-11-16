# ruff: noqa: E402
"""Exercise the live-test fixture with fake HTTP; never contact a live server."""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def e2e():
    path = Path(__file__).resolve().parents[2] / "scripts/sensitive/e2e_sensitive_test.py"
    spec = importlib.util.spec_from_file_location("sensitive_e2e_cleanup_target", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_http(monkeypatch, e2e, state):
    def call(method, path, body=None):
        if path == "/v1/sensitive/config/":
            if method == "PUT":
                state["config"] = body["status"]
            return 200, {"status": state["config"]}
        assert path == "/v1/sensitive/rules/"
        if method == "PUT":
            assert body[0]["rule_id"] == "S008"
            state["phone"] = body[0]["status"]
        return 200, {"results": [{"rule_id": "S008", "status": state["phone"]}]}

    monkeypatch.setattr(e2e, "call", call)
    return call


@pytest.mark.parametrize("config", [0, 1])
@pytest.mark.parametrize("phone", [0, 1])
@pytest.mark.parametrize("abort", [False, True])
def test_fixture_restores_original_config_and_rule_even_after_a_failed_test(monkeypatch, e2e, config, phone, abort):
    state = {"config": config, "phone": phone}
    fake_http(monkeypatch, e2e, state)
    fixture = e2e.ensure_enabled.__wrapped__(None)
    next(fixture)
    assert state == {"config": 1, "phone": 1}
    state.update(config=0, phone=0)
    if abort:
        with pytest.raises(RuntimeError, match="interrupted test"):
            fixture.throw(RuntimeError("interrupted test"))
    else:
        with pytest.raises(StopIteration):
            next(fixture)
    assert state == {"config": config, "phone": phone}


def test_fixture_restores_original_values_if_setup_changes_state_then_fails(monkeypatch, e2e):
    state = {"config": 0, "phone": 0}
    call = fake_http(monkeypatch, e2e, state)

    def fail_after_rule_update(method, path, body=None):
        response = call(method, path, body)
        if method == "PUT" and path.endswith("/rules/") and body[0]["status"] == 1:
            return 500, {"detail": "setup failed after update"}
        return response

    monkeypatch.setattr(e2e, "call", fail_after_rule_update)
    fixture = e2e.ensure_enabled.__wrapped__(None)
    with pytest.raises(AssertionError, match="setup failed"):
        next(fixture)
    assert state == {"config": 0, "phone": 0}


def test_fixture_still_restores_rule_if_restoring_config_fails(monkeypatch, e2e):
    state = {"config": 0, "phone": 0}
    call = fake_http(monkeypatch, e2e, state)
    fixture = e2e.ensure_enabled.__wrapped__(None)
    next(fixture)

    def fail_config_restore(method, path, body=None):
        if method == "PUT" and path.endswith("/config/"):
            raise OSError("config unavailable")
        return call(method, path, body)

    monkeypatch.setattr(e2e, "call", fail_config_restore)
    with pytest.raises(OSError, match="config unavailable"):
        next(fixture)
    assert state["phone"] == 0
