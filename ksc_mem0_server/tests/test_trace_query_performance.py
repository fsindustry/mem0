"""Trace 查询性能测试:窗口分页、待整理根事件过滤、异常列表和异步任务失败率。

迁移自 v2.4 MySQL 版本,适配 feat PG 方言:
- 表名 trace_node_product/trace_event_product → trace_event/trace_node(feat 分库不分表)
- JSON_UNQUOTE(JSON_EXTRACT(...)) → PG ->> / ->
- JSON_LENGTH → jsonb_array_length
- sqlite3 内存库 → 真实 PG fixture(feat SQL 含 jsonb_build_object/->>/jsonb_array_length 等 PG 专有函数)
- trace_id 使用 32 字符定长以匹配 CHAR(32) 列定义,编号保持与 v2.4 名称一致的字母序
- async_tasks 表相关测试:feat 无此表,需适配
- 表名归一化测试:feat 分库不分表,表名固定,跳过
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg  # noqa: F401  -- ensures psycopg is available for product_pool fixture
import pytest
from psycopg.rows import dict_row

from ksc_mem0_server.trace.list_reader import window_page
from ksc_mem0_server.trace.query import TraceQuery
from ksc_mem0_server.trace.store import TraceReader, TraceStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _tid(n):
    """构造 32 字符定长 trace_id(匹配 CHAR(32) 列定义)。

    编号按 v2.4 测试中可读名称的字母序分配,确保排序行为一致:
    1=capture-gap, 2=explicit-reason, 3=failure, 4=overdue, 5=parent,
    6=retrying, 7=second, 8=timeout, 9=unconfirmed, 10=unknown, 11=worker
    """
    return f"t{n:031d}"


def _ensure_trace_schema(pool):
    """建 trace_event / trace_node 表(与 TraceStore.ensure_schema 相同的 DDL)。"""
    store = TraceStore(pool, "p")
    store.ensure_schema()


def _insert_node(conn, row):
    """插入一行 trace_node 数据。"""
    cols = (
        "product_id", "trace_id", "node_type", "node_key", "request_id", "parent_span_id",
        "stage_key", "operation", "origin_trace_id", "status", "registered_at", "start_at",
        "end_at", "duration_ms", "total_tokens", "expected_end_at", "first_seen_revision",
        "detail_json", "updated_at",
    )
    placeholders = ", ".join(["%s"] * len(cols))
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO trace_node ({', '.join(cols)}) VALUES ({placeholders})",
            [row.get(c) for c in cols],
        )
    conn.commit()


def _insert_event(conn, row):
    """插入一行 trace_event 数据。"""
    cols = (
        "product_id", "event_id", "request_id", "trace_id", "node_type", "stage_key",
        "span_id", "parent_span_id", "event_type", "occurred_at", "data_json", "source_key",
        "received_at", "processed_at",
    )
    placeholders = ", ".join(["%s"] * len(cols))
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO trace_event ({', '.join(cols)}) VALUES ({placeholders})",
            [row.get(c) for c in cols],
        )
    conn.commit()


def _match(row, filters):
    """NodeReader 风格的简单行过滤,用于 fallback reader。"""
    fields = {
        "trace_ids": "trace_id", "origin_trace_ids": "origin_trace_id",
        "node_types": "node_type", "node_keys": "node_key",
        "request_id": "request_id",
    }
    for key, values in filters.items():
        if values is None:
            continue
        col = fields.get(key)
        if col is None:
            continue
        if isinstance(values, str):
            if row.get(col) != values:
                return False
        elif row.get(col) not in values:
            return False
    return True


def _make_fallback(reader, all_rows):
    """构造与 TraceReader 接口兼容的 fallback reader,用于对比查询层行为。"""
    return SimpleNamespace(
        read_rows=lambda **kw: [r for r in all_rows if _match(r, kw)],
        pending=reader.pending,
        pending_roots=reader.pending_roots,
        overview_dispatches=getattr(reader, "overview_dispatches", None),
        overview_pending=getattr(reader, "overview_pending", None),
        overview_entry_stages=getattr(reader, "overview_entry_stages", None),
        overview_stages=getattr(reader, "overview_stages", None),
        token_sort_rows=getattr(reader, "token_sort_rows", None),
        window_page=getattr(reader, "window_page", None),
        product_id=reader.product_id,
    )


# ---------------------------------------------------------------------------
# Test: window_page 分页
# ---------------------------------------------------------------------------

def test_window_paginates_matching_roots_and_spans_in_sql(product_pool):
    """验证 window_page 在真实 PG 上正确分页根节点和 Span。"""
    _ensure_trace_schema(product_pool)
    with product_pool.connection() as conn:
        base = datetime(2026, 11, 21, tzinfo=timezone.utc)
        for index, operation in enumerate(("add", "search", "add", "delete")):
            trace_id = _tid(index)
            at = base + timedelta(seconds=index)
            _insert_node(conn, {
                "product_id": "product", "trace_id": trace_id, "node_type": "ROOT",
                "node_key": "root", "request_id": trace_id, "parent_span_id": None,
                "stage_key": None, "operation": operation, "origin_trace_id": None,
                "status": "SUCCEEDED", "registered_at": at, "start_at": at, "end_at": at,
                "duration_ms": index, "total_tokens": 4, "expected_end_at": None,
                "first_seen_revision": 0, "detail_json": json.dumps({}),
                "updated_at": at,
            })
            _insert_node(conn, {
                "product_id": "product", "trace_id": trace_id, "node_type": "SPAN",
                "node_key": "chat", "request_id": trace_id, "parent_span_id": "root",
                "stage_key": None, "operation": operation, "origin_trace_id": None,
                "status": "SUCCEEDED", "registered_at": at, "start_at": at, "end_at": at,
                "duration_ms": index, "total_tokens": 4, "expected_end_at": None,
                "first_seen_revision": 0, "detail_json": json.dumps({"span_type": "model"}),
                "updated_at": at,
            })
        _insert_event(conn, {
            "product_id": "product", "event_id": "evt-0", "request_id": _tid(0),
            "trace_id": _tid(0), "node_type": "ROOT", "stage_key": None,
            "span_id": "root", "parent_span_id": None, "event_type": "STARTED",
            "occurred_at": base, "data_json": json.dumps({}), "source_key": None,
            "received_at": base + timedelta(seconds=1), "processed_at": None,
        })

        start = base
        end = start + timedelta(days=1)
        cutoff = datetime(2026, 5, 21, tzinfo=timezone.utc)
        now = datetime(2026, 11, 21, 1, tzinfo=timezone.utc)

        for spans, node_type in ((False, "ROOT"), (True, "SPAN")):
            cursor = conn.cursor(row_factory=dict_row)
            reader = TraceReader(cursor, "product", "1")
            reader.now = now
            reader.read_cutoff = cutoff
            request = SimpleNamespace(
                filters=SimpleNamespace(
                    operation=["add", "search"], status="SUCCEEDED", span_type="model",
                    span_status="SUCCEEDED", only_errors=False,
                ),
                sort_by="start_at", sort_order="desc",
            )
            rows, total, latest, oldest = window_page(
                reader, request, start, end, cutoff, 2, 1, spans=spans, now=now,
            )
            assert total == 3
            assert [(row["trace_id"], row["node_type"]) for row in rows] == [(_tid(1), node_type)]
            assert latest == base + timedelta(seconds=2)
            assert oldest == base + timedelta(seconds=1)

        # 修改状态后验证状态过滤
        with conn.cursor() as cur:
            cur.execute("UPDATE trace_node SET status='WAITING' WHERE trace_id=%s AND node_type='ROOT'", (_tid(0),))
            cur.execute("UPDATE trace_node SET status='FAILED' WHERE trace_id=%s AND node_type='ROOT'", (_tid(1),))
        conn.commit()

        for statuses, expected in [(["FAILED", "SUCCEEDED"], {_tid(1), _tid(2)}),
                                   (["PROCESSING", "FAILED"], {_tid(0), _tid(1)}),
                                   ("PROCESSING", {_tid(0)}),
                                   ([], {_tid(0), _tid(1), _tid(2)})]:
            request = SimpleNamespace(
                filters=SimpleNamespace(
                    operation=["add", "search"], status=statuses, span_type="model",
                    span_status="SUCCEEDED", only_errors=False,
                ),
                sort_by="start_at", sort_order="desc",
            )
            for spans in (False, True):
                cursor = conn.cursor(row_factory=dict_row)
                reader = TraceReader(cursor, "product", "1")
                reader.now = now
                reader.read_cutoff = cutoff
                rows, total, _, _ = window_page(
                    reader, request, start, end, cutoff, 1, 10, spans=spans, now=now,
                )
                assert total == len(expected)
                assert {row["trace_id"] for row in rows} == expected

        # trace-0 的根为等待,trace-1 的根失败但子 Span 成功,trace-2 的子 Span 跳过。
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trace_node SET detail_json=%s, status='SKIPPED' "
                "WHERE trace_id=%s AND node_type='SPAN'",
                (json.dumps({"span_type": "embedding"}), _tid(2)),
            )
        conn.commit()

        request = SimpleNamespace(
            filters=SimpleNamespace(
                operation=["add", "search"], status=["FAILED", "SUCCEEDED"],
                span_type=["embedding", "model"], span_status=["SUCCEEDED", "SKIPPED"],
                only_errors=False,
            ),
            sort_by="start_at", sort_order="desc",
        )
        for page, trace_num in enumerate((2, 1), 1):
            cursor = conn.cursor(row_factory=dict_row)
            reader = TraceReader(cursor, "product", "1")
            reader.now = now
            reader.read_cutoff = cutoff
            rows, count, _, _ = window_page(
                reader, request, start, end, cutoff, page, 1, spans=True, now=now,
            )
            assert count == 2 and [row["trace_id"] for row in rows] == [_tid(trace_num)]


# ---------------------------------------------------------------------------
# Test: pending_roots 操作过滤
# ---------------------------------------------------------------------------

def test_pending_root_operation_filter(product_pool):
    """验证 pending_roots 按操作类型过滤未整理的根事件。

    pending_roots 返回 trace_id 集合。v2.4 中 trace_id 即操作名;
    feat 中 trace_id 为 CHAR(32),用操作名右填充到 32 字符。
    """
    _ensure_trace_schema(product_pool)
    with product_pool.connection() as conn:
        start = datetime(2026, 11, 21, tzinfo=timezone.utc)
        for op in ("add", "search", "delete"):
            trace_id = op.ljust(32)
            _insert_event(conn, {
                "product_id": "p", "event_id": f"evt-{op}", "request_id": "req",
                "trace_id": trace_id, "node_type": "ROOT", "stage_key": None,
                "span_id": "root", "parent_span_id": None, "event_type": "STARTED",
                "occurred_at": start, "data_json": json.dumps({"operation": op}),
                "source_key": None, "received_at": start, "processed_at": None,
            })

        cursor = conn.cursor(row_factory=dict_row)
        reader = TraceReader(cursor, "p", "1")
        reader.read_cutoff = start
        result = reader.pending_roots(start, start + timedelta(days=1), operation=["add", "search"])
        assert result == {"add".ljust(32), "search".ljust(32)}


# ---------------------------------------------------------------------------
# Test: 表名归一化(feat 分库不分表)
# ---------------------------------------------------------------------------

def test_product_tables_normalize_hyphen_to_underscore_suffix():
    """feat 分库不分表:表名固定为 trace_event/trace_node,无后缀归一化。

    v2.4 中 product_id 的 '-' 归一化为 '_' 后缀以共用表名;
    feat 中每 product 独立 PG 库,库内表名固定,不再需要后缀归一化。
    """
    pytest.skip(reason="feat 分库不分表:表名固定 trace_event/trace_node,无后缀归一化")


# ---------------------------------------------------------------------------
# Test: 异常列表分页与窗口元数据
# ---------------------------------------------------------------------------

# trace_id 编号映射(按 v2.4 名称字母序):
CAPTURE_GAP = _tid(1)
EXPLICIT_REASON = _tid(2)
FAILURE = _tid(3)
OVERDUE = _tid(4)
PARENT = _tid(5)
RETRYING = _tid(6)
SECOND = _tid(7)
TIMEOUT = _tid(8)
UNCONFIRMED = _tid(9)
UNKNOWN = _tid(10)
WORKER = _tid(11)


def test_abnormal_lists_keep_match_reasons_paging_and_window_metadata(product_pool):
    """验证 TraceQuery.lists 在真实 PG 上正确返回异常列表、分页和窗口元数据。

    此测试在 v2.4 中使用 sqlite3 内存库和 fallback reader 对比;
    feat 中使用真实 PG,仍用 fallback reader(NodeReader)对比查询层行为。
    """
    _ensure_trace_schema(product_pool)
    with product_pool.connection() as conn:
        now = datetime(2026, 11, 21, 1, tzinfo=timezone.utc)
        population_start = now - timedelta(minutes=15)
        start = population_start
        cutoff = datetime(2026, 5, 21, tzinfo=timezone.utc)

        def insert(trace_id, node_key, status, *, fields=None, origin=None, deadline=None,
                   updated=None, tokens=10):
            node_type = "ROOT" if node_key == "root" else "SPAN"
            _insert_node(conn, {
                "product_id": "product", "trace_id": trace_id, "node_type": node_type,
                "node_key": node_key, "request_id": trace_id,
                "parent_span_id": None if node_key == "root" else "root",
                "stage_key": None, "operation": "add", "origin_trace_id": origin,
                "status": status, "registered_at": start, "start_at": start,
                "end_at": start, "duration_ms": None if status == "PROCESSING" else 10,
                "total_tokens": tokens, "expected_end_at": deadline,
                "first_seen_revision": 0,
                "detail_json": json.dumps(fields or {}),
                "updated_at": updated or start,
            })

        insert(FAILURE, "root", "FAILED")
        insert(TIMEOUT, "root", "SUCCEEDED")
        insert(TIMEOUT, "span", "SUCCEEDED", fields={"error": {"type": "timeout"}})
        insert(RETRYING, "root", "PROCESSING", fields={"execution": {"retrying": True}})
        insert(OVERDUE, "root", "SUCCEEDED")
        insert(OVERDUE, "span", "PROCESSING", deadline=now)
        insert(UNCONFIRMED, "root", "SUCCEEDED", fields={"failure_category": "observability_timeout"})
        insert(CAPTURE_GAP, "root", "FAILED", fields={
            "failure_category": "observability_unavailable", "result": {"business_effect": "UNKNOWN"},
        })
        insert(EXPLICIT_REASON, "root", "SUCCEEDED", fields={"abnormal": {"reasons": ["ambiguous"]}})
        insert(PARENT, "root", "SUCCEEDED")
        insert(PARENT, "span", "SUCCEEDED", updated=now - timedelta(seconds=10))
        insert(WORKER, "root", "FAILED", origin=PARENT)
        _insert_event(conn, {
            "product_id": "product", "event_id": "evt-parent", "request_id": PARENT,
            "trace_id": PARENT, "node_type": "ROOT", "stage_key": None,
            "span_id": "root", "parent_span_id": None, "event_type": "STARTED",
            "occurred_at": start, "data_json": json.dumps({}), "source_key": None,
            "received_at": start, "processed_at": None,
        })

        cursor = conn.cursor(row_factory=dict_row)
        reader = TraceReader(cursor, "product", "1")
        reader.read_cutoff = cutoff
        reader.now = now
        all_rows = reader.read_rows()
        fallback = _make_fallback(reader, all_rows)

        filters = SimpleNamespace(
            exact_id=None, trace_id=None, request_id=None, operation="add", status=None,
            only_errors=True, span_status=None, span_type=None,
        )
        for spans, sort_by in ((False, "start_at"), (False, "total_tokens")):
            request = SimpleNamespace(filters=filters, sort_by=sort_by, sort_order="desc", scope_context=None)
            for page in (1, 2, 3):
                expected = TraceQuery(fallback, now=now).lists(
                    request, population_start, now, page, 3, spans=spans,
                )
                actual = TraceQuery(reader, now=now).lists(
                    request, population_start, now, page, 3, spans=spans,
                )
                assert actual == expected
                assert actual["count"] == 8
                for row in actual["results"]:
                    if row["trace_id"] == CAPTURE_GAP:
                        assert row["abnormal"]["reasons"] == ["failure", "indeterminate"]
                    if not spans and row["trace_id"] == PARENT:
                        # 入口自身成功,因关联 worker 失败被纳入异常列表。
                        assert row["abnormal"]["reasons"] == ["failure"]
                        assert row["trace_kind"] == "ENTRY"

        filters.only_errors = False
        request = SimpleNamespace(filters=filters, sort_by="start_at", sort_order="desc", scope_context=None)
        query = TraceQuery(reader, now=now)
        root_list = query.lists(request, population_start, now, 1, 20)
        overview = query.overview(population_start, now, "add")
        assert root_list["count"] == overview["summary"]["trace_count"] == 8
        assert {row["trace_kind"] for row in root_list["results"]} == {"ENTRY"}

        # 追加关联 model/embedding Span 并验证 token 排序。
        insert(PARENT, "model", "SUCCEEDED",
               fields={"span_type": "model", "attributes": {"call_id": "shared-call"}}, tokens=4)
        insert(WORKER, "model", "SUCCEEDED",
               fields={"span_type": "model", "call_id": "shared-call"}, tokens=4)
        insert(WORKER, "embedding", "SUCCEEDED", fields={"span_type": "embedding"}, tokens=13)
        insert(UNKNOWN, "root", "SUCCEEDED", tokens=100)
        insert(UNKNOWN, "model", "SUCCEEDED", fields={"span_type": "model"}, tokens=None)
        insert(SECOND, "root", "SUCCEEDED", fields={"relations": [{
            "trace_id": WORKER, "direction": "OUTBOUND", "relation_type": "EXECUTION_ATTEMPT"
        }]})
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trace_node SET updated_at=%s WHERE trace_id=%s AND node_type='ROOT'",
                (now - timedelta(seconds=10), PARENT),
            )
        conn.commit()

        # 重新读取 all_rows 以包含新插入的节点。
        cursor2 = conn.cursor(row_factory=dict_row)
        reader2 = TraceReader(cursor2, "product", "1")
        reader2.read_cutoff = cutoff
        reader2.now = now
        all_rows2 = reader2.read_rows()
        fallback2 = _make_fallback(reader2, all_rows2)

        request = SimpleNamespace(filters=filters, sort_by="total_tokens", sort_order="desc", scope_context=None)
        query = TraceQuery(reader2, now=now)
        page = query.lists(request, population_start, now, 1, 2)
        expected = TraceQuery(fallback2, now=now).lists(request, population_start, now, 1, 2)
        assert page == expected
        assert [(row["trace_id"], row["total_tokens"]) for row in page["results"]] == [
            (PARENT, 17), (SECOND, 17),
        ]
        assert query.loaded == {PARENT, SECOND, WORKER}

        query = TraceQuery(reader2, now=now)
        last = query.lists(request, population_start, now, 5, 2)
        assert [(row["trace_id"], row["total_tokens"]) for row in last["results"]] == [
            (UNCONFIRMED, 10), (UNKNOWN, None),
        ]

        # Span 列表各种过滤组合。
        filters.only_errors = False
        for request_sort_order in ("asc", "desc"):
            for filters_span_type in ("internal", ["internal", "model"], None):
                filters.span_type = filters_span_type
                request = SimpleNamespace(
                    filters=filters, sort_by="total_tokens",
                    sort_order=request_sort_order, scope_context=None,
                )
                for number in (1, 2, 4, 9):
                    args = request, population_start, now, number, 2
                    expected = TraceQuery(fallback2, now=now).lists(*args, spans=True)
                    actual = TraceQuery(reader2, now=now).lists(*args, spans=True)
                    assert actual == expected


# ---------------------------------------------------------------------------
# Test: 异步任务失败率(feat 无 async_tasks 表)
# ---------------------------------------------------------------------------

def test_finished_http_dispatches_contribute_logical_task_samples():
    """验证 async_task_failures 按逻辑任务去重并计算失败率。

    此测试是纯 Python 逻辑测试,不依赖 SQL,直接从 v2.4 移植。
    feat 无 async_tasks 表,但 async_task_failures 使用 overview_dispatches
    读取派发 Span 的状态,逻辑不变。
    """
    now = datetime(2026, 11, 21)
    roots = [
        {"trace_id": "entry-a", "operation": "summary", "status": "FAILED",
         "detail_json": {"execution_mode": "async"}},
        {"trace_id": "entry-b", "operation": "summary", "status": "SUCCEEDED",
         "detail_json": {"execution_mode": "async"}},
        {"trace_id": "entry-c", "operation": "digest", "status": "FAILED",
         "detail_json": {"execution_mode": "async"}},
    ]
    dispatches = [
        {"trace_id": "entry-a", "status": "FAILED", "updated_at": now - timedelta(minutes=1),
         "detail_json": {"source_ref": "task-1"}},
        {"trace_id": "entry-b", "status": "SUCCEEDED", "updated_at": now,
         "detail_json": {"source_ref": "task-1"}},
        {"trace_id": "entry-c", "status": "FAILED", "updated_at": now,
         "detail_json": {"source_ref": "task-2"}},
    ]
    reader = SimpleNamespace(overview_dispatches=lambda *_: dispatches)
    query = TraceQuery(reader, now=now)
    assert query.async_task_failures(roots, {root["trace_id"]: [] for root in roots}) == {
        ("summary", "task-1"): False,
        ("digest", "task-2"): True,
    }
