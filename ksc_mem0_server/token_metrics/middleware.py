"""Token 计量的 HTTP 入口中间件。

职责:
1. 从网关注入的 header 取 requestId(校验后使用,缺失则服务端生成),写入上下文;
2. 把服务端实际使用的 requestId 回写响应头,便于网关/前端排查;
3. access 指标:按路由标签记录调用次数/时延/失败率到 per-product AccessMetricsBuffer。

feat 分支无 Prometheus,traffic_source 直接从 header 取原始值(空串兜底)。
"""

import logging
import re
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .context import (
    api_key_fingerprint,
    api_key_scope,
    new_request_id,
    normalize_request_id,
    normalize_traffic_agent_id,
    request_scope,
    traffic_agent_scope,
    traffic_scope,
)

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-Id"
_TRAFFIC_SOURCE_HEADER = "X-Traffic-Source"
_TRAFFIC_AGENT_ID_HEADER = "X-KSC-AgentId"

# 业务路由 → function 标签(access 指标按 operation 分维度)。对齐 feat 路由路径。
_BUSINESS_ROUTE_PATTERNS = [
    (re.compile(r"^/memories/?$"), "POST", "addMemory"),
    (re.compile(r"^/search/?$"), "POST", "searchMemory"),
    (re.compile(r"^/memories/?$"), "GET", "getMemories"),
    (re.compile(r"^/memories/[^/]+/?$"), "GET", "getMemory"),
    (re.compile(r"^/memories/[^/]+/history/?$"), "GET", "getMemoryHistory"),
    (re.compile(r"^/memories/[^/]+/?$"), "PUT", "updateMemory"),
    (re.compile(r"^/memories/[^/]+/?$"), "DELETE", "deleteMemory"),
    (re.compile(r"^/memories/?$"), "DELETE", "deleteMemory"),
    (re.compile(r"^/v1/profile/search/?$"), "POST", "searchProfile"),
    (re.compile(r"^/v1/profile/?$"), "GET", "listProfile"),
    (re.compile(r"^/v1/summary/search/?$"), "POST", "searchSummary"),
    (re.compile(r"^/v1/summary/?$"), "GET", "listSummary"),
]


def _match_route(method: str, path: str):
    for pattern, req_method, label in _BUSINESS_ROUTE_PATTERNS:
        if method == req_method and pattern.match(path):
            return label
    return None


def _normalize_traffic_source(raw):
    if not raw:
        return ""
    return str(raw).strip()


def _extract_raw_key(request: Request) -> str:
    raw = request.headers.get("X-API-Key") or ""
    if not raw:
        authorization = request.headers.get("Authorization") or ""
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
            raw = parts[1]
    raw = raw.strip()
    if not raw:
        return ""
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw


class TokenMetricsContextMiddleware(BaseHTTPMiddleware):
    """把 requestId/API Key 指纹/traffic_source 注入请求上下文 + access 指标记录。"""

    async def dispatch(self, request: Request, call_next) -> Response:
        raw_request_id = request.headers.get(REQUEST_ID_HEADER)
        request_id = normalize_request_id(raw_request_id) or new_request_id("http")
        fingerprint = api_key_fingerprint(_extract_raw_key(request))
        traffic_source = _normalize_traffic_source(request.headers.get(_TRAFFIC_SOURCE_HEADER))
        traffic_agent_id = normalize_traffic_agent_id(request.headers.get(_TRAFFIC_AGENT_ID_HEADER))

        start = time.time()
        status_code = 500
        with (
            request_scope(request_id),
            api_key_scope(fingerprint),
            traffic_scope(traffic_source),
            traffic_agent_scope(traffic_agent_id),
        ):
            try:
                response = await call_next(request)
                status_code = response.status_code
            except Exception:
                self._record_access(request, traffic_source, start, status_code, traffic_agent_id)
                raise
            response.headers.setdefault(REQUEST_ID_HEADER, request_id)
        # access 指标:路由到 per-product buffer(get_runtime 已设 request.state.product_runtime)
        self._record_access(request, traffic_source, start, status_code, traffic_agent_id)
        return response

    @staticmethod
    def _record_access(
        request: Request, traffic_source: str, start: float, status_code: int, traffic_agent_id: str = ""
    ) -> None:
        try:
            runtime = getattr(request.state, "product_runtime", None)
            if runtime is None or getattr(runtime, "access_metrics_buffer", None) is None:
                return
            function_label = _match_route(request.method, request.url.path)
            if function_label is None:
                return
            duration = (time.time() - start) * 1000
            runtime.access_metrics_buffer.record(
                function_label, traffic_source, duration, status_code, traffic_agent_id=traffic_agent_id
            )
        except Exception:
            logger.debug("access metrics record failed", exc_info=True)
