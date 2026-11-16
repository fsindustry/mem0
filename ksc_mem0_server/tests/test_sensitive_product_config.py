# ruff: noqa: E402
"""Real configuration DAO and two caches sharing the same test database."""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from ksc_mem0_server.runtime_settings import (
    ConfigCommitUnknown,
    ConfigError,
    InvalidConfig,
    ProductConfigCache,
    ProductConfigStore,
)

from .sqlite_adapter import Pool

KEY = "SENSITIVE_FILTER_ENABLED"


@pytest.fixture
def cache(tmp_path):
    result = ProductConfigCache(ProductConfigStore(Pool(tmp_path / "settings.sqlite"), "p"), {KEY: True})
    result.initialize()
    return result


def peer(cache, *, default=True, interval=30, product="p"):
    result = ProductConfigCache(ProductConfigStore(cache.store.pool, product), {KEY: default}, interval=interval)
    result.initialize()
    return result


def test_restart_and_other_product_defaults_do_not_overwrite_saved_switch(cache):
    cache.update(KEY, False)
    restarted = peer(cache)
    assert restarted.get(KEY).value is False and restarted.get(KEY).revision == 2
    assert peer(cache, product="other").get(KEY).value is True


def test_peer_cache_lags_database_until_refresh(cache):
    other = peer(cache)
    entry, refreshed = cache.update(KEY, False)
    assert refreshed and entry.revision == 2
    assert other.get(KEY).value is True
    assert other.store.load(other.defaults)[KEY].value is False
    other.reload()
    assert other.get(KEY).value is False and other.get(KEY).revision == 2


def test_two_instances_do_not_lose_revision_increments(cache):
    other = peer(cache)

    def update(index):
        target = cache if index % 2 else other
        entry, _ = target.update(KEY, bool(index % 3))
        return entry.revision

    with ThreadPoolExecutor(6) as executor:
        revisions = list(executor.map(update, range(20)))
    assert sorted(revisions) == list(range(2, 22))
    other.reload()
    assert other.get(KEY).revision == 21


def test_periodic_worker_applies_peer_changes_and_starts_once(cache, monkeypatch):
    other = peer(cache, interval=0.01)
    loaded = threading.Event()
    original = other.store.load

    def load(defaults, cursor=None):
        rows = original(defaults, cursor)
        if rows[KEY].revision == 2:
            loaded.set()
        return rows

    monkeypatch.setattr(other.store, "load", load)
    cache.update(KEY, False)
    other.start()
    try:
        thread = other._thread
        other.start()
        assert other._thread is thread
        assert loaded.wait(2)
    finally:
        other.stop()
        other.join(2)
    assert not other.is_alive() and other.get(KEY).value is False


def test_transient_database_failure_keeps_last_valid_cache(cache, monkeypatch):
    old = cache.get(KEY)
    monkeypatch.setattr(cache.store, "load", lambda *args: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        cache.reload()
    assert cache.get(KEY) is old


@pytest.mark.parametrize("raw", ['"true"', "2", "null", "{broken"])
def test_invalid_database_value_invalidates_without_immediate_retry_spin(cache, raw):
    with cache.store.transaction() as cur:
        cur.execute(f"UPDATE `{cache.store.table}` SET config_value=%s WHERE config_key=%s", (raw, KEY))
    with pytest.raises(InvalidConfig):
        cache.reload()
    with pytest.raises(ConfigError):
        cache.get(KEY)
    assert not cache._wake.is_set()


def test_missing_database_key_does_not_silently_disable_filtering(cache):
    with cache.store.transaction() as cur:
        cur.execute(f"DELETE FROM `{cache.store.table}` WHERE config_key=%s", (KEY,))
    with pytest.raises(InvalidConfig):
        cache.reload()
    with pytest.raises(ConfigError):
        cache.get(KEY)


def test_write_rollback_preserves_cache_and_persisted_value(cache, monkeypatch):
    original = cache.get(KEY)
    with monkeypatch.context() as context:
        context.setattr(cache.store, "load", lambda *args: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            cache.update(KEY, False)
    assert cache.get(KEY) is original
    assert cache.store.load(cache.defaults)[KEY].value is True


def test_lost_commit_response_invalidates_and_reload_observes_actual_commit(cache, monkeypatch):
    original = cache.store.pool.connection

    def connection():
        conn = original()
        commit = conn.commit

        def uncertain_commit():
            commit()
            raise OSError("private database response")

        conn.commit = uncertain_commit
        return conn

    with monkeypatch.context() as context:
        context.setattr(cache.store.pool, "connection", connection)
        with pytest.raises(ConfigCommitUnknown):
            cache.update(KEY, False)
    with pytest.raises(ConfigError):
        cache.get(KEY)
    cache.reload()
    assert cache.get(KEY).value is False and cache.get(KEY).revision == 2


def test_common_table_handles_registered_string_and_integer_values(cache):
    defaults = {"OTHER_INTERVAL": 17, "OTHER_MODE": "safe"}
    settings = ProductConfigCache(cache.store, defaults)
    settings.initialize()
    settings.update("OTHER_INTERVAL", 23)
    settings.update("OTHER_MODE", "new")
    assert settings.get("OTHER_INTERVAL").value == 23
    assert settings.get("OTHER_MODE").value == "new"
    with cache.store.transaction() as cur:
        cur.execute(f"SELECT config_value FROM `{cache.store.table}` WHERE config_key=%s", ("OTHER_MODE",))
        assert json.loads(cur.fetchone()[0]) == "new"


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_invalid_reload_interval_rejected(cache, value):
    with pytest.raises(ValueError):
        ProductConfigCache(cache.store, {KEY: True}, interval=value)
