"""场景封存、自动合并的阶段收尾顺序与查询回归。"""

from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ksc_mem0_server.digests.overall_handler import DigestOverallHandler
from ksc_mem0_server.digests.membox_handler import MemBoxSealHandler
from ksc_mem0_server.digests.pending_queue import MemBoxPendingQueue
from ksc_mem0_server.tasks.consumer import TaskConsumer  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.tasks.queue import GlobalTaskQueue, TaskItem  # noqa: F401 — preserved for durable-dispatch tasks
from ksc_mem0_server.trace import recorder
from ksc_mem0_server.trace.business import review_trace
from ksc_mem0_server.trace.projection import node_identity, project
from ksc_mem0_server.trace.query import TraceQuery
from ksc_mem0_server.tests.trace_support import NodeReader, EventStore

# feat has no DigestRangeHandler (v2.4 durable-dispatch class); placeholder for skipped tests.
DigestRangeHandler = None


@pytest.fixture
def captured(monkeypatch):
    """保留真实采集及关联事件，用内存回执替代数据库提交。"""
    events = []

    def submit(batch):
        events.extend(batch)
        result = Future()
        result.set_result(None)
        return result

    store = EventStore(events, "scene-test")
    runtime = SimpleNamespace(
        store=store, expected_seconds=lambda _: 300,
        append_events=events.extend, submit_events=submit,
    )
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)
    return events


def projected(events):
    """按生产整理逻辑生成节点，检查最终查询视图。"""
    rows, roots = {}, {}
    for event in events:
        identity = node_identity(event)
        row = project(rows.get(identity), event, root=roots.get(event["trace_id"]))
        rows[identity] = row
        if row["node_type"] == "ROOT":
            roots[event["trace_id"]] = row
    query = TraceQuery(NodeReader(rows.values()))
    query.roots.update(roots)
    query.loaded.update(roots)
    for row in rows.values():
        query.rows.setdefault(row["trace_id"], []).append(row)
    return query, roots


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_trigger_source, TaskConsumer has _dispatch/_execute not _handle")
@pytest.mark.parametrize("has_box", [True, False])
def test_seal_then_merge_closes_stages_before_root(monkeypatch, captured, has_box):
    pending = MemBoxPendingQueue()
    seal = MemBoxSealHandler(lambda: None, MagicMock(), pending)
    monkeypatch.setattr(seal, "_seal_now", lambda _: "box-1")
    queue = GlobalTaskQueue()
    item = TaskItem(
        "digests", "membox_seal", "user",
        {"messages": ["Practiced piano"], "memory_ids": ["memory-1"], "user_id": "user",
         "agent_id": "", "run_id": "session", "created_at": "2026-11-27T00:00:00Z"},
        task_id="seal-1", trace_trigger_source="scheduled",
    )
    assert queue.put(item)
    TaskConsumer(Event(), queue)._handle(item, seal)
    query, roots = projected(captured)
    entry = next(iter(roots.values()))
    entry_stages = {row["stage_key"]: row for row in query.stage_models(entry)}
    assert entry_stages["digest.compose"]["business_result"]["membox_count"] == 1
    assert entry["status"] == "PROCESSING"

    box = SimpleNamespace(id="box-1", payload={"created_at": "2026-11-27T00:00:00Z"})
    overall = DigestOverallHandler(
        memory_provider=lambda: SimpleNamespace(config=SimpleNamespace()),
        membox_store=SimpleNamespace(get=lambda _: box if has_box else None),
        memscene_store=MagicMock(), pending_queue=pending,
        feedback_store=MagicMock(), stop_event=Event(),
    )
    monkeypatch.setattr("mem0_server.digests.handler.build_feedback_prompt", lambda *args: "")

    def merge(boxes, *_args, counts=None):
        assert [value.id for value in boxes] == ["box-1"]
        with recorder.trace_step("digest.compose", "digest.merge_outputs"):
            counts["memscene_count"] += 1
        assert overall._save_scene_record("user", "user", "scene", "name", "text", "ALL", "", "",
                                          versioned=False) == "scene-1"
        return {"box-1"}

    monkeypatch.setattr(overall, "_persist_scene_record", lambda *args, **kwargs: "scene-1")
    monkeypatch.setattr(overall, "_classify_and_accumulate", merge)
    owner_type, owner_id, items = pending.drain_one_owner()
    overall._process_one_owner(owner_type, owner_id, items)
    assert pending.drain_one_owner() is None

    query, roots = projected(captured)
    entry = roots[entry["trace_id"]]
    worker = next(root for root in roots.values()
                  if "source_box_count" in (root["detail_json"].get("business_result") or {}))
    assert worker["status"] == "SUCCEEDED"
    assert entry["status"] == "SUCCEEDED"
    assert worker["request_id"] == entry["request_id"]
    assert worker["detail_json"]["business_result"]["memscene_count"] == int(has_box)
    stages = {row["stage_key"]: row for row in query.stage_models(worker)}
    assert stages["digest.prepare"]["status"] == "SUCCEEDED"
    assert stages["digest.compose"]["status"] == ("SUCCEEDED" if has_box else "SKIPPED")
    expected = "SUCCEEDED" if has_box else "SKIPPED"
    assert stages["digest.publish"]["status"] == expected
    assert next(s for s in query.stage_models(entry) if s["stage_key"] == "digest.publish")["status"] == expected
    steps = {r["detail_json"]["name"]: r for r in query.spans(worker["trace_id"]) if r["stage_key"] == "digest.publish"}
    assert steps["digest.save_record"]["status"] == expected
    assert steps["digest.commit_version"]["status"] == "SKIPPED"
    assert steps["digest.commit_version"]["detail_json"]["result"]["reason"]["code"] == "SCENE_VERSION_NOT_REQUESTED"
    if has_box:
        assert steps["digest.save_record"]["detail_json"]["result"]["record_id"] == "scene-1"
    else:
        assert steps["digest.save_record"]["detail_json"]["result"]["reason"]["code"] == "NO_PENDING_INPUT"
    assert all(row["end_at"] <= worker["end_at"]
               for row in query.rows[worker["trace_id"]] if row["end_at"] is not None)
    root_end = next(index for index, event in enumerate(captured)
                    if event["trace_id"] == worker["trace_id"]
                    and event["node_type"] == "ROOT" and event["event_type"] == "SUCCEEDED")
    assert all(index < root_end for index, event in enumerate(captured)
               if event["trace_id"] == worker["trace_id"] and event["node_type"] != "ROOT"
               and event["event_type"] in {"SUCCEEDED", "FAILED", "SKIPPED"})
    # 完成后重查入口可见后来生成的 Worker 关联。
    outbound = entry["detail_json"]["relations"]
    assert any(link["direction"] == "OUTBOUND" and link["trace_id"] == worker["trace_id"] for link in outbound)

@pytest.mark.skip(reason="feat has no DigestRangeHandler (no digests/handler.py module); durable-dispatch trace integration not ported")
@pytest.mark.parametrize(("record_id", "commit_ok", "save_status", "publish_status", "stage_status"), [
    ("id-1", True, "SUCCEEDED", "SUCCEEDED", "SUCCEEDED"),
    ("id-1", False, "SUCCEEDED", "FAILED", "FAILED"),
    (None, False, "FAILED", "SKIPPED", "FAILED"),
])
def test_version_result_tracks_content_and_chain_separately(
    monkeypatch, captured, record_id, commit_ok, save_status, publish_status, stage_status,
):
    handler = object.__new__(DigestRangeHandler)
    handler._memory_provider = MagicMock()
    handler._memscene_store = MagicMock()
    monkeypatch.setattr(handler, "_persist_scene_record", MagicMock(side_effect=["placeholder", record_id]))
    monkeypatch.setattr(handler, "_count_owner_memories", lambda *args: 1)
    monkeypatch.setattr(handler, "_commit_completed_to_chain", lambda *args: commit_ok)
    monkeypatch.setattr(handler, "_mark_all_failed", lambda *args: None)
    monkeypatch.setattr("mem0_server.digests.handler.call_merge_llm", lambda *args: "overview")
    monkeypatch.setattr("mem0_server.digests.handler.next_version_id", lambda *args: "1")
    with recorder.trace_root("digest") as root:
        result = handler._persist_all_scene("user", "u", "ALL", "", [], "", "manual")
        assert result is (record_id is not None and commit_ok)
    query, roots = projected(captured)
    trace_id = root.context.trace_id
    stage = next(s for s in query.stage_models(roots[trace_id]) if s["stage_key"] == "digest.publish")
    assert stage["status"] == stage_status
    merge = next(r for r in query.spans(trace_id) if r["detail_json"]["name"] == "digest.merge_outputs")
    save = next(r for r in query.spans(trace_id) if r["detail_json"]["name"] == "digest.save_record")
    assert merge["status"] == "SUCCEEDED"
    assert merge["end_at"] <= save["start_at"]
    steps = {r["detail_json"]["name"]: query.span_result(r, roots[trace_id], [])
             for r in query.spans(trace_id)}
    assert steps["digest.save_record"]["status"] == save_status
    assert steps["digest.commit_version"]["status"] == publish_status
    if publish_status == "SKIPPED":
        assert steps["digest.commit_version"]["result"]["reason"]["code"] == "SCENE_RECORD_UNAVAILABLE"

@pytest.mark.parametrize("operation", ["summary", "profile"])
def test_review_worker_reports_why_preparation_is_skipped(captured, operation):
    with recorder.trace_root(operation):
        with review_trace(operation, {"review_id": "review-1"}) as (worker, _):
            trace_id = worker.context.trace_id
    query, roots = projected(captured)
    prepare = next(s for s in query.stage_models(roots[trace_id]) if s["stage_key"] == operation + ".prepare")
    assert prepare["status"] == "SKIPPED"
    assert prepare["business_result"]["reason"]["code"] == "REVIEW_INPUT_CLAIMED"

@pytest.mark.skip(reason="feat _cascade_delete_episode_facts has no observe_delete trace receipt integration; v2.4 deletion receipts not ported")
def test_cascade_receipts_preserve_success_before_store_failure():
    from ksc_mem0_server.extraction.memory import _KscMemoryMixin
    from ksc_mem0_server.trace.deletion import collect_delete, delete_result

    memory = MagicMock()
    children = [SimpleNamespace(id=cid, payload={}) for cid in ("a", "b")]
    memory.atomic_store.list_for_deletion.return_value = [children]
    memory.atomic_store.delete.side_effect = [None, ValueError("storage unavailable")]
    with collect_delete() as rows:
        with pytest.raises(ValueError, match="storage unavailable"):
            _KscMemoryMixin._cascade_delete_episode_facts(memory, "episode", {})
    assert delete_result(rows, False)["cleanup_status"] == "PARTIAL"
    assert rows["child_fact"] == {"succeeded": 1, "failed": 1, "affected_count": 1}
    assert rows["child_history"]["affected_count"] == 1


def test_scene_compose_duration_counts_only_measured_runs():
    from datetime import datetime, timedelta
    from ksc_mem0_server.trace.projection import _stage_status

    node = {"node_key": "digest.compose", "start_at": None}
    detail = {}
    start = datetime(2026, 12, 10)
    for run, offset, duration in (("a", 0, 20), ("b", 500, 30)):
        _stage_status(node, detail, run, "STARTED", start + timedelta(milliseconds=offset), None)
        _stage_status(node, detail, run, "SUCCEEDED", start + timedelta(milliseconds=offset + duration), duration)
    assert node["duration_ms"] == 50
    assert node["end_at"] == start + timedelta(milliseconds=530)


@pytest.mark.skip(reason="feat ProfileRuntime has _generate(self, run, heartbeat) not static generate(runtime, policy, reviewer, counts=); v2.4 API not ported")
@pytest.mark.parametrize("inputs", [[], [{"id": "input-1"}]])
def test_profile_without_changes_reports_zero_counts(inputs):
    from ksc_mem0_server.profile.runtime import ProfileRuntime

    runtime = MagicMock()
    runtime.memory_provider.return_value = SimpleNamespace(config=SimpleNamespace())
    runtime._old.return_value = []
    runtime._call.return_value = []
    counts = {}
    assert ProfileRuntime.generate(runtime, {"inputs": inputs, "policy": {"prompt": ""}}, MagicMock(), counts=counts) is None
    assert counts == {"added_count": 0, "updated_count": 0}


def test_empty_cleanup_before_primary_failure_reports_failed(captured):
    from ksc_mem0_server.trace.business import storage_step
    from ksc_mem0_server.trace.deletion import collect_delete, delete_result, observe_delete

    with collect_delete() as rows, recorder.trace_root("delete"):
        observe_delete("source_message", 0)
        with pytest.raises(RuntimeError, match="unavailable"):
            with storage_step("delete.execute", "storage.milvus_delete", [], dependency="milvus",
                              action="delete", target_kind="episode"):
                raise RuntimeError("unavailable")
    assert rows["target"]["failed"] == 1
    assert delete_result(rows, False)["cleanup_status"] == "FAILED"
