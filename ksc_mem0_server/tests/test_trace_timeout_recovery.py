"""真实结束事件恢复超时节点，并在查询中保留异常记录。"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from ksc_mem0_server.trace.projection import project
from ksc_mem0_server.trace.query import TraceQuery
from ksc_mem0_server.trace.store import TraceStore

from ksc_mem0_server.tests.trace_support import EventStore

START = datetime(2026, 11, 30)
TRACE_ID = "a" * 32
OPERATIONS = ("add", "search", "update", "delete", "summary", "profile", "shared", "digest")


def event(kind, seconds, *, operation="add", node_type="SPAN", run="r1", data=None, span_id=None):
    """构造携带节点身份、实际时间和阶段轮次的事件。"""
    fields = {"operation": operation, **(data or {})}
    if node_type == "STAGE" and kind != "MONITOR_EXPIRED":
        fields["stage_run_id"] = run
    return {
        "product_id": "p", "trace_id": TRACE_ID, "request_id": "request",
        "event_id": f"{kind}-{seconds}-{node_type}-{run}", "node_type": node_type,
        "stage_key": operation + ".accept" if operation == "add" else operation + ".prepare",
        "span_id": span_id or ("b" * 16 if node_type == "ROOT" else "c" * 16),
        "parent_span_id": None if node_type == "ROOT" else "b" * 16,
        "event_type": kind, "occurred_at": START + timedelta(seconds=seconds),
        "data_json": fields, "source_key": None,
    }


def expired(operation="add", node_type="SPAN"):
    """返回已开始并记录观测超时的节点。"""
    row = project(None, event("STARTED", 0, operation=operation, node_type=node_type))
    return project(row, event("MONITOR_EXPIRED", 210, operation=operation, node_type=node_type, data={
        "failure_category": "observability_timeout", "result": {"business_effect": "UNKNOWN"},
    }))


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("node_type", ("ROOT", "STAGE", "SPAN"))
def test_actual_success_restores_status_timing_and_result(operation, node_type):
    row = expired(operation, node_type)
    actual = event("SUCCEEDED", 606, operation=operation, node_type=node_type, data={
        "duration_ms": 606000, "business_result": {"written_count": 1},
    })
    row = project(row, actual)
    assert row["status"] == "SUCCEEDED"
    assert row["end_at"] == actual["occurred_at"]
    assert row["duration_ms"] == 606000
    assert row["detail_json"]["business_result"] == {"written_count": 1}
    assert row["detail_json"]["abnormal"]["reasons"] == ["timeout"]
    assert row["detail_json"].get("failure_category") is None
    assert row["detail_json"].get("result") is None
    assert project(row, actual) == row


@pytest.mark.parametrize("status", ("FAILED", "SKIPPED"))
def test_actual_terminal_result_replaces_observational_failure(status):
    row = project(expired(), event(status, 606, data={
        "duration_ms": 606000, "error": {"code": "BUSINESS_FAILED"} if status == "FAILED" else None,
    }))
    assert row["status"] == status
    assert row["duration_ms"] == 606000
    assert row["detail_json"]["abnormal"]["reasons"] == ["timeout"]
    assert row["detail_json"].get("failure_category") is None
    if status == "FAILED":
        assert row["detail_json"]["error"]["code"] == "BUSINESS_FAILED"


def test_timeout_history_remains_when_monitor_event_is_processed_later():
    row = project(None, event("STARTED", 0))
    row = project(row, event("SUCCEEDED", 606, data={"duration_ms": 606000}))
    row = project(row, event("MONITOR_EXPIRED", 210, data={"failure_category": "observability_timeout"}))
    assert row["status"] == "SUCCEEDED"
    assert row["end_at"] == START + timedelta(seconds=606)
    assert row["duration_ms"] == 606000
    assert row["detail_json"]["abnormal"]["reasons"] == ["timeout"]
    assert row["detail_json"].get("failure_category") is None


def test_real_failure_keeps_its_confirmed_result():
    row = project(None, event("STARTED", 0))
    row = project(row, event("FAILED", 10, data={"duration_ms": 10000, "error": {"code": "CALL_FAILED"}}))
    row = project(row, event("SUCCEEDED", 606, data={"duration_ms": 606000}))
    assert row["status"] == "FAILED"
    assert row["duration_ms"] == 10000
    assert row["detail_json"]["error"]["code"] == "CALL_FAILED"


@pytest.mark.parametrize("first_status", ("SUCCEEDED", "FAILED"))
def test_stage_waits_for_all_started_runs_after_timeout(first_status):
    row = project(None, event("STARTED", 0, node_type="STAGE", run="one"))
    row = project(row, event("STARTED", 10, node_type="STAGE", run="two"))
    row = project(row, event("MONITOR_EXPIRED", 210, node_type="STAGE", data={
        "failure_category": "observability_timeout", "result": {"business_effect": "UNKNOWN"},
    }))
    row = project(row, event(first_status, 220, node_type="STAGE", run="one", data={"duration_ms": 220000}))
    assert row["status"] == "PROCESSING"
    assert row["end_at"] is None
    row = project(row, event("SUCCEEDED", 230, node_type="STAGE", run="two", data={"duration_ms": 220000}))
    assert row["status"] == first_status
    assert row["duration_ms"] == 230000
    assert row["detail_json"]["abnormal"]["reasons"] == ["timeout"]


def test_entry_waits_for_every_dispatched_source_to_finish():
    events = [event("STARTED", 0, node_type="ROOT"),
              event("HTTP_OBSERVED", 1, node_type="ROOT", data={"http_status": 200}),
              event("MONITOR_EXPIRED", 210, node_type="ROOT", data={"failure_category": "observability_timeout"})]
    for span in ["c" * 16, "d" * 16]:
        queued = event("QUEUED", 0, span_id=span)
        queued["source_key"] = span
        events.append(queued)
    events.append(event("SUCCEEDED", 606, span_id="c" * 16))
    store = EventStore(events, "p")
    def make_end(root, status, data):
        return event(status, 607, node_type="ROOT", data=data)

    store.finish_entry(SimpleNamespace(trace_id=TRACE_ID), make_end)
    assert not any(row["node_type"] == "ROOT" and row["event_type"] == "SUCCEEDED" for row in events)
    events.append(event("SUCCEEDED", 607, span_id="d" * 16))
    store.finish_entry(SimpleNamespace(trace_id=TRACE_ID), make_end)
    actual = events[-1]
    assert actual["event_type"] == "SUCCEEDED"
    row = project(expired(node_type="ROOT"), actual)
    assert row["status"] == "SUCCEEDED"
    assert row["duration_ms"] == 607000


def test_query_shows_success_and_the_retained_timeout():
    root = project(None, event("STARTED", 0, node_type="ROOT", data={"trace_kind": "ENTRY"}))
    root = project(root, event("SUCCEEDED", 607, node_type="ROOT", data={"duration_ms": 607000}))
    span = project(expired(), event("SUCCEEDED", 606, data={"duration_ms": 606000, "name": "model.embedding"}))
    query = TraceQuery(SimpleNamespace(), now=START + timedelta(seconds=608))
    query.rows = {TRACE_ID: [root, span]}
    summary = query.root_summary(root, [])
    assert summary["status"] == "SUCCEEDED"
    assert summary["error_span_count"] == 0
    assert summary["abnormal"] == {"matched": True, "reasons": ["timeout"]}
    assert summary["completeness"] == "COMPLETE"
    diagnosis = query.diagnosis(root, [span], [], [])
    assert diagnosis["primary_failure"] is None
    assert diagnosis["primary_abnormal"]["reasons"] == ["timeout"]
    assert "最终执行成功" in diagnosis["message"]


def test_observation_timeout_keeps_the_original_retry_binding():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE `trace_event`(product_id, source_key, trace_id, span_id, event_type, "
                       "node_type, occurred_at, received_at, event_id, data_json)")
    context = {"request_id": "original-request", "trace_id": TRACE_ID}
    connection.executemany("INSERT INTO `trace_event` VALUES (?,?,?,?,?,?,?,?,?,?)", [
        ("p", "source", TRACE_ID, "span", "RETRY_SCHEDULED", "SPAN", START.isoformat(),
         START.isoformat(), "retry", json.dumps({"trace_context": context})),
        ("p", None, TRACE_ID, "span", "MONITOR_EXPIRED", "SPAN", START.isoformat(),
         START.isoformat(), "timeout", "{}"),
    ])

    class Cursor:
        def execute(self, sql, params):
            self.cursor = connection.execute(sql.replace("%s", "?"), [
                value.isoformat() if isinstance(value, datetime) else value for value in params
            ])

        def fetchone(self):
            row = self.cursor.fetchone()
            return dict(row) if row is not None else None

    @contextmanager
    def transaction(**kwargs):
        yield Cursor()

    store = TraceStore(None, "p")
    store._transaction = transaction
    try:
        assert store.pending_retry("source")["trace_context"] == context
        connection.execute("INSERT INTO `trace_event` VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ("p", None, TRACE_ID, "span", "SUCCEEDED", "SPAN", START.isoformat(),
                            START.isoformat(), "done", "{}"))
        assert store.pending_retry("source") is None
    finally:
        connection.close()
