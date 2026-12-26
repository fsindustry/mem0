"""开始事件稍后整理时，业务类型仍可用于查询根节点及子节点。"""

from datetime import datetime, timedelta

import pytest

from ksc_mem0_server.trace.projection import project
from ksc_mem0_server.trace.store import TraceStore


OPERATIONS = ("add", "search", "update", "delete", "summary", "profile", "shared", "digest")


def event(kind, operation, node_type="ROOT"):
    """构造同一 Trace 的根事件或子节点事件。"""
    return {
        "product_id": "p", "trace_id": "a" * 32, "request_id": "request",
        "event_id": kind + node_type, "node_type": node_type,
        "stage_key": operation + ".prepare" if node_type != "ROOT" else None,
        "span_id": "b" * 16 if node_type == "ROOT" else "c" * 16,
        "parent_span_id": None if node_type == "ROOT" else "b" * 16,
        "event_type": kind,
        "occurred_at": datetime(2026, 11, 30) + timedelta(seconds=kind != "STARTED"),
        "data_json": {"operation": operation} if kind == "STARTED" else {},
    }


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("first", ("ACCEPTED", "SUCCEEDED", "LINKED"))
def test_delayed_start_supplies_the_query_operation(operation, first):
    row = project(None, event(first, operation))
    row = project(row, event("STARTED", operation))
    assert row["operation"] == operation
    assert row["detail_json"]["operation"] == operation
    assert row["start_at"] == datetime(2026, 11, 30)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_delayed_root_updates_existing_child_query_operation(operation):
    root = project(None, event("ACCEPTED", operation))
    child = project(None, event("QUEUED", operation, "SPAN"), root=root)
    written = []

    class Cursor:
        def execute(self, sql, params):
            pass

        def fetchall(self):
            return [root, child]

    store = TraceStore(None, "p")
    store._write_nodes = lambda cursor, rows, now: written.extend(rows)
    assert store._merge(Cursor(), [event("STARTED", operation)]) == 1
    assert {row["node_type"] for row in written} == {"ROOT", "SPAN"}
    assert all(row["operation"] == operation for row in written)
