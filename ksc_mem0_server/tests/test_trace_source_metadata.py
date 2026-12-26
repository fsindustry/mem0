"""来源事件整理、历史节点查询及跨 Trace 来源引用。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ksc_mem0_server.trace.projection import project
from ksc_mem0_server.trace.query import TraceQuery, source_fields, span_payload


START = datetime(2026, 11, 28, 7, 2)
TRACE_ID = "a" * 32
ROOT_ID = "b" * 16
SPAN_ID = "c" * 16


def event(kind, millis, *, root=False, data=None):
    return {
        "product_id": "source-test", "request_id": "source-request", "trace_id": TRACE_ID,
        "node_type": "ROOT" if root else "SPAN", "span_id": ROOT_ID if root else SPAN_ID,
        "parent_span_id": None if root else ROOT_ID, "stage_key": None if root else "digest.compose",
        "occurred_at": START + timedelta(milliseconds=millis), "event_type": kind, "data_json": data or {},
    }


def completed_nodes():
    root = project(None, event("STARTED", 0, root=True, data={"operation": "digest"}))
    root = project(root, event("SUCCEEDED", 20, root=True, data={"duration_ms": 20}))
    span = project(None, event("STARTED", 1, data={
        "operation": "digest", "name": "digest.seal_box", "span_type": "storage",
    }), root=root)
    span = project(span, event("SUCCEEDED", 18, data={
        "duration_ms": 17, "result": {"membox_id": "box-1", "membox_count": 1},
    }), root=root)
    return root, span


@pytest.mark.parametrize("after_finish", [False, True])
def test_linked_source_survives_projection_and_replay(after_finish):
    root, finished = completed_nodes()
    link = event("LINKED", 10, data={"source_kind": "scene_membox", "source_ref": "box-1"})
    span = finished if after_finish else project(None, event("STARTED", 1, data={
        "operation": "digest", "name": "digest.seal_box", "span_type": "storage",
    }), root=root)
    span = project(span, link, root=root)
    if not after_finish:
        span = project(span, event("SUCCEEDED", 18, data={
            "duration_ms": 17, "result": {"membox_id": "box-1", "membox_count": 1},
        }), root=root)
    span = project(span, link, root=root)
    assert span["detail_json"]["source_kind"] == "scene_membox"
    assert span["detail_json"]["source_ref"] == "box-1"
    payload = span_payload(span, root, START + timedelta(seconds=1))
    assert (payload["source_kind"], payload["source_ref"]) == ("scene_membox", "box-1")
    assert (span["status"], span["duration_ms"], span["end_at"]) == (
        "SUCCEEDED", 17, START + timedelta(milliseconds=18),
    )


def test_root_link_keeps_its_source_and_deduplicates_relation():
    root = project(None, event("STARTED", 0, root=True, data={
        "operation": "digest", "source_kind": "input_operation", "source_ref": "input-1",
    }))
    link = event("LINKED", 5, root=True, data={
        "trace_id": "d" * 32, "root_span_id": "e" * 16, "relation_type": "EXECUTION_ATTEMPT",
        "direction": "OUTBOUND", "source_ref": "box-1", "task_id": "box-1",
    })
    root = project(project(root, link), link)
    assert root["detail_json"]["source_ref"] == "input-1"
    assert root["detail_json"]["relations"] == [link["data_json"]]


def test_legacy_seal_source_is_visible_in_span_and_worker_origin():
    root, span = completed_nodes()
    payload = span_payload(span, root, START + timedelta(seconds=1))
    assert (payload["source_kind"], payload["source_ref"]) == ("scene_membox", "box-1")
    query = TraceQuery(SimpleNamespace(), now=START + timedelta(seconds=1))
    query.loaded.add(TRACE_ID)
    query.roots[TRACE_ID] = root
    query.rows[TRACE_ID] = [root, span]
    origin = query.origin_reference(TRACE_ID, SPAN_ID)
    assert (origin["source_kind"], origin["source_ref"]) == ("scene_membox", "box-1")


def test_recorded_source_takes_precedence_over_result():
    fields = source_fields({
        "name": "digest.seal_box", "source_kind": "scene_membox", "source_ref": "recorded-box",
        "result": {"membox_id": "result-box"},
    })
    assert (fields["source_kind"], fields["source_ref"]) == ("scene_membox", "recorded-box")
