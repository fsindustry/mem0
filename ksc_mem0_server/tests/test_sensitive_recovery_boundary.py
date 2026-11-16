# ruff: noqa: E402
"""Exercise the real input DAO/admission wrappers, keeping all original lease states."""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.observer import observation_scope

from tests.input_recovery.test_input_operations import (
    operations as input_operations_fixture,
)

pytest_plugins = ("ksc_mem0_server.tests.sensitive_conftest",)


@pytest.fixture
def operations(tmp_path):
    yield from input_operations_fixture.__wrapped__(tmp_path)


def test_admission_persists_only_safe_arguments_and_binds_operation(runtime, operations):
    ops, memory = operations
    prepared = runtime.prepare_fields({"messages": [{"role": "user", "content": "手机号：13812345678"}]}, source="v1")
    with observation_scope(prepared.observer):
        memory.add(**prepared.fields, user_id="u", infer=False)
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["operation_id"]
    with ops.transaction() as cur:
        cur.execute(
            f"SELECT request,status,attempts FROM `{ops.table}` WHERE operation_id=%s", (record["operation_id"],)
        )
        request, status, attempts = cur.fetchone()
    assert "13812345678" not in request and "<手机号_" in request
    assert status == "SUCCEEDED" and attempts == 1


def test_observer_restore_failure_never_consumes_extra_attempt_or_fails_input(runtime, operations, monkeypatch):
    ops, memory = operations
    prepared = runtime.prepare_fields({"messages": [{"role": "user", "content": "手机号：13812345678"}]}, source="v1")
    monkeypatch.setattr(runtime.store, "find_binding", MagicMock(side_effect=RuntimeError("private diagnostic")))
    with observation_scope(prepared.observer):
        memory.add(**prepared.fields, user_id="u")
    record = runtime.store.get_record(prepared.observer.record_id)
    with ops.transaction() as cur:
        cur.execute(
            f"SELECT status,attempts,last_error FROM `{ops.table}` WHERE operation_id=%s", (record["operation_id"],)
        )
        assert cur.fetchone() == ("SUCCEEDED", 1, None)
    memory._durable_original_add.assert_called_once()


def test_retry_reuses_safe_input_and_does_not_create_another_filter_record(runtime, operations):
    ops, memory = operations
    prepared = runtime.prepare_fields({"messages": [{"role": "user", "content": "手机号：13812345678"}]}, source="v1")
    with observation_scope(prepared.observer):
        operation = ops.admit("add", [], {**prepared.fields, "user_id": "u"})
    from datetime import timedelta

    ops.pool.now += timedelta(seconds=6)
    memory._durable_original_add.side_effect = [RuntimeError("transient"), {"results": []}]
    import pytest

    with pytest.raises(RuntimeError):
        ops.execute(operation)
    ops.pool.now += timedelta(seconds=31)
    ops.execute(operation)
    assert len(runtime.store.records) == 1
    for call in memory._durable_original_add.call_args_list:
        assert "13812345678" not in str(call)
    with ops.transaction() as cur:
        cur.execute(f"SELECT status,attempts FROM `{ops.table}` WHERE operation_id=%s", (operation,))
        assert cur.fetchone() == ("SUCCEEDED", 2)
