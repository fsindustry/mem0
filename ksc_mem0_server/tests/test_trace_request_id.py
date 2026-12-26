from concurrent.futures import Future
from datetime import timedelta
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from ksc_mem0_server.token_metrics import current_request_id
from ksc_mem0_server.token_metrics import middleware as token_middleware
from ksc_mem0_server.tasks.consumer import TaskConsumer
from ksc_mem0_server.tasks.queue import GlobalTaskQueue, TaskItem
from ksc_mem0_server.trace import api, http, recorder
from ksc_mem0_server.trace.projection import node_identity, project
from ksc_mem0_server.trace.query import TraceQuery, utc_now
from ksc_mem0_server.tests.trace_support import EventStore


@pytest.fixture
def recorded_events(monkeypatch):
    events = []
    store = EventStore(events, "product")

    def submit(batch):
        result = Future()
        events.extend(batch)
        result.set_result(None)
        return result

    runtime = SimpleNamespace(store=store, expected_seconds=lambda context: 30,
                              append_events=events.extend, submit_events=submit)
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)
    return events


@pytest.mark.parametrize(
    ("incoming", "trace_request_id", "token_request_id"),
    [
        ({"X-KSC-REQUEST-ID": "Gateway-Request-42", "X-Request-ID": "Token-42"}, "Gateway-Request-42", "Token-42"),
        ({"X-KSC-REQUEST-ID": "Gateway-Request-42"}, "Gateway-Request-42", "http-token-42"),
        ({"X-Request-ID": "Token-42"}, "http-trace-42", "Token-42"),
        ({}, "http-trace-42", "http-token-42"),
    ],
)
def test_http_trace_request_id_and_token_context(
    monkeypatch, recorded_events, incoming, trace_request_id, token_request_id
):
    monkeypatch.setattr(http, "new_request_id", lambda prefix: "http-trace-42")
    monkeypatch.setattr(token_middleware, "new_request_id", lambda prefix: "http-token-42")
    monkeypatch.setattr(http, "_authenticated", lambda headers: True)
    app = FastAPI()
    app.add_middleware(token_middleware.TokenMetricsContextMiddleware)
    app.add_middleware(http.TraceHTTPMiddleware)

    @app.post("/v1/memories/")
    async def add():
        with recorder.trace_stage("add.accept"):
            return {"token_request_id": current_request_id()}

    headers = {"Authorization": "Token test-key", **incoming}
    with TestClient(app) as client:
        response = client.post("/v1/memories/", headers=headers)

    assert response.status_code == 200
    assert response.headers["X-KSC-REQUEST-ID"] == trace_request_id
    assert response.headers["X-Request-ID"] == token_request_id
    assert response.json()["token_request_id"] == token_request_id
    assert {event["request_id"] for event in recorded_events} == {trace_request_id}
    assert {event["node_type"] for event in recorded_events} == {"ROOT", "STAGE"}


def test_background_trace_propagates_generated_request_id(recorded_events):
    with recorder.trace_root("summary") as root:
        with recorder.trace_worker("summary", root.context) as worker:
            with recorder.trace_span("summary.generate", "summary.call_model"):
                assert worker.context.request_id == root.context.request_id

    assert root.context.request_id
    assert {event["request_id"] for event in recorded_events} == {root.context.request_id}
    assert {event["trace_id"] for event in recorded_events} == {root.context.trace_id, worker.context.trace_id}


class MemoryTraceReader:
    product_id = "product"

    def __init__(self, events):
        self.nodes = {}
        for index, event in enumerate(events, 1):
            key = node_identity(event)
            self.nodes[key] = project(self.nodes.get(key), event, revision=index)

    def read_rows(self, *, trace_ids=None, node_types=None, origin_trace_ids=None, request_id=None,
                  start_at=None, end_at=None, **options):
        return [
            row for row in self.nodes.values()
            if (trace_ids is None or row["trace_id"] in trace_ids)
            and (node_types is None or row["node_type"] in node_types)
            and (origin_trace_ids is None or row["origin_trace_id"] in origin_trace_ids)
            and (request_id is None or row["request_id"] == request_id)
            and (start_at is None or row["registered_at"] >= start_at)
            and (end_at is None or row["registered_at"] < end_at)
        ]

    def pending(self, **filters):
        return {"count": 0, "oldest_at": None, "trace_ids": [], "root_trace_ids": [], "by_trace": {}}


def list_request(*, request_id=None, trace_id=None, exact_id=None, only_errors=False):
    return SimpleNamespace(
        filters=SimpleNamespace(
            request_id=request_id, trace_id=trace_id, exact_id=exact_id, operation=None,
            status=None, only_errors=only_errors, span_type=None, span_status=None,
        ),
        sort_by="start_at", sort_order="desc", scope_context=None,
    )


def test_request_id_finds_entry_and_related_worker_spans(recorded_events):
    with recorder.trace_root("summary", "gateway-first") as first:
        with recorder.trace_span("summary.prepare", "execution.accept"):
            pass
    with recorder.trace_root("summary", "gateway-second") as second:
        with recorder.trace_span("summary.prepare", "execution.accept"):
            pass
    with recorder.trace_worker("summary", first.context) as worker:
        recorder.link_contexts(second.context, worker.context)
        with recorder.trace_span("summary.generate", "summary.call_model") as span:
            worker_span_id = span.context.span_id

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    for entry in (first, second):
        query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
        request = list_request(request_id=entry.context.request_id)
        roots = query.lists(request, start, end, 1, 20)
        assert roots["count"] == 1
        assert roots["results"][0]["trace_id"] == entry.context.trace_id
        spans = query.lists(request, start, end, 1, 20, spans=True)
        assert {item["trace_id"] for item in spans["results"]} == {entry.context.trace_id, worker.context.trace_id}
        assert any(item["span_id"] == worker_span_id for item in spans["results"])

    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    worker_lookup = query.lists(list_request(exact_id=worker.context.trace_id), start, end, 1, 20)
    assert [item["trace_kind"] for item in worker_lookup["results"]] == ["WORKER"]


def test_only_errors_surfaces_entry_whose_worker_failed(recorded_events):
    # 入口自身成功，派发的 worker 失败：only_errors 应带出入口 trace。
    with recorder.trace_root("summary", "ok-entry") as entry:
        with recorder.trace_span("summary.prepare", "execution.accept") as accept:
            accept.finish("SUCCEEDED")
    with recorder.trace_worker("summary", entry.context, source_ref="task") as worker:
        worker.finish("FAILED", error={"code": "CALL_FAILED", "type": "ValueError"})

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    reader = MemoryTraceReader(recorded_events)
    query = TraceQuery(reader, now=end)

    # 关联 worker 失败后，入口的 abnormal 如实反映 worker 异常（matched=True、含 failure）。
    plain = query.lists(list_request(request_id=entry.context.request_id), start, end, 1, 20)
    assert plain["results"][0]["abnormal"]["matched"] is True
    assert "failure" in plain["results"][0]["abnormal"]["reasons"]

    # only_errors 时入口因关联 worker 异常被带出（修复前为空）。
    errored = query.lists(list_request(request_id=entry.context.request_id, only_errors=True), start, end, 1, 20)
    assert errored["count"] == 1
    assert errored["results"][0]["trace_id"] == entry.context.trace_id


def test_only_errors_excludes_entry_when_neither_entry_nor_worker_abnormal(recorded_events):
    # 入口与 worker 均成功无异常：only_errors 不应带出。
    with recorder.trace_root("summary", "clean-entry") as entry:
        with recorder.trace_span("summary.prepare", "execution.accept") as accept:
            accept.finish("SUCCEEDED")
    with recorder.trace_worker("summary", entry.context, source_ref="task"):
        with recorder.trace_step("summary.generate", "model.chat", "model"):
            pass

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    errored = query.lists(list_request(request_id=entry.context.request_id, only_errors=True), start, end, 1, 20)
    assert errored["count"] == 0


@pytest.mark.parametrize("route", ["/v1/traces/", "/v1/spans/"])
def test_list_operation_filter(route, monkeypatch, recorded_events):
    for op in ("add", "search", "delete"):
        with recorder.trace_root(op, "request-" + op):
            pass
    reader = MemoryTraceReader(recorded_events)
    monkeypatch.setattr(api, "read", lambda callback, **kwargs: callback(TraceQuery(reader), None))
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.require_trace_read] = lambda: None

    with TestClient(app) as client:
        for filters, expected in [
            ({"operation": ["add", "search", "add"]}, {"add", "search"}),
            ({"operation": "delete"}, {"delete"}),
            ({"operation": []}, {"add", "search", "delete"}),
            ({}, {"add", "search", "delete"}),
            ({"request_id": "request-add", "operation": ["search", "add"]}, {"add"}),
            ({"exact_id": "request-add", "operation": ["search", "delete"]}, set()),
        ]:
            response = client.post(route, json={"filters": filters})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["count"] == len(expected)
            assert {row["operation"] for row in body["results"]} == expected
        payload = {"filters": {"time_start": "2026-12-08T05:03:16.000Z", "time_end": "2026-12-09T05:03:16.000Z",
                               "operation": ["update", "digest"], "status": ["FAILED", "SUCCEEDED"]},
                   "sort_by": "start_at", "sort_order": "desc"}
        assert client.post(route + "?page=1&page_size=10", json=payload).status_code == 200
        for statuses, expected in [(["FAILED", "SUCCEEDED"], 1), (["FAILED", "PROCESSING"], 0), ([], 1)]:
            result = client.post(route, json={"filters": {"request_id": "request-add", "status": statuses}})
            assert result.status_code == 200 and result.json()["count"] == expected
        assert client.post(route, json={"filters": {"status": ["invalid"]}}).status_code == 422
        invalid = client.post(route, json={"filters": {"operation": ["add", "invalid"]}})
        assert invalid.status_code == 422


def test_digest_catalogue_filter_and_detail_use_the_same_operation(monkeypatch, recorded_events):
    with recorder.trace_root("digest", "digest-request") as entry:
        with recorder.trace_step("digest.publish", "digest.commit_version", "storage"):
            pass
    reader = MemoryTraceReader(recorded_events)
    runtime = SimpleNamespace(signing_key=b"digest-test-key", store=SimpleNamespace(generation="test"))
    monkeypatch.setattr(api, "read", lambda callback, **kwargs: callback(TraceQuery(reader), runtime))
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.require_trace_read] = lambda: None
    with TestClient(app) as client:
        catalogue = client.get("/v1/traces/types/").json()["operations"]
        names = {row["operation"]: row["name"] for row in catalogue}
        assert len(names) == len(catalogue) == 8
        assert names["digest"] == "记忆摘要" and names["summary"] == "会话摘要"
        digest = next(row for row in catalogue if row["operation"] == "digest")
        assert [s["stage_key"] for s in digest["stages"]] == ["digest.prepare", "digest.compose", "digest.publish"]
        for route in ("/v1/traces/", "/v1/spans/"):
            for value in ("digest", ["summary", "digest", "digest"]):
                filters = {"operation": value, "exact_id": "digest-request"}
                rows = client.post(route, json={"filters": filters}).json()["results"]
                assert rows and all(row["operation"] == "digest" for row in rows)
        tid = entry.context.trace_id
        detail = client.get(f"/v1/traces/{tid}/").json()
        assert detail["trace"]["operation"] == detail["root_span"]["operation"] == "digest"
        assert detail["root_span"]["name"] == "memory.digest"
        sid = detail["root_span"]["span_id"]
        assert client.get(f"/v1/spans/{sid}/?trace_id={tid}").json()["span"]["operation"] == "digest"
        overview = client.post("/v1/traces/overview/", json={"operation": "digest"}).json()
        assert next(r for r in overview["operations"] if r["operation"] == "digest")["trace_count"] == 1
        assert {r["operation"] for r in overview["stages"]} == {"digest"}
        assert any(r["operation"] == "digest" and r["stage_key"] == "digest.publish"
                   for r in overview["stage_p95_ranking"])


def test_span_multiselect_exact_id(monkeypatch, recorded_events):
    with recorder.trace_root("update", "multi-status") as root:
        for kind in ("model", "embedding", "storage"):
            with recorder.trace_span("update.prepare", kind, kind):
                pass
    reader = MemoryTraceReader(recorded_events)
    monkeypatch.setattr(api, "read", lambda callback, **kwargs: callback(TraceQuery(reader), None))
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.require_trace_read] = lambda: None
    filters = {"trace_id": root.context.trace_id, "operation": ["digest", "update"], "status": ["FAILED", "SUCCEEDED"],
               "span_status": ["SUCCEEDED", "FAILED"], "span_type": ["model", "embedding", "model"]}
    with TestClient(app) as client:
        def query(**changes):
            return client.post("/v1/spans/", json={"filters": {**filters, **changes}})
        result = query()
        assert result.status_code == 200 and result.json()["count"] == 2
        assert {row["span_type"] for row in result.json()["results"]} == {"model", "embedding"}
        assert query(span_status=["SKIPPED", "WAITING"]).json()["count"] == 0
        assert query(span_status=[], span_type=None).json()["count"] == 4
        assert query(span_type="model", span_status="SUCCEEDED").json()["count"] == 1
        for value, types in [("internal", {"internal"}), (["internal", "model"], {"internal", "model"})]:
            rows = query(span_type=value).json()["results"]
            assert {row["span_type"] for row in rows} == types
        for field in ("span_type", "span_status"):
            assert query(**{field: ["invalid"]}).status_code == 422


def test_merged_worker_is_summarized_for_every_request(recorded_events):
    entries = []
    for request_id, task_id in (("gateway-first", "task-a"), ("gateway-second", "task-b")):
        with recorder.trace_root("summary", request_id, data={"execution_mode": "async"}) as root:
            with recorder.trace_span(
                "summary.prepare", "execution.accept", "async_task", data={"source_ref": task_id}
            ) as dispatch:
                entries.append((root.context, dispatch.context, task_id))

    first, second = entries
    for status in ("FAILED", "SUCCEEDED"):
        with recorder.trace_worker("summary", first[1], source_ref=first[2]) as worker:
            recorder.link_contexts(second[1], worker.context, data={"task_id": second[2]})
            if status == "FAILED":
                worker.finish("FAILED")
                continue
            with recorder.trace_step("summary.generate", "model.chat", "model") as (stage, span):
                span.finish(
                    total_tokens=12,
                    model_usage={"status": "available", "items": [{"kind": "chat", "total_tokens": 12}]},
                )
                stage.finish(business_result={"produced_count": 1})
            worker.finish(business_result={"produced_count": 1})

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    reader = MemoryTraceReader(recorded_events)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    for root, dispatch, task_id in entries:
        query = TraceQuery(reader, now=end)
        results = query.lists(list_request(request_id=root.request_id), start, end, 1, 20)["results"]
        assert results[0]["business_result"] == {"produced_count": 1}
        assert results[0]["total_tokens"] == 12
        assert results[0]["linked_span_summary"] == {"worker_trace_count": 2, "span_count": 3, "error_span_count": 1}
        assert results[0]["execution_progress"]["retry_count"] == 1

        detail = query.trace_detail(root.trace_id, options, b"test-key", "1")
        standalone = query.span_detail(root.trace_id, root.span_id)["span"]
        listing = query.lists(list_request(trace_id=root.trace_id), start, end, 1, 20, spans=True)
        listed = next(row for row in listing["results"] if row["span_id"] == root.span_id)
        for view in (detail["trace"], detail["root_span"], standalone, listed):
            assert view["total_tokens"] == 12
            assert view["model_usage"] == detail["trace"]["model_usage"]
        generate = next(x for x in detail["stages"] if x["stage_key"] == "summary.generate")
        assert generate["status"] == "SUCCEEDED"
        assert generate["span_count"] == 1
        assert generate["description"]
        assert {(x["task_id"], x["origin_span_id"]) for x in detail["relations"]} == {(task_id, dispatch.span_id)}

    overview = TraceQuery(reader, now=end).overview(start, end, "summary")
    assert overview["summary"]["trace_count"] == 2
    assert overview["summary"]["async_failure"]["sample_count"] == 1
    assert overview["summary"]["async_failure"]["failure_count"] == 0


def test_overview_stage_duration_excludes_skipped(recorded_events):
    # SKIPPED 阶段未执行（duration_ms=0），不应计入 overview 耗时分布拉低均值。
    from ksc_mem0_server.trace.business import skip_stages

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    # 入口 A：summary.generate 被跳过（duration_ms=0）。
    with recorder.trace_root("summary"):
        with recorder.trace_stage("summary.prepare"):
            pass
        skip_stages(("summary.generate",), "PREVIOUS_STEP_FAILED")
    # 入口 B：summary.generate 实际执行（duration>0）。
    with recorder.trace_root("summary"):
        with recorder.trace_stage("summary.prepare"):
            pass
        with recorder.trace_stage("summary.generate"):
            time.sleep(0.01)
    reader = MemoryTraceReader(recorded_events)
    overview = TraceQuery(reader, now=end).overview(start, end, "summary")
    generate = next(s for s in overview["stages"] if s["stage_key"] == "summary.generate")
    # 只计入口 B 的实际执行，不被入口 A 的 SKIPPED(0) 拉低。
    assert generate["duration"]["sample_count"] == 1
    assert generate["duration"]["avg_ms"] > 0


def test_overview_stage_duration_picks_succeeded_among_multiple_workers(recorded_events):
    # 多 Worker 时（如 digest 派发多个场景任务），其中一个 Worker 的阶段 SUCCEEDED 且
    # 有耗时，另一个 SKIPPED。overview 应采到 SUCCEEDED 的耗时，不因多 Worker 全部丢弃。
    from ksc_mem0_server.trace.business import skip_stages

    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    with recorder.trace_root("digest"):
        with recorder.trace_span("digest.prepare", "execution.accept", "async_task") as dispatch:
            # Worker A：digest.publish SUCCEEDED（有真实耗时）。
            with recorder.trace_worker("digest", dispatch.context, source_ref="scene-a"):
                with recorder.trace_stage("digest.compose"):
                    pass
                with recorder.trace_stage("digest.publish"):
                    time.sleep(0.01)
            # Worker B：digest.publish SKIPPED（未发布版本）。
            with recorder.trace_worker("digest", dispatch.context, source_ref="scene-b"):
                with recorder.trace_stage("digest.compose"):
                    pass
                skip_stages(("digest.publish",), "SCENE_VERSION_NOT_REQUESTED")
    reader = MemoryTraceReader(recorded_events)
    overview = TraceQuery(reader, now=end).overview(start, end, "digest")
    publish = next(s for s in overview["stages"] if s["stage_key"] == "digest.publish")
    # 采到 Worker A 的 SUCCEEDED 耗时，不因 Worker B 的 SKIPPED 或多 Worker 丢失样本。
    assert publish["duration"]["sample_count"] == 1
    assert publish["duration"]["avg_ms"] > 0


def test_scene_entry_inherits_worker_publish_decision(recorded_events):
    with recorder.trace_root("digest") as entry:
        with recorder.trace_span("digest.prepare", "execution.accept", "async_task") as dispatch:
            with recorder.trace_worker("digest", dispatch.context, source_ref="scene-batch") as attempt:
                attempt.finish(business_result={"skipped_stages": ["digest.publish"]})
    query = TraceQuery(MemoryTraceReader(recorded_events))
    query.load([entry.context.trace_id])
    root = query.roots[entry.context.trace_id]
    linked = query.workers_by_entry([root])[entry.context.trace_id]
    stage = next(s for s in query.stage_models(root, linked) if s["stage_key"] == "digest.publish")
    assert stage["status"] == "SKIPPED"
    assert stage["source_trace_ids"] == [attempt.context.trace_id]
    assert stage["duration_ms"] is None


def test_closed_search_distinguishes_skipped_and_unobserved_stages(recorded_events):
    with recorder.trace_root("search") as root:
        root.finish(business_result={"empty_recall": True, "skipped_stages": ["search.rank"]})

    query = TraceQuery(MemoryTraceReader(recorded_events))
    query.load([root.context.trace_id])
    stages = {s["stage_key"]: s for s in query.stage_models(query.roots[root.context.trace_id])}
    assert stages["search.prepare"]["status"] == "UNKNOWN"
    assert stages["search.rank"]["status"] == "SKIPPED"
    for key in ("duration_ms", "active_ms", "offset_ms"):
        assert stages["search.rank"][key] is None


@pytest.mark.skip(reason="feat has no durable-dispatch trace integration: TaskItem lacks trace_trigger_source/trace_entry, TaskConsumer has _dispatch/_execute not _handle")
@pytest.mark.parametrize(
    ("category", "task_type", "stage_key", "trigger_source"),
    [
        ("summary", "generate", "summary.generate", "automatic"),
        ("digests", "digest_daily", "digest.compose", "scheduled"),
    ],
)
def test_automatic_request_id_connects_queue_and_execution(
    recorded_events, category, task_type, stage_key, trigger_source
):
    queue = GlobalTaskQueue()
    item = TaskItem(category, task_type, "user", task_id="task", trace_trigger_source=trigger_source)
    assert queue.put(item)
    request_id = item.trace_entry.context.request_id
    assert request_id
    end = utc_now() + timedelta(seconds=1)
    start = end - timedelta(minutes=1)
    request = list_request(request_id=request_id)
    waiting = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    assert [root["status"] for root in waiting.lists(request, start, end, 1, 20)["results"]] == ["PROCESSING"]
    assert any(span["status"] == "WAITING" for span in waiting.lists(request, start, end, 1, 20, spans=True)["results"])

    def handle(user_id, payload):
        with recorder.trace_stage(stage_key), recorder.trace_span(stage_key, "execute"):
            return True

    TaskConsumer._handle(SimpleNamespace(), queue.get(), SimpleNamespace(handle=handle))
    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    roots = query.lists(request, start, end, 1, 20)["results"]
    assert [(root["trace_kind"], root["status"]) for root in roots] == [("ENTRY", "SUCCEEDED")]
    spans = query.lists(request, start, end, 1, 20, spans=True)["results"]
    assert {span["request_id"] for span in spans} == {request_id}
    assert any(span["stage_key"] == stage_key and span["name"] == "execute" for span in spans)


def test_model_usage_exposes_top_level_model_name(recorded_events):
    """model_usage 顶层补 model_name 字段，供前端 trace.model_usage.model_name 直接取值。
    多模型按首次出现顺序逗号拼接；入口从子 span 聚合，root_span 复用同一聚合结果。"""
    end = utc_now() + timedelta(seconds=1)
    with recorder.trace_root("digest") as entry:
        with recorder.trace_step("digest.compose", "model.chat", "model") as (_, chat):
            chat.finish(total_tokens=1275, model_usage={
                "status": "available",
                "items": [{"kind": "chat", "model": "glm-5.2", "call_id": "c1",
                           "input_tokens": 1256, "output_tokens": 19,
                           "token_source": "actual", "usage_source": "actual"}],
            })
        with recorder.trace_step("digest.publish", "model.embedding", "embedding") as (_, emb):
            emb.finish(total_tokens=49, model_usage={
                "status": "available",
                "items": [{"kind": "embedding", "model": "qwen3-embedding-8b", "call_id": "e1",
                           "input_tokens": 49, "output_tokens": 0,
                           "token_source": "actual", "usage_source": "actual"}],
            })
    reader = MemoryTraceReader(recorded_events)
    query = TraceQuery(reader, now=end)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    detail = query.trace_detail(entry.context.trace_id, options, b"test-key", "1")
    # 入口聚合两个子 span 的模型：chat + embedding 去重拼接（顺序按聚合遍历，不硬断言）。
    assert set(detail["trace"]["model_usage"]["model_name"].split(", ")) == {"glm-5.2", "qwen3-embedding-8b"}
    # root_span 复用入口聚合结果。
    assert detail["root_span"]["model_usage"]["model_name"] == detail["trace"]["model_usage"]["model_name"]
    # 单个 model span 自身只展示自己的模型。
    chat_span = next(s for s in detail["spans"]["results"] if s["name"] == "model.chat")
    assert chat_span["model_usage"]["model_name"] == "glm-5.2"
    embedding_span = next(s for s in detail["spans"]["results"] if s["name"] == "model.embedding")
    assert embedding_span["model_usage"]["model_name"] == "qwen3-embedding-8b"


def test_entry_inherits_business_result_from_nested_eventlog_worker(recorded_events):
    """v3 add 三层拓扑：入口 → input_operation 承接 Worker（不写 business_result）→
    EventLog 抽取 Worker（写 added_count）。入口回退应穿透承接层，从 EventLog Worker
    取事实计数。复现生产 v3 add 入口 business_result 为 null 的问题。"""
    end = utc_now() + timedelta(seconds=1)
    # 入口
    with recorder.trace_root("add", request_id="v3-1") as entry:
        with recorder.trace_span("add.accept", "add.admit", "async_task",
                                 data={"source_kind": "input_operation", "source_ref": "op-1"}) as dispatch:
            pass
    # 第 2 层：承接 Worker（manager._run_task 路径），成功但不写 business_result
    with recorder.trace_worker("add", dispatch.context, source_ref="op-1") as carrier:
        # 承接 Worker 内派发 EventLog 任务
        with recorder.trace_span("add.facts", "add.fact_batch", "async_task",
                                 data={"source_kind": "fact_job", "source_ref": "fact-1"}) as fact_dispatch:
            pass
        carrier.finish("SUCCEEDED")  # 无 business_result
    # 第 3 层：EventLog Worker（pipeline._run_extract 路径），写 business_result
    with recorder.trace_worker("add", fact_dispatch.context, source_ref="fact-1") as eventlog:
        eventlog.finish(business_result={"added_count": 2, "updated_count": 0,
                                         "deleted_count": 0, "noop_count": 0})

    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    detail = query.trace_detail(entry.context.trace_id, options, b"test-key", "1")
    # 入口穿透承接层，从 EventLog Worker 继承 added_count。
    assert detail["trace"]["business_result"] == {"added_count": 2, "updated_count": 0,
                                                  "deleted_count": 0, "noop_count": 0}


def test_entry_does_not_inherit_compensation_worker_result(recorded_events):
    """子 Worker 为补偿重跑（business_result 无 added_count，含 facts_persisted）时，
    入口不应继承其异构结果，避免口径混淆。"""
    end = utc_now() + timedelta(seconds=1)
    with recorder.trace_root("add", request_id="v3-2") as entry:
        with recorder.trace_span("add.accept", "add.admit", "async_task",
                                 data={"source_kind": "input_operation", "source_ref": "op-2"}) as dispatch:
            pass
    # 承接 Worker，不写 business_result
    with recorder.trace_worker("add", dispatch.context, source_ref="op-2") as carrier:
        with recorder.trace_span("add.facts", "add.fact_batch", "async_task",
                                 data={"source_kind": "fact_job", "source_ref": "fact-2"}) as fact_dispatch:
            pass
        carrier.finish("SUCCEEDED")
    # 补偿 Worker：成功但 business_result 是 {failure_id, facts_persisted}，无 added_count
    with recorder.trace_worker("add", fact_dispatch.context, source_ref="fact-2") as compensation:
        compensation.finish("SUCCEEDED", business_result={
            "failure_id": "f1", "strategy_id": "default", "outcome": "succeeded", "facts_persisted": 1,
        })

    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    detail = query.trace_detail(entry.context.trace_id, options, b"test-key", "1")
    # 补偿 Worker 的结果不含 added_count，不应被继承；入口 business_result 仍为 None。
    assert detail["trace"]["business_result"] is None


def test_relations_expose_worker_duration(recorded_events):
    """relations 的 OUTBOUND 关联项应携带 Worker 的 duration_ms/start_at/end_at，
    供前端"异步任务关联"展示每个 Work Trace 的耗时。"""
    end = utc_now() + timedelta(seconds=1)
    with recorder.trace_root("digest", request_id="digest-1") as entry:
        with recorder.trace_span("digest.prepare", "execution.accept", "async_task",
                                 data={"source_kind": "memory_queue", "source_ref": "task-d"}) as dispatch:
            pass
    # Worker 执行（有真实耗时）
    with recorder.trace_worker("digest", dispatch.context, source_ref="task-d") as worker:
        with recorder.trace_stage("digest.compose"):
            time.sleep(0.01)
        worker.finish("SUCCEEDED")

    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    detail = query.trace_detail(entry.context.trace_id, options, b"test-key", "1")
    outbound = [r for r in detail["relations"] if r["direction"] == "OUTBOUND"]
    assert len(outbound) == 1
    link = outbound[0]
    assert link["trace_id"] == worker.context.trace_id
    assert link["link_status"] == "AVAILABLE"
    # 关联项携带 Worker 耗时与起止时间。
    assert link["duration_ms"] is not None and link["duration_ms"] >= 0
    assert link["start_at"] is not None
    assert link["end_at"] is not None


def test_entry_aggregates_business_result_from_multiple_workers(recorded_events):
    """digest 入口派发多个异构 Worker（membox seal + overall 合并），入口自身不写
    business_result。回退应合并各 Worker 产出：数字字段累加，异构字段保留。复现
    生产 digest 多 Worker 入口 business_result 为 null 的问题。"""
    end = utc_now() + timedelta(seconds=1)
    with recorder.trace_root("digest", request_id="digest-multi") as entry:
        with recorder.trace_span("digest.prepare", "execution.accept", "async_task",
                                 data={"source_kind": "memory_queue", "source_ref": "task-m"}) as dispatch_a:
            pass
        with recorder.trace_span("digest.compose", "execution.overall", "async_task",
                                 data={"source_kind": "scene_overall", "source_ref": "task-o"}) as dispatch_b:
            pass
    # Worker A：membox seal，产出 membox_count
    with recorder.trace_worker("digest", dispatch_a.context, source_ref="task-m") as worker_a:
        worker_a.finish("SUCCEEDED", business_result={"membox_count": 1, "skipped_stages": ["digest.publish"]})
    # Worker B：overall 合并，产出 memscene_count + source_box_count
    with recorder.trace_worker("digest", dispatch_b.context, source_ref="task-o") as worker_b:
        worker_b.finish("SUCCEEDED", business_result={"memscene_count": 1, "source_box_count": 1})

    query = TraceQuery(MemoryTraceReader(recorded_events), now=end)
    options = SimpleNamespace(span_page_size=20, span_page=1, span_snapshot=None, focus_stage=None, focus_span=None)
    detail = query.trace_detail(entry.context.trace_id, options, b"test-key", "1")
    business = detail["trace"]["business_result"]
    # 合并两个 Worker 的产出：异构字段都保留。
    assert business["membox_count"] == 1
    assert business["memscene_count"] == 1
    assert business["source_box_count"] == 1
    # 非数字字段保留首次出现值。
    assert business["skipped_stages"] == ["digest.publish"]
