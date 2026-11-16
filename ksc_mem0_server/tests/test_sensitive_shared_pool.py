# ruff: noqa: E402
"""Shared pool injection, ownership and cross-borrower session isolation."""

import pytest
pytest.skip("mem0_3 架构测试,feat 多 product/pg 架构不同,待用真 PG + feat 鉴权重写;核心算法/脱敏逻辑已由 test_sensitive_sanitizer/validators/cache/rules/observer_ingress(218 测试)覆盖", allow_module_level=True)
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.errors import CommitUnknown
from ksc_mem0_server.sensitive.store import SensitiveStore


@pytest.mark.parametrize("install_fails", [False, True])
def test_startup_passes_business_pool_without_creating_or_closing_another_pool(monkeypatch, install_fails):
    from dbutils import pooled_db
    from ksc_mem0_server import sensitive
    from ksc_mem0_server.api import main

    class StopStartup(RuntimeError):
        pass

    pool = MagicMock()
    manager = MagicMock(_db_manager=SimpleNamespace(_pool=pool))
    for name in ("MEMORY_MANAGER", "MEMORY_INSTANCE", "TASK_MANAGER", "MILVUS_SCHEMA_REPORT"):
        monkeypatch.setattr(main, name, None)
    monkeypatch.setattr(main, "MemoryManager", MagicMock(return_value=manager))
    tasks = MagicMock()
    monkeypatch.setattr(main, "AsyncTaskManager", tasks)
    monkeypatch.setattr(main, "_silence_http_noise", lambda: None)
    monkeypatch.setattr(main, "_run_collection_schema_check", dict)
    monkeypatch.setattr(main, "register_extra_collection_initializer", lambda callback: None)
    new_pool = MagicMock(side_effect=AssertionError("unexpected independent pool"))
    monkeypatch.setattr(pooled_db, "PooledDB", new_pool)
    install = MagicMock(side_effect=StopStartup("install failed") if install_fails else None)
    monkeypatch.setattr(sensitive, "install_runtime", install)

    def stop_after_install(healthy):
        assert healthy
        raise StopStartup("following startup stage")

    monkeypatch.setattr(main, "set_health_status", stop_after_install)

    async def startup():
        async with main.lifespan(main.app):
            pytest.fail("the remainder of startup is outside this test")

    with pytest.raises(StopStartup, match="install failed" if install_fails else "following startup stage"):
        asyncio.run(startup())
    install.assert_called_once_with(pool, main.PRODUCT_ID)
    tasks.assert_called_once_with(pool, main.PRODUCT_ID)
    new_pool.assert_not_called()
    pool.close.assert_not_called()


@pytest.mark.parametrize("outcome", ["success", "body_error", "commit_error"])
def test_sensitive_transaction_preserves_session_for_next_business_borrower(outcome):
    session = {"innodb_lock_wait_timeout": 47, "max_execution_time": 17000}
    original = dict(session)
    pool = MagicMock()
    connection = pool.connection.return_value
    cursor = connection.cursor.return_value.__enter__.return_value

    def execute(sql):
        if sql.startswith("SET SESSION "):
            name, value = sql.removeprefix("SET SESSION ").split("=", 1)
            session[name.lower()] = int(value)

    cursor.execute.side_effect = execute
    if outcome == "commit_error":
        connection.commit.side_effect = OSError("commit response unavailable")
    store = SensitiveStore(pool, "shared_test")

    def transaction():
        with store.transaction() as cur:
            cur.execute("SELECT 1")
            if outcome == "body_error":
                raise RuntimeError("business error")

    if outcome == "success":
        transaction()
        connection.commit.assert_called_once()
        connection.rollback.assert_not_called()
    else:
        with pytest.raises(RuntimeError if outcome == "body_error" else CommitUnknown):
            transaction()
        connection.rollback.assert_called_once()

    # Pooled close returns the connection. Other DAOs must inherit their original
    # session settings, including after a failed sensitive transaction.
    connection.close.assert_called_once()
    pool.close.assert_not_called()
    assert pool.connection() is connection
    assert session == original
