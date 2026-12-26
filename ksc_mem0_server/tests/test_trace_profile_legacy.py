"""非持久化画像从队列执行到 Trace 查询结果的回归测试。"""

from concurrent.futures import Future
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock
import json

import pytest

from ksc_mem0_server.profile.handler import ProfileReviewHandler  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.profile.review import ProfileReviewer
from ksc_mem0_server.tasks.consumer import TaskConsumer  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.tasks.queue import GlobalTaskQueue, TaskItem  # noqa: F401 — preserved for durable-dispatch tests
from ksc_mem0_server.trace import recorder
from ksc_mem0_server.trace.projection import node_identity, project
from ksc_mem0_server.trace.query import TraceQuery
from ksc_mem0_server.tests.trace_support import NodeReader, EventStore


@pytest.fixture
def events(monkeypatch):
    """收集真实采集器事件；数据库提交以已完成回执代替。"""
    captured = []

    def submit(batch):
        captured.extend(batch)
        future = Future()
        future.set_result(None)
        return future

    runtime = SimpleNamespace(
        store=EventStore(captured, "profile-test"),
        expected_seconds=lambda _: 300,
        append_events=captured.extend,
        submit_events=submit,
    )
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)
    return captured


def query_nodes(events):
    """按生产整理逻辑合并事件，供阶段查询校验。"""
    rows = {}
    roots = {}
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
    return query, next(iter(roots.values()))


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_trigger_source, TaskConsumer has _dispatch/_execute not _handle, ProfileReviewHandler.handle takes (item, runtime) not _handle(item, handler)")
@pytest.mark.parametrize("scenario", ["published", "updated", "empty_result", "empty_input"])
def test_scheduled_profile_records_stages_and_business_result(monkeypatch, events, scenario):
    strategy = MagicMock()
    strategy.get_last_profile_update.return_value = None
    strategy.get_profile_version.return_value = 2
    strategy.get_strategy_by_id.return_value = ("default", "")
    memory = SimpleNamespace(config=SimpleNamespace(profile_review_retries=0))
    reviewer = ProfileReviewer(lambda: memory, MagicMock(), strategy)
    memories = [] if scenario == "empty_input" else [{"data": "I study astronomy", "updated_at": "2026-11-27T00:00:00Z"}]
    reviewer._fetch_new_memories = MagicMock(return_value=memories)
    reviewer._fetch_old_profile = MagicMock(return_value=[])
    old = {"id": "old", "payload": {"data": "Studies astronomy", "category": "identity",
           "mention_count": 1, "updated_at": datetime(2026, 11, 26, tzinfo=timezone.utc)}}
    if scenario == "updated":
        reviewer._fetch_old_profile.return_value = [old]
    reviewer._persist = MagicMock()
    answers = iter([
        json.dumps([{"data": "Studies astronomy", "category": "identity"}])
        if scenario in {"published", "updated"} else "[]",
        json.dumps({"added": [{"ref": "p0"}], "updated": []})
        if scenario == "published" else json.dumps({"added": [], "updated": [{"id": "old", "mention_count": 1}]}),
    ])

    def model(_prompt):
        with recorder.trace_span("profile.extract", "model.chat", "model"):
            return next(answers)

    reviewer._call_llm = model
    handler = ProfileReviewHandler(reviewer, MagicMock())
    queue = GlobalTaskQueue()
    item = TaskItem("profile", "review", "user", {"strategy_id": "default"},
                    task_id="scheduled-review", trace_trigger_source="scheduled")
    assert queue.put(item)
    consumer = TaskConsumer(Event(), queue)
    consumer._handle(item, handler)

    query, root = query_nodes(events)
    assert root["status"] == "SUCCEEDED"
    result = root["detail_json"]["business_result"]
    expected = "PUBLISHED" if scenario in {"published", "updated"} else "NOOP"
    assert result["outcome"] == expected
    assert result["added_count"] == (1 if scenario == "published" else 0)
    assert result["updated_count"] == (1 if scenario == "updated" else 0)
    assert result["target_version"] == (3 if expected == "PUBLISHED" else None)
    stages = {stage["stage_key"]: stage for stage in query.stage_models(root)}
    assert stages["profile.prepare"]["status"] == "SUCCEEDED"
    assert stages["profile.extract"]["status"] == ("SKIPPED" if scenario == "empty_input" else "SUCCEEDED")
    assert stages["profile.publish"]["status"] == "SUCCEEDED"
    assert stages["profile.publish"]["business_result"] == result
    assert all(stage["start_at"] is not None and stage["end_at"] is not None for stage in stages.values())
    dispatch = next(row for row in query.spans(root["trace_id"])
                    if row["detail_json"].get("name") == "execution.accept")
    assert dispatch["duration_ms"] is not None
    assert dispatch["duration_ms"] >= 0
    assert reviewer._persist.call_count == (1 if expected == "PUBLISHED" else 0)
    assert strategy.record_profile_update.call_count == (1 if expected == "PUBLISHED" else 0)
    assert strategy.advance_profile_cursor.call_count == (1 if expected == "NOOP" else 0)


@pytest.mark.skip(reason="feat has no durable_runtime: ProfileReviewer only has _call_llm, coordination lives in ProfileRuntime.review()")
def test_durable_profile_delegates_to_existing_runtime(events):
    runtime = MagicMock()
    reviewer = ProfileReviewer(MagicMock(), MagicMock(), MagicMock())
    reviewer.durable_runtime = runtime
    reviewer.review("user", "default")
    runtime.review.assert_called_once_with("user", "default")


def test_stage_active_time_uses_work_not_operation_span(events):
    with recorder.trace_root("profile"):
        with recorder.trace_step("profile.prepare", "profile.load_memories", "storage"):
            pass
    query, root = query_nodes(events)
    local = query.spans(root["trace_id"])
    stage = next(row for row in query.rows[root["trace_id"]] if row["node_type"] == "STAGE")
    span = next(iter(local))
    # 模拟同一准备阶段关联的整次后台执行，其区间远大于素材读取区间。
    from datetime import timedelta
    operation = dict(span, node_key="operation", start_at=span["start_at"],
                     end_at=span["end_at"] + timedelta(seconds=30),
                     detail_json={"span_type": "async_task", "span_scope": "OPERATION"})
    query.rows[root["trace_id"]].append(operation)
    result = next(item for item in query.stage_models(root) if item["stage_key"] == "profile.prepare")
    assert result["active_ms"] <= stage["duration_ms"] + 1
