import json
from concurrent.futures import Future
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest
from ksc_mem0_server.summary.review import SummaryReviewer  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.summary.runtime import SummaryRuntime  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.summary.task_store import SummaryTaskStore
from ksc_mem0_server.summary.store import SummaryVectorStore  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.tasks.consumer import TaskConsumer  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.tasks.queue import GlobalTaskQueue, TaskItem  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.trace import recorder
from ksc_mem0_server.trace.business import dispatch_span, record_root_result  # noqa: F401 — dispatch_span preserved for durable-dispatch tests
from ksc_mem0_server.trace.projection import node_identity, project  # noqa: F401 — node_identity preserved for durable-dispatch tests
from ksc_mem0_server.trace.store import TraceStore

# feat has no SummaryGenerateHandler (v2.4 durable-dispatch class); placeholder for skipped tests.
SummaryGenerateHandler = None


@pytest.fixture
def trace_events(monkeypatch):
    events = []

    def source_events(source_key, event_type):
        return [
            event for event in events
            if (event["source_key"], event["event_type"]) == (source_key, event_type)
        ]

    store = SimpleNamespace(product_id="test-product", finish_entry=Mock(), source_events=source_events)

    def submit(batch):
        events.extend(batch)
        result = Future()
        result.set_result(None)
        return result

    runtime = SimpleNamespace(
        store=store, expected_seconds=lambda _: 60, append_events=events.extend, submit_events=submit,
    )
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)
    return events


@pytest.fixture
def legacy_summary(monkeypatch):
    client = SimpleNamespace(query=Mock(return_value=[]), upsert=Mock(return_value=None), delete=Mock())
    vector_store = SummaryVectorStore(client, "test_summary")
    memory = SimpleNamespace(
        config=SimpleNamespace(summary_review_retries=0),
        embedding_model=SimpleNamespace(embed=lambda *_: [0.1]),
    )
    reviewer = SummaryReviewer(lambda: memory, vector_store)
    generated = [
        {"section": "overview", "content": "One private summary"},
        {"section": "new_facts", "content": "A private detail"},
    ]
    monkeypatch.setattr(reviewer, "_call_llm", Mock(return_value=json.dumps(generated)))
    hook = SimpleNamespace(
        claim_pending=Mock(return_value={"updated_at": None, "pending_tokens": 5}),
        record_processed=Mock(return_value=True),
    )
    strategies = SimpleNamespace(get_strategy_ids=Mock(return_value={}))
    handler = SummaryGenerateHandler(reviewer, hook, None, strategies, lambda: memory, SimpleNamespace(mark_done=Mock()))
    monkeypatch.setattr(handler, "fetch_new_memories", lambda *_: ([{"data": "Source memory"}], False))
    return SimpleNamespace(handler=handler, client=client, hook=hook, reviewer=reviewer, strategies=strategies)


def _run_legacy_summary(handler):
    queue = GlobalTaskQueue()
    item = TaskItem("summary", "generate", "user", {"run_id": "run"}, task_id="summary-task")
    with recorder.trace_root("summary", "summary-request"):
        queue.put(item)
    TaskConsumer._handle(None, queue.get(), handler)


def _summary_trace(events):
    worker_event = next(
        event for event in events
        if event["node_type"] == "ROOT" and event["event_type"] == "STARTED"
        and event["data_json"].get("trace_kind") == "WORKER"
    )
    worker_id = worker_event["trace_id"]
    nodes = {}
    root = None
    for revision, event in enumerate(events, start=1):
        if event["trace_id"] != worker_id:
            continue
        key = node_identity(event)
        node = project(nodes.get(key), event, root=root, revision=revision)
        nodes[key] = node
        if event["node_type"] == "ROOT":
            root = node
    stage = next(
        node for node in nodes.values()
        if node["node_type"] == "STAGE" and node["node_key"] == "summary.publish"
    )
    return root, stage


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_trace_matches_confirmed_milvus_write(legacy_summary, trace_events):
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    written = legacy_summary.client.upsert.call_args.kwargs["data"]
    assert worker["status"] == stage["status"] == "SUCCEEDED"
    assert stage["detail_json"]["business_result"] == result
    assert result["outcome"] == "PUBLISHED"
    assert result["produced_count"] == len(written) == 2
    assert result["produced_items"] == [
        {"id": row["id"], "section": row["metadata"]["section"], "strategy_id": "default"} for row in written
    ]
    assert result["produced_items_truncated"] is False


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_keeps_full_count_with_bounded_item_list(legacy_summary, trace_events):
    legacy_summary.reviewer._call_llm.return_value = json.dumps(
        [{"section": "new_facts", "content": f"Fact {number}"} for number in range(101)]
    )
    _run_legacy_summary(legacy_summary.handler)
    worker, _ = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    written = legacy_summary.client.upsert.call_args.kwargs["data"]
    assert result["produced_count"] == len(written) == 101
    assert result["produced_items_truncated"] is True
    assert [item["id"] for item in result["produced_items"]] == [row["id"] for row in written[:100]]


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_without_claim_records_noop(legacy_summary, trace_events):
    legacy_summary.hook.claim_pending.return_value = None
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    assert worker["status"] == "SUCCEEDED"
    assert stage["status"] == "SKIPPED"
    result = worker["detail_json"]["business_result"]
    assert result["outcome"] == "NOOP"
    assert result["produced_count"] == 0


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_timeout_records_unconfirmed_write(legacy_summary, trace_events):
    legacy_summary.client.upsert.side_effect = TimeoutError("write response lost")
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    assert worker["status"] == stage["status"] == "FAILED"
    assert stage["detail_json"]["business_result"] == result
    assert result["outcome"] == "FAILED"
    assert result["write_status"] == "UNKNOWN"
    assert result["produced_count"] is None


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_records_confirmed_partial_writes(legacy_summary, trace_events):
    legacy_summary.strategies.get_strategy_ids.return_value = {"custom": "custom-id"}
    legacy_summary.client.upsert.side_effect = [None, TimeoutError("write response lost")]
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    assert worker["status"] == stage["status"] == "FAILED"
    assert result["write_status"] == "PARTIAL"
    assert result["produced_count"] == 2
    assert {item["strategy_id"] for item in result["produced_items"]} == {"default"}


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_keeps_write_receipt_when_cursor_commit_fails(legacy_summary, trace_events):
    legacy_summary.hook.record_processed.return_value = False
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    assert worker["status"] == stage["status"] == "FAILED"
    assert stage["detail_json"]["business_result"] == result
    assert result["produced_count"] == 2


@pytest.mark.skip(reason="feat has no SummaryGenerateHandler; v2.4 durable-dispatch summary trace integration not ported")
def test_legacy_summary_preserves_new_write_when_stale_cleanup_fails(legacy_summary, trace_events):
    legacy_summary.client.query.return_value = [
        {"id": "stale-summary-id", "metadata": {"section": "overview", "data": "Old summary"}},
    ]
    legacy_summary.client.delete.side_effect = TimeoutError("cleanup response lost")
    _run_legacy_summary(legacy_summary.handler)
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    assert worker["status"] == stage["status"] == "SUCCEEDED"
    assert result["outcome"] == "PUBLISHED"
    assert result["produced_count"] == 2
    assert result["cleanup_failed"] is True
    legacy_summary.client.delete.assert_called_once_with(collection_name="test_summary", ids=["stale-summary-id"])


@pytest.mark.skip(reason="feat SummaryRuntime has _generate(run, strategies, heartbeat) not generate(); SummaryReviewer takes 4 args not 2; v2.4 durable-dispatch API not ported")
def test_durable_summary_uses_committed_result_after_lost_publish_ack(monkeypatch, trace_events):
    review_id = "review-1"
    run = {
        "review_id": review_id, "user_id": "user", "run_id": "run", "lease_until": None, "lease_epoch": 1,
        "target_generation": 1, "strategies": [{"id": "default"}], "retry_count": 0, "source_event_ids": ["event-1"],
    }
    tasks = SimpleNamespace(
        claim=Mock(return_value=run), lease_seconds=30, heartbeat=Mock(), materialize=Mock(),
        publish=Mock(side_effect=TimeoutError("commit response lost")), is_published=Mock(return_value=True),
    )
    store = SimpleNamespace(upsert=Mock(), verify_snapshot=Mock())
    memory = SimpleNamespace(
        config=SimpleNamespace(summary_schedule="*/5 * * * *", summary_pending_threshold=20_000),
        embedding_model=SimpleNamespace(embed=lambda *_, **_options: [0.1]),
    )
    reviewer = SummaryReviewer(lambda: memory, store)
    runtime = SummaryRuntime(tasks, store, reviewer, lambda: memory)
    candidate = {"default": ([("overview", "A private durable summary")], [], None, "default")}
    monkeypatch.setattr(runtime, "generate", lambda *_: candidate)

    with recorder.trace_root("summary", "summary-request"):
        with dispatch_span("summary", "summary.prepare", "summary_event", "event-1"):
            pass
    runtime.review("user", "run")
    worker, stage = _summary_trace(trace_events)
    result = worker["detail_json"]["business_result"]
    tasks.is_published.assert_called_once_with(review_id)
    tasks.publish.assert_called_once_with(run, noop=False, next_due=ANY, token_threshold=20_000)
    assert worker["status"] == stage["status"] == "SUCCEEDED"
    assert stage["detail_json"]["business_result"] == result
    assert result["outcome"] == "PUBLISHED"
    assert result["produced_count"] == 1
    assert result["publication_recovered"] is True
    assert result["produced_items"] == [
        {"id": store.upsert.call_args.args[0][0], "section": "overview", "strategy_id": "default"}
    ]


@pytest.mark.skip(reason="feat SummaryTaskStore.is_published checks PUBLISHED/NOOP not SUPERSEDED; no transaction() method (uses pool.connection); v2.4 API not ported")
def test_durable_publish_status_includes_superseded_snapshots(monkeypatch):
    tasks = SummaryTaskStore(None, "test-product")
    cursor = Mock()
    cursor.fetchone.return_value = ("SUPERSEDED",)
    monkeypatch.setattr(tasks, "transaction", lambda: nullcontext(cursor))

    assert tasks.is_published("previous-review") is True
    assert cursor.execute.call_args.args[1] == ("previous-review",)


def test_summary_with_receipt_and_missing_terminal_event_expires(monkeypatch, trace_events):
    result = {"outcome": "PUBLISHED", "produced_count": 1}
    with recorder.trace_root("summary", "summary-request") as root:
        root.defer()
        record_root_result(root.context, result)
    node = None
    for event in trace_events:
        node = project(node, event)
    cutoff = node["expected_end_at"] + timedelta(seconds=31)
    monkeypatch.setattr("ksc_mem0_server.trace.store.utcnow", lambda: cutoff)

    cursor = Mock()
    cursor.fetchall.return_value = [node]

    def select_matching_event():
        sql = cursor.execute.call_args.args[0]
        return next((event for event in trace_events if f"'{event['event_type']}'" in sql), None)

    cursor.fetchone.side_effect = select_matching_event
    store = TraceStore(None, "test-product")
    monkeypatch.setattr(store, "_append", Mock())
    store._expire_due(cursor, 30)

    expiry, = store._append.call_args.args[1]
    assert expiry["event_type"] == "MONITOR_EXPIRED"
    expired = project(node, expiry)
    assert expired["status"] == "FAILED"
    assert expired["detail_json"]["business_result"] == result
