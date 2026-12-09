"""db_retry PG 死锁重试单元测试。"""

import psycopg

from ksc_mem0_server.db_retry import deadlock_retry, run_with_deadlock_retry


def _make_operational_error(sqlstate):
    """构造带 sqlstate 的 psycopg OperationalError。"""
    err = psycopg.OperationalError("test lock error")
    err.sqlstate = sqlstate
    return err


def test_retries_on_deadlock_then_succeeds():
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise psycopg.errors.DeadlockDetected("deadlock")
        return "ok"

    # monkeypatch sleep 避免真实等待
    import ksc_mem0_server.db_retry as mod

    orig_sleep = mod.time.sleep
    mod.time.sleep = lambda _: None
    try:
        result = run_with_deadlock_retry(fn, attempts=4, label="test")
    finally:
        mod.time.sleep = orig_sleep
    assert result == "ok"
    assert len(calls) == 3


def test_retries_on_lock_not_available():
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 2:
            raise _make_operational_error("55P03")
        return "ok"

    import ksc_mem0_server.db_retry as mod

    orig_sleep = mod.time.sleep
    mod.time.sleep = lambda _: None
    try:
        result = run_with_deadlock_retry(fn, attempts=4, label="test")
    finally:
        mod.time.sleep = orig_sleep
    assert result == "ok"
    assert len(calls) == 2


def test_no_retry_on_non_retriable_error():
    calls = []

    def fn():
        calls.append(1)
        raise _make_operational_error("08006")  # non-retriable

    import ksc_mem0_server.db_retry as mod

    orig_sleep = mod.time.sleep
    mod.time.sleep = lambda _: None
    try:
        try:
            run_with_deadlock_retry(fn, attempts=4, label="test")
        except psycopg.OperationalError:
            pass
    finally:
        mod.time.sleep = orig_sleep
    assert len(calls) == 1


def test_exhausts_attempts_then_raises():
    calls = []

    def fn():
        calls.append(1)
        raise psycopg.errors.DeadlockDetected("deadlock")

    import ksc_mem0_server.db_retry as mod

    orig_sleep = mod.time.sleep
    mod.time.sleep = lambda _: None
    try:
        try:
            run_with_deadlock_retry(fn, attempts=3, label="test")
        except psycopg.errors.DeadlockDetected:
            pass
    finally:
        mod.time.sleep = orig_sleep
    assert len(calls) == 3


def test_deadlock_retry_decorator():
    calls = []

    class Store:
        @deadlock_retry
        def claim(self):
            calls.append(1)
            if len(calls) < 2:
                raise psycopg.errors.DeadlockDetected("deadlock")
            return "claimed"

    import ksc_mem0_server.db_retry as mod

    orig_sleep = mod.time.sleep
    mod.time.sleep = lambda _: None
    try:
        result = Store().claim()
    finally:
        mod.time.sleep = orig_sleep
    assert result == "claimed"
    assert len(calls) == 2
