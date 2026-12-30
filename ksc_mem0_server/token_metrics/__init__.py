"""Token 计量与监控。

按业务过程归因的模型用量采集、存储与查询。接口契约见 `docs/token_metrics_api.md`。

模块职责：
- `enums`    受控标签枚举（usage_tag / operation_name / call_kind / token_source）
- `context`  标签与 request_id 的上下文传播
- `records`  从模型响应推导用量事件
- `bus`      进程内事件总线
- `writer`   有界队列 + 批量写库的后台 worker
- `store`    MySQL 明细表与预聚合表
- `rollup`   30 秒预聚合的后台重算
"""

from .bus import publish, register, unregister
from .context import (
    api_key_fingerprint,
    api_key_scope,
    attempt,
    collect_scope,
    current_agent_id,
    current_api_key_fp,
    current_attempt,
    current_operation_name,
    current_product_id,
    current_request_id,
    current_run_id,
    current_strategy_id,
    current_traffic_agent_id,
    current_traffic_source,
    current_usage_tag,
    current_user_id,
    entity_scope,
    is_collect_enabled,
    new_request_id,
    normalize_entity_id,
    normalize_request_id,
    normalize_traffic_agent_id,
    operation,
    product_scope,
    request_scope,
    strategy_scope,
    traffic_agent_scope,
    traffic_scope,
    usage_scope,
)
from .enums import CallKind, OperationName, TokenSource, UsageTag
from .records import (
    TokenUsageEvent,
    build_chat_event,
    build_embedding_event,
    build_error_event,
    build_rerank_event,
    classify_error_type,
)

__all__ = [
    "CallKind",
    "OperationName",
    "TokenSource",
    "TokenUsageEvent",
    "UsageTag",
    "api_key_fingerprint",
    "api_key_scope",
    "attempt",
    "build_chat_event",
    "build_embedding_event",
    "build_error_event",
    "build_rerank_event",
    "classify_error_type",
    "collect_scope",
    "current_agent_id",
    "current_api_key_fp",
    "current_attempt",
    "current_operation_name",
    "current_request_id",
    "current_product_id",
    "current_run_id",
    "current_strategy_id",
    "current_traffic_agent_id",
    "current_traffic_source",
    "current_usage_tag",
    "current_user_id",
    "entity_scope",
    "is_collect_enabled",
    "new_request_id",
    "normalize_entity_id",
    "normalize_request_id",
    "normalize_traffic_agent_id",
    "operation",
    "product_scope",
    "publish",
    "register",
    "request_scope",
    "strategy_scope",
    "traffic_agent_scope",
    "traffic_scope",
    "unregister",
    "usage_scope",
]
