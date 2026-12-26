from datetime import datetime, timedelta

from ksc_mem0_server.trace.projection import node_identity, project


START = datetime(2026, 11, 19, 12)


def event(kind, millis, *, node_type="SPAN", trace_id="a" * 32, data=None):
    return {
        "product_id": "product",
        "trace_id": trace_id,
        "request_id": "request",
        "node_type": node_type,
        "stage_key": "add.facts",
        "span_id": "1" * 16,
        "parent_span_id": "2" * 16,
        "occurred_at": START + timedelta(milliseconds=millis),
        "event_type": kind,
        "data_json": data or {},
    }


def test_node_identity_scopes_the_same_span_id_to_each_trace():
    one = event("STARTED", 0)
    two = event("STARTED", 0, trace_id="b" * 32)
    assert node_identity(one) != node_identity(two)
    assert node_identity(event("STARTED", 0, node_type="STAGE"))[-1] == "add.facts"


def test_late_start_and_actual_token_usage_update_one_completed_span():
    row = project(None, event("SUCCEEDED", 60, data={"duration_ms": 50}), revision=3)
    row = project(row, event("STARTED", 10))
    row = project(row, event("USAGE_REPORTED", 70, data={"total_tokens": 11}))
    assert row["status"] == "SUCCEEDED"
    assert row["start_at"] == START + timedelta(milliseconds=10)
    assert row["duration_ms"] == 50
    assert row["total_tokens"] == 11
    assert row["first_seen_revision"] == 3


def test_stage_spans_multiple_work_intervals():
    row = None
    for kind, millis, run, duration in (
        ("STARTED", 0, "r1", None),
        ("SUCCEEDED", 30, "r1", 30),
        ("STARTED", 40, "r2", None),
        ("SUCCEEDED", 80, "r2", 40),
    ):
        row = project(row, event(kind, millis, node_type="STAGE", data={"stage_run_id": run, "duration_ms": duration}))
    assert row["status"] == "SUCCEEDED"
    assert row["start_at"] == START
    assert row["end_at"] == START + timedelta(milliseconds=80)
    assert row["duration_ms"] == 80


def test_confirmed_result_preserves_timeout_history_and_actual_result():
    row = project(None, event("STARTED", 0))
    row = project(row, event("MONITOR_EXPIRED", 1000, data={"failure_category": "observability_timeout"}))
    row = project(row, event("SUCCEEDED", 1010, data={"business_result": {"written_count": 1}}))
    assert row["status"] == "SUCCEEDED"
    assert row["detail_json"]["business_result"] == {"written_count": 1}
    assert row["detail_json"]["abnormal"]["reasons"] == ["timeout"]
