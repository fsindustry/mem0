"""PostgreSQL 死锁/锁等待的整事务重试。

迁移自 mem0_3 db_retry.py(MySQL→PG)。PG 无 gap lock,但并发 FOR UPDATE + UPDATE 同行
仍可能死锁(SQLSTATE 40P01 deadlock_detected)或锁等待超时(55P03 lock_not_available)。
本模块沿用 sensitive/store.py"重试整个事务、绝不重试行级语句"的范式:
- 仅重试 40P01(deadlock)/55P03(lock_not_available);
- 被装饰方法必须是"单个事务内完成的完整操作",重入安全(claim/publish 本就按
  租约/状态做幂等守卫;重试时另一事务的结果会经行锁与状态校验自然可见)。
"""

import functools
import logging
import random
import time

import psycopg

logger = logging.getLogger(__name__)

# PG SQLSTATE:40P01 deadlock_detected;55P03 lock_not_available
RETRIABLE_SQLSTATES = ("40P01", "55P03")
DEFAULT_ATTEMPTS = 4


def _retriable(error):
    sqlstate = None
    try:
        sqlstate = getattr(getattr(error, "diag", None), "sqlstate", None)
    except Exception:
        pass
    if not sqlstate:
        sqlstate = getattr(error, "sqlstate", None)
    return sqlstate in RETRIABLE_SQLSTATES


def run_with_deadlock_retry(fn, *, attempts=DEFAULT_ATTEMPTS, label="db-op"):
    for attempt in range(attempts):
        try:
            return fn()
        except psycopg.errors.DeadlockDetected:
            if attempt == attempts - 1:
                raise
            delay = 0.05 * (3 ** attempt) + random.uniform(0, 0.05)
            logger.warning("%s: PG deadlock (40P01), retry %.2fs (%d/%d)", label, delay, attempt + 2, attempts)
            time.sleep(delay)
        except psycopg.OperationalError as error:
            if not _retriable(error) or attempt == attempts - 1:
                raise
            delay = 0.05 * (3 ** attempt) + random.uniform(0, 0.05)
            sqlstate = getattr(getattr(error, "diag", None), "sqlstate", None)
            logger.warning("%s: PG error %s, retry %.2fs (%d/%d)", label, sqlstate, delay, attempt + 2, attempts)
            time.sleep(delay)


def deadlock_retry(method=None, *, attempts=DEFAULT_ATTEMPTS):
    """Retry the whole transaction for PG deadlock/lock-not-available."""

    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            return run_with_deadlock_retry(
                lambda: func(*args, **kwargs),
                attempts=attempts,
                label=func.__qualname__,
            )

        return wrapper

    return decorate(method) if method is not None else decorate
