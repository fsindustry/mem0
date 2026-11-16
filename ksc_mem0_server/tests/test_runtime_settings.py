"""runtime_settings(ProductConfigStore + ProductConfigCache)PG 版测试。

对齐参考库 release-v2.3 tests/sensitive/test_product_config.py 的关键行为:
initialize 幂等、load 缺失抛 InvalidConfig、update revision 递增、cache reload/update。
"""

import threading

import pytest

from ksc_mem0_server.runtime_settings import (
    ConfigError,
    InvalidConfig,
    ProductConfigCache,
    ProductConfigStore,
    validate_product_id,
)

DEFAULTS = {
    "SENSITIVE_FILTER_ENABLED": True,
    "SENSITIVE_RELOAD_INTERVAL": 30,
    "SENSITIVE_LABEL": "default",
}


def test_validate_product_id_rejects_bad():
    validate_product_id("prod-1_2")
    with pytest.raises(ValueError):
        validate_product_id("bad pid!")
    with pytest.raises(ValueError):
        validate_product_id("")
    with pytest.raises(ValueError):
        validate_product_id("a" * 65)


def test_initialize_is_idempotent(product_pool):
    store = ProductConfigStore(product_pool, "prod-a")
    store.initialize(DEFAULTS)
    rows = store.load(DEFAULTS)
    assert set(rows) == set(DEFAULTS)
    # 再次 initialize 不报错、不重置 revision(保持 1)
    store.initialize(DEFAULTS)
    assert store.load(DEFAULTS)["SENSITIVE_FILTER_ENABLED"].revision == 1


def test_load_missing_entry_raises_invalid_config(product_pool):
    store = ProductConfigStore(product_pool, "prod-b")
    store.initialize(DEFAULTS)
    with pytest.raises(InvalidConfig):
        store.load({**DEFAULTS, "MISSING_KEY": "x"})


def test_load_bad_value_type_raises_invalid_config(product_pool):
    store = ProductConfigStore(product_pool, "prod-c")
    store.initialize(DEFAULTS)
    # 直接改表写入类型不符的值,load 时校验应抛
    with product_pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE mem0_config SET config_value = %s WHERE config_key = %s",
            ('"not-a-bool"', "SENSITIVE_FILTER_ENABLED"),
        )
        conn.commit()
    with pytest.raises(InvalidConfig):
        store.load(DEFAULTS)


def test_update_increments_revision_and_value(product_pool):
    store = ProductConfigStore(product_pool, "prod-d")
    store.initialize(DEFAULTS)
    rows = store.update("SENSITIVE_FILTER_ENABLED", False, DEFAULTS)
    entry = rows["SENSITIVE_FILTER_ENABLED"]
    assert entry.value is False
    assert entry.revision == 2
    # 再次 update 同值,revision 仍递增(语义对齐 mem0_3)
    rows2 = store.update("SENSITIVE_FILTER_ENABLED", True, DEFAULTS)
    assert rows2["SENSITIVE_FILTER_ENABLED"].revision == 3


def test_update_missing_key_raises(product_pool):
    store = ProductConfigStore(product_pool, "prod-e")
    store.initialize(DEFAULTS)
    with pytest.raises(InvalidConfig):
        store.update("NO_SUCH_KEY", True, {**DEFAULTS, "NO_SUCH_KEY": True})


def test_cache_initialize_and_get(product_pool):
    store = ProductConfigStore(product_pool, "prod-f")
    cache = ProductConfigCache(store, DEFAULTS, interval=60)
    cache.initialize()
    assert cache.get("SENSITIVE_FILTER_ENABLED").value is True
    assert cache.get("SENSITIVE_LABEL").value == "default"


def test_cache_reload_picks_up_external_change(product_pool):
    store = ProductConfigStore(product_pool, "prod-g")
    cache = ProductConfigCache(store, DEFAULTS, interval=60)
    cache.initialize()
    # 另一个 store 实例直接改 DB
    store.update("SENSITIVE_LABEL", "changed", DEFAULTS)
    cache.reload()
    assert cache.get("SENSITIVE_LABEL").value == "changed"
    assert cache.get("SENSITIVE_LABEL").source == "database"


def test_cache_update_publishes_immediately(product_pool):
    store = ProductConfigStore(product_pool, "prod-h")
    cache = ProductConfigCache(store, DEFAULTS, interval=60)
    cache.initialize()
    entry, ok = cache.update("SENSITIVE_FILTER_ENABLED", False)
    assert ok is True
    assert entry.value is False
    assert entry.source == "api"
    # 缓存与 DB 一致
    assert cache.get("SENSITIVE_FILTER_ENABLED").value is False


def test_cache_get_before_initialize_raises(product_pool):
    store = ProductConfigStore(product_pool, "prod-i")
    cache = ProductConfigCache(store, DEFAULTS, interval=60)
    with pytest.raises(ConfigError):
        cache.get("SENSITIVE_FILTER_ENABLED")


def test_cache_start_stop_thread(product_pool):
    store = ProductConfigStore(product_pool, "prod-j")
    cache = ProductConfigCache(store, DEFAULTS, interval=0.05)
    cache.initialize()
    cache.start()
    try:
        assert cache.is_alive()
    finally:
        cache.stop()
        cache.join(timeout=2)
    assert not cache.is_alive()


def test_transaction_context_manager_commits_and_rolls_back(product_pool):
    store = ProductConfigStore(product_pool, "prod-k")
    store.initialize(DEFAULTS)
    # 正常事务提交
    with store.transaction() as cur:
        cur.execute(
            "UPDATE mem0_config SET config_value = %s WHERE config_key = %s",
            ('false', "SENSITIVE_FILTER_ENABLED"),
        )
    assert store.load(DEFAULTS)["SENSITIVE_FILTER_ENABLED"].value is False
    # 异常事务回滚
    with pytest.raises(RuntimeError):
        with store.transaction() as cur:
            cur.execute(
                "UPDATE mem0_config SET config_value = %s WHERE config_key = %s",
                ('true', "SENSITIVE_FILTER_ENABLED"),
            )
            raise RuntimeError("boom")
    # 回滚:仍是上一次提交的 False
    assert store.load(DEFAULTS)["SENSITIVE_FILTER_ENABLED"].value is False


def test_thread_safety_of_cache_get(product_pool):
    store = ProductConfigStore(product_pool, "prod-l")
    cache = ProductConfigCache(store, DEFAULTS, interval=60)
    cache.initialize()
    errs = []

    def reader():
        try:
            for _ in range(100):
                cache.get("SENSITIVE_FILTER_ENABLED")
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs
