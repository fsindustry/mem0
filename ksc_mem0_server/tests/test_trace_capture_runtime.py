import asyncio
from concurrent.futures import Future
from contextlib import suppress
from datetime import datetime
from threading import Barrier, Event, Thread, get_ident
from types import SimpleNamespace

from psycopg.errors import OperationalError

from ksc_mem0_server.trace import http, recorder, runtime as trace_runtime
from ksc_mem0_server.trace.runtime import TraceRuntime


def test_writer_combines_concurrent_trace_submissions():
    commits = []
    runtime = TraceRuntime(None, "fixture-product")
    runtime.store = SimpleNamespace(append=lambda *batch: commits.append(list(batch)))
    runtime.writer = Thread(target=runtime.run_writer, daemon=True)
    results = [runtime.submit_events([index]) for index in range(8)]
    runtime.writer.start()
    try:
        for result in results:
            result.result(timeout=2)
    finally:
        runtime.stop.set()
        runtime.writer.join(timeout=2)

    assert commits == [list(range(8))]


def test_terminal_retries_survive_runtime_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACE_RETRY_DIR", str(tmp_path))
    product_id = "fixture-product"
    first = TraceRuntime(None, product_id)
    context = recorder.TraceContext(product_id, "request", "trace", "root", "span", "root", "add", "SPAN")
    at = datetime(2026, 11, 21, 1, 2, 3, 456789)
    event = recorder._event(context, "SUCCEEDED", {"duration_ms": 234, "attributes": ["checkpoint"]}, occurred_at=at)
    def briefly_unavailable(*_):
        raise OperationalError(2006, "fixture reconnect")

    first.store = SimpleNamespace(append=briefly_unavailable)
    first.defer_retry((event,))
    with suppress(OperationalError):
        first.flush_retries()

    restarted = TraceRuntime(None, product_id)
    path, = restarted.retry_spool.pending(100)
    commits = []

    def append(*batch):
        assert path.is_file()
        commits.extend(batch)

    restarted.store = SimpleNamespace(append=append)
    restarted.flush_retries()
    assert commits == [event]
    assert restarted.retry_spool.pending(100) == []


def test_shutdown_saves_retry_batches_that_are_still_in_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("TRACE_RETRY_DIR", str(tmp_path))
    runtime = TraceRuntime(None, "fixture-product")
    context = recorder.TraceContext("fixture-product", "request", "trace", "root", "root", None, "add")
    event = recorder._event(context, "SUCCEEDED", {"duration_ms": 34})
    runtime.defer_retry((event,))
    monkeypatch.setattr(trace_runtime, "_runtime", runtime)

    trace_runtime.stop_trace_runtime()

    restarted = TraceRuntime(None, "fixture-product")
    queued, = restarted.retry_spool.pending(100)
    assert restarted.retry_spool.read(queued) == (event,)


def test_projector_processes_independent_shards_concurrently():
    runtime = TraceRuntime(None, "fixture-product")
    concurrent = Barrier(2)
    processed = []
    shards = [0, 4, 15]

    def process_batch(shard):
        if shard in shards[:2]:
            concurrent.wait(timeout=2)
        processed.append(shard)
        if len(processed) == len(shards):
            runtime.stop.set()
        return 1

    runtime.store = SimpleNamespace(
        pending_shards=lambda: [shard for shard in shards if shard not in processed],
        process_batch=process_batch,
        expire_due=lambda _grace: None,
        purge_expired=lambda: 0,
    )
    runtime.run()
    assert sorted(processed) == shards


def test_http_waits_for_worker_commit_and_records_final_send_latency(monkeypatch):
    writing = Event()
    release = Event()
    events = []
    thread_ids = []

    def append(*batch):
        writing.set()
        assert release.wait(2)
        thread_ids.append(get_ident())
        events.extend(batch)

    runtime = TraceRuntime(None, "fixture-product")
    runtime.store = SimpleNamespace(product_id="fixture-product", append=append)
    runtime.writer = Thread(target=runtime.run_writer, daemon=True)
    runtime.writer.start()
    stamp = iter((1.0, 2.0))
    monkeypatch.setattr(http, "time", SimpleNamespace(monotonic=lambda: next(stamp)))
    # feat 的 _authenticated 用 ADMIN_API_KEY 环境变量比对 hash_key(Token);置为 fixture-key 的哈希以放行。
    from ksc_mem0_server.auth import hash_key

    monkeypatch.setenv("ADMIN_API_KEY", hash_key("fixture-key"))
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)

    async def exercise():
        responses = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            responses.append(message)

        async def app(scope, receive, send):
            assert events[0]["event_type"] == "STARTED"
            root = recorder.current_trace()
            async with recorder.async_trace_step("add.accept", "admit"):
                assert recorder.current_trace().trace_id == root.trace_id
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        scope = {"type": "http", "method": "POST", "path": "/v1/memories/",
                 "headers": [(b"authorization", b"Token fixture-key")]}
        task = asyncio.create_task(http.TraceHTTPMiddleware(app)(scope, receive, send))
        assert await asyncio.to_thread(writing.wait, 1)
        assert not responses
        release.set()
        await task
        assert responses[-1]["body"] == b"ok"
        assert len(set(thread_ids)) == 1 and thread_ids[0] != get_ident()

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        runtime.stop.set()
        runtime.writer.join(timeout=2)

    observed = next(item for item in events if item["event_type"] == "HTTP_OBSERVED")
    assert observed["data_json"]["request_latency_ms"] == 1000
    assert sum(item["event_type"] == "STARTED" for item in events) == 3


def test_stage_closes_after_related_spans_across_thread_boundary(monkeypatch):
    events = []

    def submit(batch):
        events.extend(batch)
        future = Future()
        future.set_result(None)
        return future

    runtime = SimpleNamespace(
        store=SimpleNamespace(product_id="fixture-product"),
        expected_seconds=lambda _: 30,
        append_events=events.extend,
        submit_events=submit,
    )
    monkeypatch.setattr(recorder, "_runtime", lambda: runtime)

    def prepare(stage):
        with recorder.trace_stage("search.prepare") as nested:
            assert nested is stage
            with recorder.trace_step("search.prepare", "search.embed", completes_stage=True) as (shared, _):
                assert shared is stage
                shared.finish(business_result={"embedding_count": 1})
        assert recorder.current_trace().node_type == "ROOT"

    async def exercise():
        async with recorder.async_trace_root("search"):
            async with recorder.async_trace_stage("search.prepare") as stage:
                async with recorder.async_trace_step("search.prepare", "search.scope"):
                    pass
                await asyncio.to_thread(prepare, stage)

    asyncio.run(exercise())

    stage_events = [event for event in events if event["node_type"] == "STAGE"]
    assert [event["event_type"] for event in stage_events] == ["STARTED", "SUCCEEDED"]
    assert stage_events[-1]["data_json"]["business_result"] == {"embedding_count": 1}
    spans = [event for event in events if event["node_type"] == "SPAN"]
    assert [event["event_type"] for event in spans] == ["STARTED", "SUCCEEDED", "STARTED", "SUCCEEDED"]
