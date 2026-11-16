# ruff: noqa: E402
"""Durable switch, database revisions, restart and peer-instance propagation."""

import pytest
from ksc_mem0_server.runtime_settings import ProductConfigCache
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.runtime_config import SensitiveRuntimeConfig

from .sensitive_conftest import MemoryConfigStore


def make_config(enabled=True, store=None):
    cache = ProductConfigCache(store or MemoryConfigStore(), {"SENSITIVE_FILTER_ENABLED": enabled})
    cache.initialize()
    return SensitiveRuntimeConfig(cache)


def test_non_bool_enabled_rejected():
    from ksc_mem0_server.sensitive import SensitiveRuntime

    with pytest.raises(ValueError):
        SensitiveRuntime(object(), enabled=1)
    with pytest.raises(ValueError):
        SensitiveRuntime(object(), enabled="true")


def test_default_snapshot_status_and_source():
    config = make_config(enabled=True)
    snap = config.snapshot()
    assert snap.status == 1
    assert snap.source == "database"
    assert snap.config_revision == 1
    assert isinstance(snap.runtime_id, str) and snap.runtime_id


def test_runtime_default_disables_filtering_without_creating_records():
    from ksc_mem0_server.sensitive import SensitiveRuntime

    from .sensitive_conftest import MemoryStore

    store = MemoryStore()
    current = SensitiveRuntime(store, config_store=store.config_store)
    current.initialize()
    prepared = current.prepare_fields({"text": "手机号：13812345678"}, source="v1")
    assert current.config.snapshot().status == 0
    assert prepared.fields == {"text": "手机号：13812345678"}
    assert prepared.observer is None and not store.records


@pytest.mark.skip(reason="待改用真 PG product_pool 重写:sqlite_adapter 的 SQLite 连接不支持 psycopg 上下文管理器,且 pg 版 store 的 DDL(TIMESTAMPTZ/JSONB/ON CONFLICT)在 SQLite 不兼容。核心 config 持久化行为已由 test_runtime_settings.py(13 个 PG 测试)覆盖。")
@pytest.mark.parametrize("env,expected", [(None, False), ("false", False), ("true", True)])
def test_startup_seeds_missing_database_setting_from_disabled_default_or_explicit_env(
    tmp_path, monkeypatch, env, expected
):
    from ksc_mem0_server import sensitive

    from .sqlite_adapter import Pool

    monkeypatch.setattr(sensitive, "_RUNTIME", None)
    monkeypatch.delenv("SENSITIVE_FILTER_ENABLED", raising=False)
    monkeypatch.delenv("SENSITIVE_HMAC_KEY", raising=False)
    if env is not None:
        monkeypatch.setenv("SENSITIVE_FILTER_ENABLED", env)
    current = sensitive.install_runtime(Pool(tmp_path / "startup.sqlite"), "defaults")
    assert current.config.snapshot().status == int(expected)
    assert current.settings.store.load(current.settings.defaults)["SENSITIVE_FILTER_ENABLED"].value is expected


@pytest.mark.skip(reason="待改用真 PG product_pool 重写:同 test_startup_seeds,sqlite_adapter 不兼容 pg 版 store。")
@pytest.mark.parametrize("saved", [False, True])
def test_disabled_default_on_restart_preserves_existing_database_setting(tmp_path, monkeypatch, saved):
    from ksc_mem0_server import sensitive

    from .sqlite_adapter import Pool

    monkeypatch.setattr(sensitive, "_RUNTIME", None)
    monkeypatch.delenv("SENSITIVE_HMAC_KEY", raising=False)
    monkeypatch.setenv("SENSITIVE_FILTER_ENABLED", "true" if saved else "false")
    pool = Pool(tmp_path / "restart.sqlite")
    first = sensitive.install_runtime(pool, "defaults")
    first.config.update(int(saved))
    revision = first.config.snapshot().config_revision
    monkeypatch.delenv("SENSITIVE_FILTER_ENABLED")
    restarted = sensitive.install_runtime(pool, "defaults")
    assert restarted.config.snapshot().status == int(saved)
    assert restarted.config.snapshot().config_revision == revision


def test_update_rejects_non_int_status():
    config = make_config(enabled=True)
    with pytest.raises(SensitiveError):
        config.update(True)
    with pytest.raises(SensitiveError):
        config.update("0")


def test_update_rejects_out_of_range_status():
    config = make_config(enabled=True)
    with pytest.raises(SensitiveError) as error:
        config.update(2)
    assert error.value.code == "SENSITIVE_INVALID_STATUS"
    assert error.value.status == 400


def test_update_increments_revision_and_marks_source_api():
    config = make_config(enabled=True)
    first = config.snapshot()
    config.update(0)
    config.update(1)
    snap = config.snapshot()
    assert snap.config_revision == first.config_revision + 2
    assert snap.source == "api"
    assert snap.status == 1


def test_describe_structure_and_product_scope():
    config = make_config(enabled=False)
    described = config.describe()
    assert described["parameter"] == "SENSITIVE_FILTER_ENABLED"
    assert described["scope"] == "product"
    assert described["persisted"] is True
    assert described["status"] == 0
    assert "runtime_id" in described and "config_revision" in described


def test_update_failed_request_preserves_value():
    config = make_config(enabled=True)
    before = config.snapshot()
    try:
        config.update(2)
    except SensitiveError:
        pass
    assert config.snapshot() is before


def test_restart_uses_database_value_and_revision_instead_of_startup_default():
    first = make_config(enabled=True)
    first.update(0)
    restarted = make_config(enabled=True, store=first.settings.store)
    assert restarted.snapshot().status == 0
    assert restarted.snapshot().config_revision == first.snapshot().config_revision
    assert restarted.snapshot().runtime_id != first.snapshot().runtime_id


def test_peer_management_reads_database_while_matching_waits_for_refresh():
    first = make_config()
    peer = make_config(store=first.settings.store)
    first.update(0)
    assert peer.snapshot().status == 1
    assert peer.read()["status"] == 0
    peer.settings.reload()
    assert peer.snapshot().status == 0
    assert peer.snapshot().config_revision == first.snapshot().config_revision


def test_write_failure_keeps_cache_and_database_unchanged():
    config = make_config()
    before = config.snapshot()
    config.settings.store.fail_update = True
    with pytest.raises(SensitiveError):
        config.update(0)
    assert config.snapshot() is before and config.read()["status"] == 1


def test_transient_reload_failure_keeps_last_value_without_cache_expiry():
    config = make_config()
    before = config.snapshot()
    config.settings.store.fail_load = True
    with pytest.raises(OSError):
        config.settings.reload()
    assert config.snapshot() is before


def test_post_commit_publication_failure_is_saved_but_cache_rejects_matching(monkeypatch):
    config = make_config()
    monkeypatch.setattr(config.settings, "_publish", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError()))
    result = config.update(0)
    assert result["persisted"] is True and result["cache_refreshed"] is False
    assert result["status"] == 0 and config.read()["status"] == 0
    with pytest.raises(SensitiveError):
        config.snapshot()
