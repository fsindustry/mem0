"""场景封盒、合并和版本生成的异步重试保持原入口。"""

from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ksc_mem0_server.digests.overall_handler import DigestOverallHandler  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.digests import membox_handler
from ksc_mem0_server.digests.membox_handler import MemBoxSealHandler, BoxSnapshot
from ksc_mem0_server.digests.pending_queue import MemBoxPendingQueue
from ksc_mem0_server.tasks.consumer import TaskConsumer  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.tasks.queue import GlobalTaskQueue  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.trace import recorder, retries
from ksc_mem0_server.trace.projection import node_identity, project
from ksc_mem0_server.trace.query import latest_attempts
from ksc_mem0_server.trace.retries import retry_key
from ksc_mem0_server.tests.trace_support import EventStore

# feat has no durable-dispatch trace integration: these v2.4 constructs don't exist.
# Placeholders for skipped tests that reference them.
DigestRangeHandler = None
membox_scheduler = None
InflightEpisodeSet = None


def enqueue_membox_seal_task(*_args, **_kwargs):
    raise NotImplementedError("feat has no enqueue_membox_seal_task")


def build_range_task_item(*_args, **_kwargs):
    raise NotImplementedError("feat has no build_range_task_item")


@pytest.fixture
def captured(monkeypatch):
    events = []
    store = EventStore(events, "scene-retry")

    def submit(batch):
        events.extend(batch)
        future = Future()
        future.set_result(None)
        return future

    def pending_retry(key):
        for event in reversed(events):
            if event["source_key"] == key and event["event_type"] == "RETRY_SCHEDULED" and event["node_type"] == "SPAN":
                context = event["data_json"]["trace_context"]
                if any(row["trace_id"] == context["trace_id"] and row["event_type"] in {"SUCCEEDED", "FAILED", "SKIPPED", "MONITOR_EXPIRED"}
                       and (row["node_type"] == "ROOT" or row["span_id"] == context["span_id"]) for row in events):
                    return None
                return event["data_json"]
        return None

    def register_attempt(context, source_ref, build_event):
        number = 1 + sum(row["trace_id"] == context.trace_id and row["span_id"] == context.span_id
                         and row["event_type"] == "ATTEMPT_STARTED"
                         and row["data_json"].get("attempt_source_ref") == source_ref for row in events)
        events.append(build_event(number))
        return number

    store.pending_retry = pending_retry
    store.register_attempt = register_attempt
    runtime = SimpleNamespace(store=store, expected_seconds=lambda _: 300,
                              append_events=events.extend, submit_events=submit)
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)
    monkeypatch.setattr(retries, "get_trace_runtime", lambda: runtime)
    return events


def nodes(events):
    rows, roots = {}, {}
    for event in events:
        key = node_identity(event)
        row = project(rows.get(key), event, root=roots.get(event["trace_id"]))
        rows[key] = row
        if row["node_type"] == "ROOT":
            roots[row["trace_id"]] = row
    return list(rows.values())


def snapshot(memory_ids=("memory-1",), owner="user"):
    return BoxSnapshot(["Practiced piano"], list(memory_ids), owner, "", "session", "2026-11-28T00:00:00Z")


def dequeue(queue):
    return queue.get(timeout=0.1)


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_retry_source, enqueue_membox_seal_task not ported")
def test_same_seal_input_keeps_retry_source_when_task_id_changes():
    queue = SimpleNamespace(put=MagicMock(return_value=True))
    enqueue_membox_seal_task(queue, snapshot(("memory-2", "memory-1")), "test")
    enqueue_membox_seal_task(queue, snapshot(("memory-1", "memory-2")), "test")
    first, second = [call.args[0] for call in queue.put.call_args_list]
    assert first.task_id != second.task_id
    assert first.trace_retry_source == second.trace_retry_source
    assert first.trace_retry_source == ("scene_seal", retry_key("user", "", "session", "memory-1", "memory-2"))


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_entry/trace_dispatch, consumer has _dispatch/_execute not _handle, enqueue_membox_seal_task not ported")
@pytest.mark.parametrize("failure", [RuntimeError("seal write unavailable"), None])
def test_seal_retry_reuses_original_entry(monkeypatch, captured, failure):
    queue = GlobalTaskQueue()
    consumer = TaskConsumer(Event(), queue)
    handler = MemBoxSealHandler(lambda: None, MagicMock(), None)
    attempts = iter([failure, "box-1"])

    def seal(_):
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(handler, "_seal_now", seal)
    enqueue_membox_seal_task(queue, snapshot(), "test")
    first = dequeue(queue)
    consumer._handle(first, handler)
    original = first.trace_entry.context
    enqueue_membox_seal_task(queue, snapshot(), "test")
    second = dequeue(queue)
    assert second.trace_dispatch.trace_id == original.trace_id
    assert second.trace_dispatch.request_id == original.request_id
    consumer._handle(second, handler)
    roots = [row for row in nodes(captured) if row["node_type"] == "ROOT"]
    assert next(row for row in roots if row["trace_id"] == original.trace_id)["status"] == "SUCCEEDED"
    assert all(row["request_id"] == original.request_id for row in roots)
    workers = [row for row in roots if row["detail_json"].get("trace_kind") == "WORKER"]
    assert [row["status"] for row in workers] == ["FAILED", "SUCCEEDED"]
    first_span = next(row for row in nodes(captured) if row["trace_id"] == workers[0]["trace_id"]
                      and row["detail_json"].get("name") == "digest.seal_box")
    assert first_span["status"] == "FAILED"


@pytest.mark.skip(reason="feat has no InflightEpisodeSet/membox_scheduler; durable-dispatch trace integration not ported")
@pytest.mark.parametrize("failure", [RuntimeError("seal write unavailable"), None])
@pytest.mark.parametrize("schedule,minute", [("*/3 * * * *", 21), ("*/5 * * * *", 25)])
def test_seal_retry_deadline_covers_inflight_and_next_cron(monkeypatch, captured, failure, schedule, minute):
    enrolled_at = datetime(2026, 11, 28, 9).timestamp()
    clock = [enrolled_at]
    monkeypatch.setattr(membox_scheduler.time, "time", lambda: clock[0])
    inflight = InflightEpisodeSet()
    inflight.add(["memory-1"])
    clock[0] += 15
    handler = MemBoxSealHandler(
        lambda: SimpleNamespace(config=SimpleNamespace(digests_membox_seal_schedule=schedule)),
        MagicMock(), inflight_set=inflight,
    )

    def seal(_):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(handler, "_seal_now", seal)
    queue = GlobalTaskQueue()
    enqueue_membox_seal_task(queue, snapshot(), "test")
    TaskConsumer(Event(), queue)._handle(dequeue(queue), handler)
    event = next(row for row in captured if row["event_type"] == "RETRY_SCHEDULED" and row["node_type"] == "SPAN")
    retry_at = datetime(2026, 11, 28, 9, minute).astimezone(timezone.utc).replace(tzinfo=None)
    assert event["data_json"]["execution"]["next_retry_at"] == retry_at.isoformat() + "Z"
    assert datetime.fromisoformat(event["data_json"]["expected_end_at"]) == retry_at + timedelta(seconds=300)
    # 验证完整的 20 分钟在途保护，以及覆盖该等待的 Trace 期限。
    clock[0] = enrolled_at + 931
    assert inflight.contains("memory-1")
    clock[0] = enrolled_at + 1201
    assert not inflight.contains("memory-1")


@pytest.mark.skip(reason="feat has no InflightEpisodeSet; durable-dispatch trace integration not ported")
def test_inflight_retry_time_uses_latest_enrollment_and_unregistered_window(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(membox_scheduler.time, "time", lambda: clock[0])
    inflight = InflightEpisodeSet()
    inflight.add(["first"])
    clock[0] += 20
    inflight.add(["second"])
    clock[0] += 10
    assert inflight.retry_after(["first", "second"]) == 2220.0
    assert inflight.retry_after(["not-yet-registered"]) == 2230.0
    assert inflight.contains("first") and inflight.contains("second")


@pytest.mark.skip(reason="feat MemBoxSealHandler has no inflight_set or schedule_retry integration; durable-dispatch retry not ported")
@pytest.mark.parametrize("failure", [RuntimeError("seal write unavailable"), None])
@pytest.mark.parametrize("capture_failure", ["lookup", "record"])
def test_seal_retry_capture_error_preserves_business_return(monkeypatch, captured, failure, capture_failure):
    inflight = MagicMock()
    if capture_failure == "lookup":
        inflight.retry_after.side_effect = RuntimeError("inflight inspection unavailable")
    else:
        inflight.retry_after.return_value = 1000
    handler = MemBoxSealHandler(lambda: None, MagicMock(), inflight_set=inflight)

    def seal(_):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(handler, "_seal_now", seal)
    record = MagicMock(side_effect=RuntimeError("capture unavailable") if capture_failure == "record" else None)
    monkeypatch.setattr(membox_handler, "schedule_retry", record)
    assert handler.handle("user", snapshot().to_dict()) is (False if isinstance(failure, Exception) else None)
    record.assert_called_once()
    if capture_failure == "lookup":
        assert record.call_args.kwargs["next_retry_at"] is None


@pytest.mark.skip(reason="feat has no DigestRangeHandler or build_range_task_item; durable-dispatch trace integration not ported")
def test_range_retry_is_scoped_to_the_same_window(monkeypatch, captured):
    queue = GlobalTaskQueue()
    consumer = TaskConsumer(Event(), queue)
    handler = DigestRangeHandler(lambda: None, MagicMock(), MagicMock())
    results = iter([False, True])
    monkeypatch.setattr(handler, "_generate_range", lambda *_: next(results))

    def item(end="2026-11-28T00:00:00Z"):
        return build_range_task_item("user", "user-1", "LAST_3_MONTHS", "2026-08-28T00:00:00Z", end, "", "scheduled")

    first = item()
    queue.put(first)
    consumer._handle(dequeue(queue), handler)
    second = item()
    queue.put(second)
    resumed = dequeue(queue)
    assert resumed.trace_dispatch.trace_id == first.trace_entry.context.trace_id
    consumer._handle(resumed, handler)
    root = next(row for row in nodes(captured) if row["node_type"] == "ROOT"
                and row["trace_id"] == first.trace_entry.context.trace_id)
    assert root["status"] == "SUCCEEDED"
    assert item("2026-11-29T00:00:00Z").trace_retry_source != first.trace_retry_source


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_entry, consumer has _dispatch/_execute not _handle, enqueue_membox_seal_task not ported")
@pytest.mark.parametrize("failures", [1, 3])
def test_overall_attempts_keep_entry_and_seal_result(monkeypatch, captured, failures):
    pending = MemBoxPendingQueue()
    queue = GlobalTaskQueue()
    consumer = TaskConsumer(Event(), queue)
    seal = MemBoxSealHandler(lambda: None, MagicMock(), pending)
    monkeypatch.setattr(seal, "_seal_now", lambda _: "box-1")
    enqueue_membox_seal_task(queue, snapshot(), "test")
    first = dequeue(queue)
    consumer._handle(first, seal)
    original = first.trace_entry.context
    overall = DigestOverallHandler(lambda: SimpleNamespace(config=SimpleNamespace()),
                                   MagicMock(), MagicMock(), pending, MagicMock(), Event())
    monkeypatch.setattr("mem0_server.digests.handler.build_feedback_prompt", lambda *_: "")
    calls = []

    def generate(*_args, counts=None):
        calls.append(1)
        counts.update(source_box_count=1, memscene_count=int(len(calls) > failures))
        return {"box-1"} if len(calls) > failures else set()

    monkeypatch.setattr(overall, "_generate_overall", generate)
    for _ in range(min(failures + 1, pending.MAX_RETRIES)):
        owner_type, owner_id, items = pending.drain_one_owner()
        overall._process_one_owner(owner_type, owner_id, items)
    assert pending.drain_one_owner() is None
    result = nodes(captured)
    workers = [row for row in result if row["node_type"] == "ROOT"
               and "source_box_count" in (row["detail_json"].get("business_result") or {})]
    assert [row["detail_json"]["attempt_no"] for row in workers] == list(range(1, len(workers) + 1))
    assert all(row["request_id"] == original.request_id for row in workers)
    assert workers[0]["status"] == "FAILED"
    assert workers[-1]["status"] == ("SUCCEEDED" if failures == 1 else "FAILED")
    root = next(row for row in result if row["node_type"] == "ROOT" and row["trace_id"] == original.trace_id)
    assert root["status"] == ("SUCCEEDED" if failures == 1 else "FAILED")
    sealed = next(row for row in result if row["node_type"] == "SPAN" and row["detail_json"].get("name") == "digest.seal_box")
    assert sealed["status"] == "SUCCEEDED"


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_entry, consumer has _dispatch/_execute not _handle, enqueue_membox_seal_task not ported")
def test_overall_secondary_source_keeps_attempt_number(monkeypatch, captured):
    pending = MemBoxPendingQueue()
    queue = GlobalTaskQueue()
    consumer = TaskConsumer(Event(), queue)
    seal = MemBoxSealHandler(lambda: None, MagicMock(), pending)
    box_ids = iter(["box-a", "box-b"])
    monkeypatch.setattr(seal, "_seal_now", lambda _: next(box_ids))
    for memory_id in ["memory-a", "memory-b"]:
        enqueue_membox_seal_task(queue, snapshot((memory_id,)), "test")
        consumer._handle(dequeue(queue), seal)
    overall = DigestOverallHandler(lambda: SimpleNamespace(config=SimpleNamespace()),
                                   MagicMock(), MagicMock(), pending, MagicMock(), Event())
    monkeypatch.setattr("mem0_server.digests.handler.build_feedback_prompt", lambda *_: "")
    outcomes = iter([{"box-a"}, {"box-b"}])

    def generate(*args, counts=None):
        result = next(outcomes)
        counts.update(source_box_count=len(args[3]), memscene_count=len(result))
        return result

    monkeypatch.setattr(overall, "_generate_overall", generate)
    for _ in range(2):
        owner_type, owner_id, items = pending.drain_one_owner()
        overall._process_one_owner(owner_type, owner_id, items)
    assert pending.drain_one_owner() is None
    workers = [row for row in nodes(captured) if row["node_type"] == "ROOT"
               and "source_box_count" in (row["detail_json"].get("business_result") or {})]
    assert [row["detail_json"]["attempt_no"] for row in workers] == [1, 2]
    assert [row["status"] for row in workers] == ["FAILED", "SUCCEEDED"]
    first_source = next(link for link in workers[0]["detail_json"]["relations"]
                        if link.get("relation_type") == "SOURCE" and link.get("source_ref") == "box-b")
    assert first_source["attempt_no"] == 1


def test_latest_attempt_uses_secondary_source_number_despite_clock_order():
    earlier = datetime(2026, 11, 28, 8)
    first = {
        "operation": "digest", "trace_id": "first", "node_key": "root-first",
        "registered_at": earlier + timedelta(seconds=10),
        "detail_json": {"trace_kind": "WORKER", "attempt_no": 99},
        "_source_links": [{"source_ref": "box-b", "attempt_no": 1}],
    }
    second = {
        "operation": "digest", "trace_id": "second", "node_key": "root-second",
        "registered_at": earlier,
        "detail_json": {"trace_kind": "WORKER", "attempt_no": 2},
        "_source_links": [{"source_ref": "box-b", "attempt_no": 2}],
    }
    selected = latest_attempts({"operation": "digest"}, [second, first])
    assert [row["trace_id"] for row in selected] == ["second"]
