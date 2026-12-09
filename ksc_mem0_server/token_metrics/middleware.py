"""Token 计量的 HTTP 入口中间件。

职责（《设计方案》3.2）：

1. 从网关注入的 header 取 requestId（校验后使用，缺失则服务端生成），写入上下文；
2. 把服务端实际使用的 requestId 回写响应头，便于网关/前端排查。

requestId 只在此处读取一次；后续调用链通过 contextvars 继承，出网点不再读 header。

**流量来源**：线上按实例 / 数据库（`PRODUCT_ID`）隔离，评测与客户流量不会落在同一个
命名空间，因此 token 计量本体的采集开关不读 `X-Traffic-Source`。但该请求头需透传进
明细表（`token_usage_{pid}` 的 `traffic_source` 列），供 monitor_metrics 按 agentkit
过滤 token 用量，故在此归一化后注入 `traffic_scope`。

feat 分支无 `mem0_server.metrics` 模块，traffic_source 直接从 header 取原始值
（空串兜底），不再做 Prometheus label 归一化。
"""

import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .context import (
    api_key_fingerprint,
    api_key_scope,
    new_request_id,
    normalize_request_id,
    request_scope,
    traffic_scope,
)

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-Id"
_TRAFFIC_SOURCE_HEADER = "X-Traffic-Source"


def _normalize_traffic_source(raw):
    """feat 分支无 metrics 模块，直接取 header 原始值并 strip。

    线上若有独立 metrics 归一化需求，可在此接入；当前空串兜底。
    """
    if not raw:
        return ""
    return str(raw).strip()


def _extract_raw_key(request: Request) -> str:
    """从 Authorization / X-API-Key 提取原始 Key（网关格式取冒号后的部分）。

    只用于计算指纹，不参与鉴权；解析失败返回空串。
    feat 分支 header 名对齐 auth.py，使用 X-API-Key。
    """
    raw = request.headers.get("X-API-Key") or ""
    if not raw:
        authorization = request.headers.get("Authorization") or ""
        parts = authorization.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
            raw = parts[1]
    raw = raw.strip()
    if not raw:
        return ""
    # 网关格式 {account_id}.{product_id}:{original_api_key}
    if ":" in raw:
        raw = raw.split(":", 1)[1]
    return raw


class TokenMetricsContextMiddleware(BaseHTTPMiddleware):
    """把 requestId 与 API Key 指纹注入请求上下文。"""

    async def dispatch(self, request: Request, call_next) -> Response:
        raw_request_id = request.headers.get(REQUEST_ID_HEADER)
        request_id = normalize_request_id(raw_request_id) or new_request_id("http")
        fingerprint = api_key_fingerprint(_extract_raw_key(request))
        traffic_source = _normalize_traffic_source(request.headers.get(_TRAFFIC_SOURCE_HEADER))

        with request_scope(request_id), api_key_scope(fingerprint), traffic_scope(traffic_source):
            response = await call_next(request)

        # 便于网关/前端排查：把服务端实际使用的 requestId 回写，客户端无需猜测。
        response.headers.setdefault(REQUEST_ID_HEADER, request_id)
        return response
