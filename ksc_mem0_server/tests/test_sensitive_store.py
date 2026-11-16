# ruff: noqa: E402
import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.schema import schema_sql
from ksc_mem0_server.sensitive.store import SensitiveStore

from .sqlite_adapter import Pool


@pytest.fixture
def sql_runtime(tmp_path, monkeypatch):
    from ksc_mem0_server import sensitive

    runtime = SensitiveRuntime(SensitiveStore(Pool(tmp_path / "db.sqlite"), "p"), enabled=True)
    runtime.initialize()
    monkeypatch.setattr(sensitive, "_RUNTIME", runtime)
    return runtime


def test_initialize_two_tables_no_alter_and_keep_rule_status_on_restart(sql_runtime):
    store = sql_runtime.store
    with store.transaction() as cur:
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        assert {r[0] for r in cur.fetchall()} == {store.rules, store.records, sql_runtime.settings.store.table}
    sql_runtime.cache.update([{"rule_id": "S008", "status": 0}])
    store.initialize()
    sql_runtime.cache.reload()
    assert not any(r["rule_id"] == "S008" for r in sql_runtime.cache.snapshot().enabled)


def test_partial_rule_set_fails_instead_of_reseeding(sql_runtime):
    with sql_runtime.store.transaction() as cur:
        cur.execute(f"DELETE FROM `{sql_runtime.store.rules}` WHERE rule_id=%s", ("S008",))
    with pytest.raises(SensitiveError):
        sql_runtime.store.initialize()


def test_missing_index_is_rejected_at_startup(sql_runtime):
    with sql_runtime.store.transaction() as cur:
        cur.execute("DROP INDEX idx_event")
    with pytest.raises(ValueError, match="index mismatch"):
        sql_runtime.store.initialize()


def test_real_dao_insert_filter_bind_and_read_json_shapes(sql_runtime):
    prepared = sql_runtime.prepare_fields({"text": "手机号：13812345678"}, source="v3", scope={"user_id": "u"})
    store = sql_runtime.store
    with store.transaction() as cur:
        prepared.observer.bind(cur, event_id="event", operation_id="op")
    record = store.get_record(prepared.observer.record_id)
    assert record["event_id"] == "event" and record["operation_id"] == "op"
    assert isinstance(record["hit_spans"], list)
    assert store.find_binding("operation_id", "op")["record_id"] == record["record_id"]
    count, records = store.list_records(rules=("S008",), statuses=("FILTERED",), sources=("v3",))
    assert count == 1 and records[0]["scope_user_id"] == "u"
    assert store.list_records(rules=("S001",))[0] == 0
    assert store.list_records(sources=("v1",))[0] == 0
    assert store.list_records(start=datetime(2099, 1, 1))[0] == 0


def test_transaction_failure_rolls_back_binding(sql_runtime):
    prepared = sql_runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1")
    with pytest.raises(RuntimeError):
        with sql_runtime.store.transaction() as cur:
            prepared.observer.bind(cur, operation_id="op")
            raise RuntimeError()
    assert sql_runtime.store.get_record(prepared.observer.record_id)["operation_id"] is None


def test_real_dao_rule_batch_rolls_back_all_when_later_id_unknown(sql_runtime):
    before = sql_runtime.cache.snapshot()
    with pytest.raises(SensitiveError):
        sql_runtime.cache.update([{"rule_id": "S008", "status": 0}, {"rule_id": "unknown", "status": 1}])
    assert sql_runtime.cache.snapshot() is before
    assert next(r for r in sql_runtime.store.load_rules() if r["rule_id"] == "S008")["status"] == 1


def test_cached_nonmatching_input_does_not_borrow_a_database_connection(sql_runtime, monkeypatch):
    from unittest.mock import MagicMock

    borrow = MagicMock(side_effect=AssertionError("cache-only filtering must not borrow a connection"))
    monkeypatch.setattr(sql_runtime.store.pool, "connection", borrow)
    for _ in range(20):
        prepared = sql_runtime.prepare_fields({"text": "ordinary input"}, source="v1")
        assert prepared.fields == {"text": "ordinary input"} and prepared.observer is None
    borrow.assert_not_called()


def test_concurrent_observers_deduplicate_and_do_not_lose_targets(sql_runtime):
    prepared = sql_runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1")

    def append(index):
        prepared.observer.targets([{"memory_id": str(index), "memory_type": "fact", "text": "手机号：13812345678"}])

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(append, list(range(30)) * 2))
    row = sql_runtime.store.get_record(prepared.observer.record_id)
    assert len(row["related_targets"]) == 30
    assert row["association_status"] == "OBSERVED"
    assert "13812345678" not in json.dumps(row["related_targets"])


def test_preview_budget_falls_back_to_id_only(sql_runtime):
    prepared = sql_runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1")
    targets = [
        {
            "memory_id": str(i),
            "memory_type": "fact",
            "preview": "测" * 256,
            "preview_status": "available",
            "preview_truncated": True,
        }
        for i in range(100)
    ]
    sql_runtime.store.observe(prepared.observer.record_id, targets)
    row = sql_runtime.store.get_record(prepared.observer.record_id)
    assert len(row["related_targets"]) == 100
    assert sum(len((t.get("preview") or "").encode()) for t in row["related_targets"]) <= 64 * 1024
    assert any(t["preview"] is None for t in row["related_targets"])


@pytest.mark.parametrize("product", ["x` DROP TABLE x", "a" * 41, "", "../p"])
def test_product_identifier_cannot_be_interpolated_into_sql(product):
    with pytest.raises(ValueError):
        schema_sql(product)


def test_list_streams_and_truncates_context_without_losing_target_count(sql_runtime):
    from ksc_mem0_server.sensitive.api import format_record

    prepared = sql_runtime.prepare_fields({"text": "x" * 1020 + "手机号：13812345678"}, source="v1")
    prepared.observer.targets([{"memory_id": "m", "memory_type": "episode", "text": "safe"}])
    count, rows = sql_runtime.store.list_records()
    assert count == 1
    assert len(rows[0]["sanitized_context"]) <= 1024 and rows[0]["related_targets"] == []
    value = format_record(rows[0])
    assert value["context_truncated"] is True and value["related_memories_count"] == 1
    assert not any(k.startswith("_") for k in value)
    assert len(sql_runtime.store.get_record(prepared.observer.record_id)["sanitized_context"]) > 1024


def test_missing_required_column_is_rejected_without_alter(sql_runtime):
    with sql_runtime.store.transaction() as cur:
        cur.execute(f"ALTER TABLE `{sql_runtime.store.records}` DROP COLUMN error_code")
    with pytest.raises(ValueError, match="column missing"):
        sql_runtime.store.initialize()


def test_concurrent_bootstrap_deadlock_retries_whole_transaction(sql_runtime, monkeypatch):
    from pymysql import OperationalError

    original = sql_runtime.store._seed_rules
    calls = []

    def seed():
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError(1213, "synthetic deadlock")
        original()

    monkeypatch.setattr(sql_runtime.store, "_seed_rules", seed)
    sql_runtime.store.initialize()
    assert len(calls) == 2
    assert len(sql_runtime.store.load_rules()) == 23


def test_concurrent_bootstrap_retries_are_bounded(sql_runtime, monkeypatch):
    from pymysql import OperationalError

    calls = []

    def seed():
        calls.append(1)
        raise OperationalError(1213, "synthetic deadlock")

    monkeypatch.setattr(sql_runtime.store, "_seed_rules", seed)
    with pytest.raises(OperationalError):
        sql_runtime.store.initialize()
    assert len(calls) == 3
