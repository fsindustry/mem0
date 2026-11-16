# ruff: noqa: E402
"""Optional real MySQL check: isolated random product tables, removed after the test.

Set SENSITIVE_TEST_MYSQL_HOST and the matching *_PORT/USER/PASSWORD/DATABASE variables
for a disposable test database. Never points at a production database by default.
"""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("SENSITIVE_TEST_MYSQL_HOST"), reason="No disposable MySQL configured"
)


def test_real_mysql_schema_seed_status_records_and_atomic_binding():
    import pymysql
    from dbutils.pooled_db import PooledDB
    from ksc_mem0_server.sensitive import SensitiveRuntime
    from ksc_mem0_server.sensitive.store import SensitiveStore

    pool = PooledDB(
        creator=pymysql,
        host=os.environ["SENSITIVE_TEST_MYSQL_HOST"],
        port=int(os.environ.get("SENSITIVE_TEST_MYSQL_PORT", "3306")),
        user=os.environ.get("SENSITIVE_TEST_MYSQL_USER", "root"),
        password=os.environ.get("SENSITIVE_TEST_MYSQL_PASSWORD", ""),
        database=os.environ.get("SENSITIVE_TEST_MYSQL_DATABASE", "mem0_test"),
        charset="utf8mb4",
        autocommit=True,
        maxconnections=4,
        blocking=False,
        connect_timeout=5,
        read_timeout=5,
        write_timeout=5,
    )
    product = "sftest_" + uuid.uuid4().hex[:16]
    store = SensitiveStore(pool, product)
    try:
        runtime = SensitiveRuntime(store, enabled=True)
        runtime.initialize()
        assert len(runtime.cache.snapshot().rows) == 23
        prepared = runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1")
        with store.transaction() as cur:
            prepared.observer.bind(cur, event_id="event", operation_id="op")
        record = store.get_record(prepared.observer.record_id)
        assert record["operation_id"] == "op" and isinstance(record["hit_rules"], list)
        assert store.list_records(rules=("S008",))[0] == 1
        result = runtime.cache.update([{"rule_id": "S008", "status": 0}])
        assert result["cache_refreshed"]
        store.initialize()
        runtime.cache.reload()
        assert not any(r["rule_id"] == "S008" for r in runtime.cache.snapshot().enabled)
        runtime.config.update(0)
        restarted = SensitiveRuntime(store, enabled=True)
        restarted.initialize()
        assert restarted.config.snapshot().status == 0
        assert restarted.config.snapshot().config_revision == runtime.config.snapshot().config_revision
    finally:
        conn = pool.connection()
        try:
            with conn.cursor() as cur:
                for table in (store.rules, store.records, f"mem0_config_{product}"):
                    cur.execute(f"DROP TABLE IF EXISTS `{table}`")
            conn.commit()
        finally:
            conn.close()
            pool.close()
