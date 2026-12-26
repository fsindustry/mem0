"""Authenticated HTTP endpoints for Trace search and activity views."""

from collections.abc import Callable
import logging
import os
import re
from threading import BoundedSemaphore
from time import monotonic, sleep
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool
import psycopg

from ..auth import get_runtime as _require_product_auth
from ..runtime.product import ProductRuntime

from .catalog import catalogue
from .query import QueryError, TraceQuery, window
from .runtime import get_trace_runtime


logger = logging.getLogger(__name__)

TraceId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$", min_length=32, max_length=32)]
SpanId = Annotated[str, Field(pattern=r"^[0-9a-f]{16}$", min_length=16, max_length=16)]
RequestId = Annotated[str, Field(min_length=1, max_length=64)]
StageKey = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")]
Operation = Literal["add", "search", "summary", "profile", "shared", "digest", "update", "delete"]
RootStatus = Literal["PROCESSING", "SUCCEEDED", "FAILED"]
SpanStatus = Literal["WAITING", "PROCESSING", "SUCCEEDED", "FAILED", "SKIPPED"]
SpanType = Literal["internal", "model", "embedding", "retrieval", "storage", "async_task"]

# 每个进程独立限制读库并发。精确定位允许在短预算内等待事件写入查询表。
_QUERY_SLOTS = BoundedSemaphore(max(1, int(os.getenv("TRACE_QUERY_CONCURRENCY", "8"))))
_QUERY_BUDGET_SECONDS = 1.2


def response_headers(request):
    """生成 Trace 查询响应的基础头。

    Args:
        request: 当前 HTTP 请求，用于读取查询请求号。

    Returns:
        包含 Cache-Control 和本次查询 X-Request-ID 的字典。
    """
    request_id = request.headers.get("X-Request-ID", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
        request_id = str(uuid4())
    return {"Cache-Control": "no-store", "X-Request-ID": request_id}


class TraceRoute(APIRoute):
    async def handle(self, scope, receive, send):
        """分发 Trace 路由并统一处理方法不匹配。

        Args:
            scope: ASGI 请求范围，包含请求方法。
            receive: 接收 ASGI 消息的异步函数。
            send: 发送 ASGI 响应消息的异步函数。

        Returns:
            无，通过 ASGI 发送响应。
        """
        if scope["method"] not in self.methods:
            headers = response_headers(Request(scope))
            headers["Allow"] = ", ".join(sorted(self.methods))
            response = self.error(405, "METHOD_NOT_ALLOWED", "Method Not Allowed", headers)
            await response(scope, receive, send)
            return
        await super().handle(scope, receive, send)

    def get_route_handler(self):
        """包装 FastAPI 路由处理器，统一异常响应与请求标识。

        Returns:
            接收 HTTP 请求并返回 Response 的异步处理函数。
        """
        handler = super().get_route_handler()

        async def call(request: Request):
            """执行原路由并把参数、鉴权、查询和连接异常转换成 Trace 响应。

            Args:
                request: 待处理的 HTTP 请求。

            Returns:
                业务响应或带稳定错误码的 JSON 响应。
            """
            headers = response_headers(request)
            request_id = headers["X-Request-ID"]
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                error = exc.errors()[0]
                location = ".".join(map(str, error["loc"]))
                message = "Invalid JSON body" if error["type"] == "json_invalid" else error["msg"]
                response = self.error(422, "VALIDATION_ERROR", f"{location}: {message}", headers)
            except QueryError as exc:
                response = self.error(exc.status, exc.code, str(exc), headers)
            except HTTPException as exc:
                code = {401: "UNAUTHENTICATED", 403: "FORBIDDEN", 405: "METHOD_NOT_ALLOWED"}.get(
                    exc.status_code,
                    "INTERNAL_ERROR",
                )
                response = self.error(exc.status_code, code, str(exc.detail), {**headers, **(exc.headers or {})})
            except (psycopg.OperationalError, TimeoutError):
                logger.warning("Trace query dependency unavailable (request_id=%s)", request_id)
                response = self.error(503, "TRACE_QUERY_UNAVAILABLE", "Trace query temporarily unavailable", headers)
            except Exception:
                logger.exception("Trace query failed (request_id=%s)", request_id)
                response = self.error(500, "INTERNAL_ERROR", "Trace query failed", headers)
            response.headers.update(headers)
            return response

        return call

    @staticmethod
    def error(status, code, detail, headers):
        """构造 Trace 错误响应。

        Args:
            status: HTTP 状态码。
            code: 客户端可判断的稳定错误码。
            detail: 响应体 detail 字段中的错误说明。
            headers: 需保留的查询响应头。

        Returns:
            带 HTTP 状态及 X-Error-Code 的 JSONResponse。429 和 503 带 Retry-After。
        """
        headers = {**headers, "X-Error-Code": code}
        if status in {429, 503}:
            headers["Retry-After"] = "1"
        return JSONResponse(status_code=status, content={"detail": detail}, headers=headers)


async def require_trace_read(runtime: ProductRuntime = Depends(_require_product_auth)):
    """核验产品凭据与查询权限(feat per-product 鉴权)。

    feat 的 get_runtime 已含 X-API-Key 校验 + per-product 权限,此处复用。
    """
    return runtime


router = APIRouter(tags=["Trace"], route_class=TraceRoute, dependencies=[Depends(require_trace_read)])


class QueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TimeWindow(QueryInput):
    time_start: AwareDatetime | None = None
    time_end: AwareDatetime | None = None


class Filters(TimeWindow):
    exact_id: RequestId | None = None
    trace_id: TraceId | None = None
    request_id: RequestId | None = None
    operation: Operation | list[Operation] | None = Field(
        default=None, description="业务操作类型，支持单值或多选。省略、null 或空数组表示全部类型。",
    )
    status: RootStatus | list[RootStatus] | None = Field(
        default=None, description="所属 Trace 的根状态；PROCESSING 匹配全部非终态。支持单值或多选。省略、null 或空数组表示全部状态。",
    )
    only_errors: StrictBool = False


class SpanFilters(Filters):
    span_status: SpanStatus | list[SpanStatus] | None = Field(
        default=None, description="当前 Span 自身的状态，按枚举值精确匹配。与 status 同传时取交集。",
    )
    span_type: SpanType | list[SpanType] | None = None


class ScopeContext(QueryInput):
    focus_stage: StageKey


class ListOptions(QueryInput):
    sort_by: Literal["start_at", "duration_ms", "total_tokens"] = "start_at"
    sort_order: Literal["asc", "desc"] = "desc"


class TraceListInput(ListOptions):
    filters: Filters = Field(default_factory=Filters)
    scope_context: ScopeContext | None = None


class SpanListInput(ListOptions):
    filters: SpanFilters = Field(default_factory=SpanFilters)


class PageOptions(TimeWindow):
    page: Annotated[int, Field(ge=1)] = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 20


class OverviewInput(TimeWindow):
    operation: Operation | None = None


class DetailOptions(QueryInput):
    focus_stage: StageKey | None = None
    focus_span: SpanId | None = None
    span_page: Annotated[int, Field(ge=1)] = 1
    span_page_size: Annotated[int, Field(ge=1, le=100)] = 20
    span_snapshot: Annotated[str, Field(min_length=1, max_length=2048)] | None = None


class SpanLocation(QueryInput):
    trace_id: TraceId


def validate_id(value, label):
    """校验可选节点 ID，拒绝全零值。

    Args:
        value: 待验 ID，None 表示字段缺省。
        label: 错误响应使用的字段路径。

    Returns:
        无。全零值触发 422。
    """
    if value and not value.strip("0"):
        raise QueryError(422, "VALIDATION_ERROR", f"{label}: zero IDs are invalid")


def validate_window(body, page):
    """核对翻页窗口的完整性及其与请求体的兼容性。

    Args:
        body: 携带可选时间窗口的请求体。
        page: 查询字符串中的分页选项。

    Returns:
        无。窗口参数缺项或冲突时抛出 400。
    """
    if (page.time_start is None) != (page.time_end is None):
        raise QueryError(400, "INVALID_ARGUMENT", "Both pagination time parameters are required")
    if page.time_start is not None and body.time_start is not None:
        if (page.time_start, page.time_end) != (body.time_start, body.time_end):
            raise QueryError(400, "INVALID_ARGUMENT", "Pagination time window conflicts with requested time window")


def read(action: Callable, *, retry_pending=False):
    """通过并发额度和一致性快照执行一次查询。

    Args:
        action: 接收 TraceQuery 和运行时对象的查询回调。
        retry_pending: 是否在短预算内重新读取待整理数据。

    Returns:
        查询回调的结果。服务不可用或达到并发上限时抛出相应 QueryError。
    """
    runtime = get_trace_runtime()
    if runtime is None or runtime.store is None:
        raise QueryError(503, "TRACE_QUERY_UNAVAILABLE", "Trace read storage is temporarily unavailable")
    if not _QUERY_SLOTS.acquire(blocking=False):
        raise QueryError(429, "QUERY_RATE_LIMITED", "Too many concurrent Trace requests")
    try:
        deadline = monotonic() + _QUERY_BUDGET_SECONDS
        while True:
            try:
                with runtime.store.read_snapshot() as snapshot:
                    return action(TraceQuery(snapshot), runtime)
            except QueryError as exc:
                # 每轮重试开启新的读快照，使已整理的事件可以被下一轮读取。
                wait = min(0.1, deadline - monotonic())
                if not retry_pending or exc.code != "TRACE_QUERY_UNAVAILABLE" or wait <= 0:
                    raise
                sleep(wait)
    finally:
        _QUERY_SLOTS.release()


@router.get("/v1/traces/types/")
def types(request: Request):
    """返回 Trace 操作、阶段和筛选项目录。

    Args:
        request: 当前 HTTP 请求，用于校验查询字符串。

    Returns:
        供客户端配置查询选项的目录字典。
    """
    if request.query_params:
        raise QueryError(400, "INVALID_ARGUMENT", "This endpoint does not accept query parameters")
    return catalogue()


def list_response(body, options, spans):
    """校验列表请求并按标准窗口执行 Trace 或 Span 查询。

    Args:
        body: 筛选、排序及可选阶段范围。
        options: 页号、页大小和翻页携带的时间边界。
        spans: 为真时查询 Span，否则查询 Trace 入口。

    Returns:
        包含结果、计数及翻页信息的列表响应字典。
    """
    validate_id(body.filters.trace_id, "body.filters.trace_id")
    validate_window(body.filters, options)
    if body.filters.exact_id and (body.filters.trace_id or body.filters.request_id):
        raise QueryError(400, "TRACE_FILTER_CONFLICT", "exact_id conflicts with trace_id or request_id")

    def response(query, _runtime):
        """按当前读快照确定时间窗口并读取列表页。

        Args:
            query: 当前快照的查询对象。
            _runtime: 读回调签名传入的 Trace 运行时。

        Returns:
            指定列表页的响应字典。
        """
        start, end = window(
            body.filters.time_start, body.filters.time_end, query.now, options.time_start, options.time_end
        )
        return query.lists(body, start, end, options.page, options.page_size, spans=spans)

    f = body.filters
    return read(response, retry_pending=bool(f.trace_id or f.request_id or f.exact_id))


@router.post("/v1/traces/")
def list_traces(body: TraceListInput, options: Annotated[PageOptions, Query()]):
    """提供 Trace 入口列表及定位指定 Worker 的精确查找。

    Args:
        body: Trace 筛选、排序和可选阶段范围。
        options: 分页和已锁定的窗口选项。

    Returns:
        Trace 列表及对应分页信息。
    """
    return list_response(body, options, False)


@router.post("/v1/spans/")
def list_spans(body: SpanListInput, options: Annotated[PageOptions, Query()]):
    """按条件列出 Trace 中的真实 Span。

    Args:
        body: Trace 与 Span 筛选和排序选项。
        options: 分页和已锁定的窗口选项。

    Returns:
        Span 列表、分页及需要的祖先节点引用。
    """
    return list_response(body, options, True)


@router.post("/v1/traces/overview/")
def overview(body: OverviewInput, request: Request):
    """返回指定时间窗口的 Trace 汇总。

    Args:
        body: 统计窗口和可选操作类型。
        request: 当前请求，用于校验查询字符串。

    Returns:
        包含计数、比例及耗时统计的字典。
    """
    if request.query_params:
        raise QueryError(400, "INVALID_ARGUMENT", "This endpoint does not accept query parameters")

    def response(query, _runtime):
        """在同一读快照中计算入口与阶段统计。

        Args:
            query: 当前快照的查询对象。
            _runtime: 读回调签名传入的 Trace 运行时。

        Returns:
            窗口内的 Trace 汇总字典。
        """
        start, end = window(body.time_start, body.time_end, query.now)
        minimum = max(1, int(os.getenv("TRACE_MIN_DURATION_SAMPLES", "20")))
        return query.overview(start, end, body.operation, minimum)

    return read(response)


@router.get("/v1/traces/{trace_id}/")
def trace_detail(
    trace_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")],
    options: Annotated[DetailOptions, Query()],
):
    """读取 Trace 链路、节点详情与定位信息。

    Args:
        trace_id: 目标 Trace ID。
        options: 焦点、Span 分页与可选快照令牌。

    Returns:
        包含入口、阶段、Worker 关联及当前 Span 页的详情字典。
    """
    validate_id(trace_id, "path.trace_id")
    validate_id(options.focus_span, "query.focus_span")
    # 精确定位使用新快照，翻页请求沿用令牌固定的 Span 集合。
    if options.span_snapshot and options.focus_span:
        raise QueryError(422, "VALIDATION_ERROR", "span_snapshot and focus_span are mutually exclusive")

    def response(query, runtime):
        """使用签名密钥和存储世代读取详情与分页快照。

        Args:
            query: 当前读快照的查询对象。
            runtime: 提供签名密钥及存储世代的 Trace 运行时。

        Returns:
            当前 Trace 的详情字典。
        """
        return query.trace_detail(trace_id, options, runtime.signing_key, runtime.store.generation)

    return read(response, retry_pending=True)


@router.get("/v1/spans/{span_id}/")
def span_detail(
    span_id: Annotated[str, Path(pattern=r"^[0-9a-f]{16}$")],
    location: Annotated[SpanLocation, Query()],
):
    """读取指定 Trace 内的 Span 详情。

    Args:
        span_id: 目标 Span ID。
        location: 携带所属 Trace ID 的定位参数。

    Returns:
        Span 属性及其在完整链路中的定位信息。
    """
    validate_id(span_id, "path.span_id")
    validate_id(location.trace_id, "query.trace_id")
    return read(lambda query, _: query.span_detail(location.trace_id, span_id), retry_pending=True)
