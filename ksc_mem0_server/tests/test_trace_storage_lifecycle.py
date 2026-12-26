"""TraceStore 生命周期测试:批量写入、重放校验、保留期清理。

迁移自 v2.4 MySQL 版本,适配 feat PG 方言:
- TIMESTAMPADD(MICROSECOND,...) → now() + make_interval(secs => %s / 1e6)
- 表名 trace_event_p/trace_node_p → trace_event/trace_node
- async_tasks 相关测试因 feat 移除该表而跳过。
"""

from contextlib import contextmanager
from datetime import datetime, timezone

from ksc_mem0_server.trace.retention import retention_cutoff
from ksc_mem0_server.trace.store import TraceStore, utcnow


def start_event(trace_id, event_id):
    return {
        "product_id": "p", "trace_id": trace_id, "event_id": event_id, "request_id": trace_id,
        "node_type": "ROOT", "stage_key": None, "span_id": "0123456789abcdef", "parent_span_id": None,
        "event_type": "STARTED", "occurred_at": utcnow(), "data_json": {"operation": "add"}, "source_key": None,
    }


def test_half_year_cutoff_preserves_utc_time_at_short_month():
    now = datetime(2026, 8, 31, 10, 5, 4, 927, tzinfo=timezone.utc)
    assert retention_cutoff(now) == datetime(2026, 2, 28, 10, 5, 4, 927, tzinfo=timezone.utc)


def test_bulk_root_registration_shares_one_insert():
    """feat PG 用 now() + make_interval(secs => %s / 1e6) 保存微秒偏移。

    EVENT_KEYS 有 12 个字段,每行 12 个值 + 1 个序号参数 = 13 个参数,
    序号位于 params[12], params[25], ... 即 params[12::13]。
    """

    class Cursor:
        rowcount = 2

        def execute(self, sql, params):
            calls.append((sql, params))

    calls = []
    events = [start_event("0" * 32, "first"), start_event("1" * 32, "second")]
    TraceStore(None, "p")._append(Cursor(), events)
    assert len(calls) == 1
    sql, params = calls[0]
    assert sql.count("make_interval(secs => %s / 1e6)") == 2
    assert params[12::13] == [0, 1]


def test_bulk_replay_readback_accepts_the_original_payload():
    event = start_event("0" * 32, "original")
    calls = []

    class Cursor:
        rowcount = 0

        def execute(self, sql, params):
            calls.append((sql, params))

        def fetchall(self):
            return [dict(event)]

    TraceStore(None, "p")._append(Cursor(), [event, event])
    assert len(calls) == 2
    assert calls[1][1] == ("p", "original")


def test_retention_removes_both_tables_by_trace_identity():
    trace_id = "0" * 32
    started = datetime(2026, 3, 17)
    calls = []

    class Cursor:
        rowcount = 1

        def execute(self, sql, params):
            calls.append((sql, params))
            if sql.startswith("SELECT trace_id FROM trace_node"):
                self.rows = [{"trace_id": trace_id}]
            elif sql.startswith("SELECT occurred_at FROM trace_event"):
                self.rows = [{"occurred_at": started}]

        def fetchall(self):
            return self.rows

    @contextmanager
    def transaction(read_only=False):
        yield Cursor()

    store = TraceStore(None, "p")
    store._transaction = transaction
    assert store.purge_expired(limit=1, now=datetime(2026, 11, 21)) == 1
    assert calls[0][1] == ("p", datetime(2026, 5, 21), 1)
    assert calls[-2:] == [
        ("DELETE FROM trace_event WHERE product_id=%s AND trace_id=%s", ("p", trace_id)),
        ("DELETE FROM trace_node WHERE product_id=%s AND trace_id=%s", ("p", trace_id)),
    ]


def test_async_add_deadline_records_business_status_from_existing_task():
    """feat 移除了 async_tasks 表,_task_statuses 恒返回空 dict。

    v2.4 的此测试依赖 async_tasks 表恢复业务终态,feat 中所有超时节点走
    观测超时路径(MONITOR_EXPIRED),无法恢复 SUCCEEDED 状态。
    """
    import pytest

    pytest.skip(reason="async_tasks removed in feat; _task_statuses always returns {}")
