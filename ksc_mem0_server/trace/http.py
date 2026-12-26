"""Record authenticated business requests up to the final ASGI response frame."""

import asyncio
import hmac
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone

from starlette.datastructures import Headers, MutableHeaders

from ..auth import hash_key
from ..token_metrics.context import new_request_id, normalize_request_id
from .recorder import (
    async_trace_root, finish_async_handles, finish_root_when_sources_complete, start_async_step,
)


# 业务 Trace 使用网关注入的专用请求头，Token 明细沿用自己的入口上下文。
TRACE_REQUEST_ID_HEADER = "X-KSC-REQUEST-ID"


@dataclass
class EntryState:
    operation: str
    deferred: bool = False
    failed: bool = False
    returned_count: int | None = None
    recall_channels: list[dict] = field(default_factory=list)
    admission_span_id: str | None = None
    accepted_at: str | None = None
    business_result: dict = field(default_factory=dict)


_entry: ContextVar[EntryState | None] = ContextVar("trace_http_entry", default=None)
_memory_id = re.compile(r"(?:/v1)?/memories/[^/]+")
_shared_memory = re.compile(r"/v1/shared-spaces/[^/]+/memories(?:/[^/]+)?")
_digest = re.compile(r"/v1/digests/[^/]+/[^/]+/([^/]+)")



async def close_rejected_stages(state, status_code):
    """记录请求失败后明确未执行的阶段。

    Args:
        state: 当前请求的采集及派发状态。
        status_code: 已观察到的 HTTP 状态码。

    Returns:
        无，提交拒绝原因或后续阶段的跳过事件。
    """
    if state.deferred:
        return
    from .catalog import stages_for
    from .business import stage_skip_reason
    from .recorder import async_trace_stage, seen_stage_keys

    stages = [item["stage_key"] for item in stages_for(state.operation)]
    observed = seen_stage_keys()
    started = observed - {"search.respond"}
    for index, key in enumerate(stages):
        if key in observed:
            continue
        async with async_trace_stage(key) as stage:
            if not started and index == 0:
                stage.finish("FAILED", error={"code": "REQUEST_REJECTED", "http_status": status_code})
            else:
                stage.finish("SKIPPED", business_result={"reason": stage_skip_reason("PREVIOUS_STEP_FAILED")})


def defer_entry(span_id: str | None, *, operation: str | None = None) -> None:
    """登记入口的异步受理状态并保存首次受理时间。

    Args:
        span_id: 派发来源的 Span ID，可为 None。
        operation: 可选操作限制，用于匹配当前入口。

    Returns:
        无，更新请求上下文中的 EntryState。
    """
    state = _entry.get()
    if state is not None and (operation is None or state.operation == operation):
        state.deferred = True
        # 保留首次受理时间和对应 Span，后续登记的子任务共用该入口。
        if state.accepted_at is None:
            state.admission_span_id = span_id
            state.accepted_at = datetime.now(timezone.utc).isoformat()


def fail_entry() -> None:
    """标记当前入口已观察到业务失败。

    Returns:
        无，当前请求有采集状态时更新失败标记。
    """
    state = _entry.get()
    if state is not None:
        state.failed = True


def set_search_result(result) -> None:
    """从最终业务结果提取实际返回数量。

    Args:
        result: 结果列表或以 results 容纳列表的业务响应字典。

    Returns:
        无，列表结果的长度写入请求状态。
    """
    state = _entry.get()
    if state is not None:
        rows = result.get("results") if isinstance(result, dict) else result
        if isinstance(rows, list):
            state.returned_count = len(rows)


def set_business_result(**fields) -> None:
    """归并本次请求已经得到的业务结果字段。

    Args:
        **fields: 待加入或更新的结构化业务结果。

    Returns:
        无，字段写入当前请求的采集状态。
    """
    state = _entry.get()
    if state is not None:
        state.business_result.update(fields)


def record_recall(channel: str, status: str, candidate_count: int | None, span_id: str | None) -> None:
    """把实际执行的召回通道结果加入当前请求。

    Args:
        channel: 向量或关键词等召回通道名。
        status: 通道 Span 的执行状态。
        candidate_count: 通道返回的候选数，未知时为 None。
        span_id: 对应通道 Span ID，可为空。

    Returns:
        无，已跳过的通道由其自身 Span 回显。
    """
    state = _entry.get()
    if state is not None and status != "SKIPPED":
        state.recall_channels.append({
            "channel": channel, "status": status, "candidate_count": candidate_count, "span_id": span_id,
        })


def search_result(state: EntryState, mode: str) -> dict:
    """根据各通道证据组装入口检索结果。

    Args:
        state: 包含实际通道回执和返回数量的请求采集状态。
        mode: semantic、list 或 get 等检索模式。

    Returns:
        包含通道状态、召回证据、候选数、返回数和空召回状态的字典。
    """
    channels = state.recall_channels
    # 各通道均有确认结果时计算候选合计和空召回，其余情况保留可核实的分项。
    counts = [item["candidate_count"] for item in channels if item["status"] == "SUCCEEDED"]
    known_count = sum(counts) if counts else None
    complete = bool(channels) and len(counts) == len(channels)
    evidence = "not_applicable" if mode != "semantic" else (
        "verified" if complete else "partial" if counts else "unknown"
    )
    return {
        **state.business_result,
        "operation": "search",
        "search_kind": mode,
        "returned_count": state.returned_count,
        "candidate_count": state.business_result.get("candidate_count", known_count) if complete else None,
        "known_candidate_count": known_count,
        "channels": channels,
        "recall_evidence": evidence,
        "empty_recall": state.returned_count == 0 if complete and state.returned_count is not None else None,
    }


def _operation(method: str, path: str) -> tuple[str, str] | None:
    """把业务接口的方法和路径映射为 Trace 操作。

    Args:
        method: 请求使用的 HTTP 方法。
        path: ASGI 请求路径，可带结尾斜杠。

    Returns:
        二元组 (操作类别, 执行或检索模式)，其他路径返回 None。
    """
    path = path.rstrip("/")
    if method == "POST":
        if path in {"/memories", "/v1/memories", "/v3/memories/add"}:
            return ("add", "async" if path == "/v3/memories/add" else "sync")
        if path in {"/search", "/v2/memories/search", "/v3/memories/search", "/v1/shared-spaces/memories/search"}:
            return "search", "semantic"
        if path in {"/v2/memories", "/v3/memories", "/v1/shared-spaces/memories", "/v1/summary/list", "/v1/profile/list"}:
            return "search", "list"
        if path in {"/v1/profile/trigger", "/v1/summary/trigger"}:
            return path.split("/")[2], "async"
        if _digest.fullmatch(path) and path.endswith(("/generate", "/trigger")):
            return "digest", "async"
        if _shared_memory.fullmatch(path) and path.endswith("/search"):
            return "search", "semantic"
    if method == "GET" and re.fullmatch(r"/v1/shared-spaces/[^/]+/memories", path):
        return "search", "list"
    if method == "GET" and (_memory_id.fullmatch(path) or _shared_memory.fullmatch(path)):
        return "search", "get"
    if method == "PUT" and (_memory_id.fullmatch(path) or _shared_memory.fullmatch(path) or (
        _digest.fullmatch(path) and path.endswith("/modify")
    )):
        return "update", "sync"
    if method == "DELETE" and (_memory_id.fullmatch(path) or _shared_memory.fullmatch(path) or
                               _digest.fullmatch(path) or path == "/v1/memories"):
        return "delete", "sync"
    return None


def _authenticated(headers: Headers) -> bool:
    """检查业务请求携带的现有产品凭据。

    Args:
        headers: ASGI 请求头视图。

    Returns:
        请求具备可接受的产品凭据时为 True。
    """
    authorization = headers.get("authorization")
    if authorization:
        parts = authorization.split()
        if len(parts) != 2 or parts[0] not in {"Token", "Bearer"}:
            return False
        key = parts[1]
    else:
        key = headers.get("x-api-key")
    import os

    admin_hash = os.getenv("ADMIN_API_KEY")
    return bool(key and admin_hash and hmac.compare_digest(hash_key(key), admin_hash))


class TraceHTTPMiddleware:
    def __init__(self, app):
        """保存被包装的业务 ASGI 应用。

        Args:
            app: 后续处理实际业务请求的 ASGI 应用。

        Returns:
            无。
        """
        self.app = app

    async def __call__(self, scope, receive, send):
        """为符合采集条件的业务请求建立入口 Trace 并结算响应。

        Args:
            scope: 请求范围，提供协议、方法、路由和头。
            receive: 下游读取请求消息的异步函数。
            send: 发送响应帧的异步函数。

        Returns:
            无，响应由下游应用经 ASGI 发送。
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        route = _operation(scope["method"], scope["path"])
        headers = Headers(scope=scope)
        if route is None or not _authenticated(headers):
            await self.app(scope, receive, send)
            return

        operation, mode = route
        request_id = normalize_request_id(headers.get(TRACE_REQUEST_ID_HEADER)) or new_request_id("http")
        data = {"execution_mode": mode if mode in {"sync", "async"} else "sync"}
        if operation == "search":
            data["search_kind"] = mode
        state = EntryState(operation)
        token = _entry.set(state)
        started = time.monotonic()
        status_code = None
        latency = None
        deferred_context = None
        try:
            async with async_trace_root(operation, request_id, data=data) as root:
                response_step = ()

                async def traced_send(message):
                    """转发 ASGI 响应帧并记录状态及末帧发送耗时。

                    Args:
                        message: ASGI 响应消息，包含状态头或响应体帧。

                    Returns:
                        无，每帧交给外层发送函数。
                    """
                    nonlocal status_code, latency, response_step
                    if message["type"] == "http.response.start":
                        if operation == "search":
                            response_step = await start_async_step("search.respond", "search.serialize_send")
                        MutableHeaders(scope=message)[TRACE_REQUEST_ID_HEADER] = request_id
                        await send(message)
                        status_code = message["status"]
                        return

                    is_final_body = message["type"] == "http.response.body" and not message.get("more_body")
                    await send(message)
                    # 最后一帧发出后结算 HTTP 耗时，流式回包也归入同一次请求。
                    if is_final_body:
                        latency = int((time.monotonic() - started) * 1000)
                        if response_step:
                            if status_code is None or status_code >= 400:
                                for handle in response_step:
                                    handle.finish("FAILED")
                            await finish_async_handles(*reversed(response_step))
                            response_step = ()

                try:
                    await self.app(scope, receive, traced_send)
                except BaseException:
                    await close_rejected_stages(state, status_code or 500)
                    raise
                finally:
                    if response_step:
                        for handle in response_step:
                            handle.finish("FAILED")
                        await finish_async_handles(*reversed(response_step))
                response_sent = latency is not None
                if latency is None:
                    latency = int((time.monotonic() - started) * 1000)
                response = {"http_status": status_code, "request_latency_ms": latency, "response_sent": response_sent}
                if state.deferred:
                    response.update(execution_mode="async", admission={
                        "status": "ACCEPTED", "trigger_source": "manual",
                        "accepted_at": state.accepted_at, "span_id": state.admission_span_id,
                        "http_status": status_code, "request_latency_ms": latency,
                    })
                root.record("HTTP_OBSERVED", **response)
                business_result = search_result(state, mode) if operation == "search" else state.business_result
                evidence = business_result.get("recall_evidence")
                # 已受理的异步入口保持处理中，后续由来源 Span 的持久结果结算。
                if state.deferred and response_sent and status_code is not None and status_code < 400:
                    root.defer()
                    deferred_context = root.context
                elif (state.failed or (state.recall_channels and evidence == "unknown")
                      or not response_sent or status_code is None or status_code >= 400):
                    if operation == "search":
                        business_result["empty_recall"] = None
                    await close_rejected_stages(state, status_code)
                    root.finish("FAILED", failure_category="business_error", business_result=business_result)
                elif not root.confirmed and mode == "async":
                    root.defer()
                elif business_result:
                    root.finish(business_result=business_result, degraded=evidence == "partial")
            if deferred_context is not None:
                await asyncio.to_thread(finish_root_when_sources_complete, deferred_context)
        finally:
            _entry.reset(token)
