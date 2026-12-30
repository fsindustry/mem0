"""Token 计量的上下文传播。

标签（usage_tag / operation_name）在业务行为的**叶子函数**就近设置，不依赖
跨线程继承——某处漏传时标签会退化为 `unset`（可见、可修），比"安静地用错标签"好。

只有 `request_id`（以及预留的 user_id / agent_id / run_id 维度）必须跨线程携带：
一次 add 里的 10+ 次模型调用要能聚合到同一次操作，丢了会被拆成多行。因此跨线程
提交点需显式把它们写进任务对象（`PipelineContext` / `TaskItem`），或使用
`copy_context()`。

参考仓库已有范式：`mem0_server/input_operations.py` 的 CURRENT_INPUT。
"""

import contextvars
import hashlib
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Optional

from .enums import TAG_BY_OPERATION, UNSET_OPERATION, UNSET_TAG, UsageTag

_USAGE_TAG: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_usage_tag", default=None
)
_OPERATION: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_operation_name", default=None
)
_REQUEST_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_request_id", default=None
)
_ATTEMPT: contextvars.ContextVar[int] = contextvars.ContextVar("mem0_attempt", default=1)
_COLLECT: contextvars.ContextVar[Optional[bool]] = contextvars.ContextVar(
    "mem0_collect_enabled", default=None
)
_STRATEGY: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_strategy_id", default=None
)
_API_KEY_FP: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_api_key_fp", default=None
)
# 流量来源标签：HTTP 入口的 X-Traffic-Source 归一化值（agentkit/default/...）。
# 与 request_id 一样必须跨线程携带——后台 EventLog / 异步任务的模型调用要能按
# 流量来源聚合到 monitor_metrics 表，丢了会被误记成 default。
_TRAFFIC_SOURCE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_traffic_source", default=None
)
# 业务实体维度：本期只做记录与预留，不参与任何查询口径。
# 与 request_id 一样必须跨线程携带（后台 EventLog / 异步任务不继承请求线程上下文）。
_USER_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_user_id", default=None
)
_AGENT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_agent_id", default=None
)
_RUN_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_run_id", default=None
)
# 调用方 Agent 维度：HTTP 入口的 X-KSC-AgentId 归一化值。与业务归属的
# user_id/agent_id/run_id 完全独立，不能复用 _AGENT_ID，否则会把成本归因
# 与记忆 scope 混为一谈。后台 EventLog / 异步 add 同样必须随 ctx 携带。
_TRAFFIC_AGENT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_traffic_agent_id", default=None
)
_PRODUCT_ID: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "mem0_product_id", default=None
)

_REQUEST_ID_MAX_LEN = 64
_REQUEST_ID_ALLOWED = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")
_ENTITY_ID_MAX_LEN = 128


# ---------------------------------------------------------------------------
# 作用域
# ---------------------------------------------------------------------------


@contextmanager
def usage_scope(tag: UsageTag | str | None) -> Iterator[None]:
    """设置业务过程标签；退出时恢复外层值，嵌套调用不污染外层。"""
    value = tag.value if isinstance(tag, UsageTag) else tag
    token = _USAGE_TAG.set(value)
    try:
        yield
    finally:
        _USAGE_TAG.reset(token)


@contextmanager
def operation(name) -> Iterator[None]:
    """设置业务节点标签（OperationName 或字符串）。"""
    value = name.value if hasattr(name, "value") else str(name)
    token = _OPERATION.set(value)
    try:
        yield
    finally:
        _OPERATION.reset(token)


@contextmanager
def request_scope(request_id_: Optional[str]) -> Iterator[None]:
    """在作用域内固定 request_id；None 表示沿用外层。"""
    if request_id_ is None:
        yield
        return
    token = _REQUEST_ID.set(request_id_)
    try:
        yield
    finally:
        _REQUEST_ID.reset(token)


@contextmanager
def attempt(n: int) -> Iterator[None]:
    """标记当前是第几次尝试（首次为 1）。"""
    token = _ATTEMPT.set(max(1, int(n)))
    try:
        yield
    finally:
        _ATTEMPT.reset(token)


def api_key_fingerprint(raw_key: Optional[str]) -> str:
    """API Key 指纹：SHA-256 前 16 位十六进制。

    只存指纹不存明文，用于后续按 Key 区分用量；空 key（后台任务）返回空串。
    """
    if not raw_key:
        return ""
    return hashlib.sha256(str(raw_key).encode()).hexdigest()[:16]


@contextmanager
def api_key_scope(fingerprint: Optional[str]) -> Iterator[None]:
    """在作用域内固定当前请求的 API Key 指纹。"""
    token = _API_KEY_FP.set(fingerprint or "")
    try:
        yield
    finally:
        _API_KEY_FP.reset(token)


@contextmanager
def traffic_scope(source: Optional[str]) -> Iterator[None]:
    """在作用域内固定当前流量来源标签（X-Traffic-Source 归一化值）。

    None / 空串表示沿用外层值（后台线程从 ctx 恢复时外层为 default）。
    """
    if source is None:
        yield
        return
    token = _TRAFFIC_SOURCE.set(source or "")
    try:
        yield
    finally:
        _TRAFFIC_SOURCE.reset(token)


@contextmanager
def traffic_agent_scope(agent_id: Optional[str]) -> Iterator[None]:
    """在作用域内固定调用方 Agent ID（X-KSC-AgentId 归一化值）。

    None 表示沿用外层值；空串表示明确无该维度。与 traffic_scope 一样，
    后台线程从 ctx 恢复时需要显式设置。
    """
    if agent_id is None:
        yield
        return
    token = _TRAFFIC_AGENT_ID.set(normalize_traffic_agent_id(agent_id))
    try:
        yield
    finally:
        _TRAFFIC_AGENT_ID.reset(token)


def current_api_key_fp() -> str:
    return _API_KEY_FP.get() or ""


def current_traffic_source() -> str:
    return _TRAFFIC_SOURCE.get() or ""


def current_traffic_agent_id() -> str:
    return _TRAFFIC_AGENT_ID.get() or ""


@contextmanager
def collect_scope(enabled: bool) -> Iterator[None]:
    """显式覆盖采集开关（全局开关之外的单次作用域开关）。"""
    token = _COLLECT.set(bool(enabled))
    try:
        yield
    finally:
        _COLLECT.reset(token)


@contextmanager
def strategy_scope(strategy_id: Optional[str]) -> Iterator[None]:
    """标记当前事实抽取使用的策略（default 或自定义），用于按策略算成本。"""
    token = _STRATEGY.set((strategy_id or None) if strategy_id is not None else None)
    try:
        yield
    finally:
        _STRATEGY.reset(token)


def normalize_entity_id(raw) -> str:
    """业务实体 ID 归一化：None → 空串；列表取首元素；截断到 128 字符。

    只做记录，不参与鉴权或过滤，因此不做字符白名单校验——上游 ID 可能有任意
    Unicode。截断与列宽保持一致，避免写库报错导致整批事件被丢弃。
    """
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        raw = next(iter(raw), "")
    return str(raw).strip()[:_ENTITY_ID_MAX_LEN]


def normalize_traffic_agent_id(raw) -> str:
    """调用方 Agent ID 归一化：去空白并截断到列宽，保留大小写与 Unicode。

    该值来自请求头 `X-KSC-AgentId`，是成本中心精确筛选的键，不做字符替换。
    截断只为与 VARCHAR(128) 列宽一致，避免写库失败丢整批计量事件。
    """
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        raw = next(iter(raw), "")
    return str(raw).strip()[:_ENTITY_ID_MAX_LEN]


@contextmanager
def entity_scope(
    user_id=None,
    agent_id=None,
    run_id=None,
) -> Iterator[None]:
    """在作用域内固定业务实体维度；参数为 None 表示沿用外层值。

    用于把 user / agent / run 维度带到后台线程（EventLog 提取、异步 add、画像与
    摘要任务）。本期仅记录到明细表，供后续按用户/会话查询使用。
    """
    tokens = []
    for var, raw in ((_USER_ID, user_id), (_AGENT_ID, agent_id), (_RUN_ID, run_id)):
        if raw is not None:
            tokens.append((var, var.set(normalize_entity_id(raw))))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def current_usage_tag() -> str:
    """当前业务过程；显式标签优先，缺省时按节点推导，都没有则 `unset`。"""
    tag = _USAGE_TAG.get()
    if tag:
        return tag
    op = _OPERATION.get()
    if op:
        mapped = TAG_BY_OPERATION.get(op)
        if mapped is not None:
            return mapped.value
    return UNSET_TAG


def current_operation_name() -> str:
    return _OPERATION.get() or UNSET_OPERATION


def current_request_id() -> Optional[str]:
    return _REQUEST_ID.get()


def current_attempt() -> int:
    return _ATTEMPT.get()


def current_strategy_id() -> str:
    return _STRATEGY.get() or ""


def current_user_id() -> str:
    return _USER_ID.get() or ""


def current_agent_id() -> str:
    return _AGENT_ID.get() or ""


def current_run_id() -> str:
    return _RUN_ID.get() or ""


def is_collect_enabled() -> bool:
    """采集总开关：作用域内显式值优先，其次环境变量，默认开启。"""
    override = _COLLECT.get()
    if override is not None:
        return override
    raw = os.environ.get("TOKEN_METRICS_ENABLED")
    if raw is None:
        return True
    return _truthy(raw)


def _truthy(raw: str) -> bool:
    return str(raw).strip().lower() not in {"0", "false", "no", "off", ""}


# ---------------------------------------------------------------------------
# request_id
# ---------------------------------------------------------------------------


def new_request_id(prefix: str = "task", now: Optional[datetime] = None) -> str:
    """生成 `{prefix}-{YYYYMMDDTHHMMSS}-{8位随机}` 形式的业务操作编号。"""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S")
    safe_prefix = "".join(ch for ch in str(prefix or "task") if ch.isalnum() or ch in "-_") or "task"
    return f"{safe_prefix}-{stamp}-{secrets.token_hex(4)}"


def normalize_request_id(raw: Optional[str]) -> Optional[str]:
    """校验来自网关 header 的 request_id；不合规返回 None（调用方自行生成）。

    长度 1..64，字符集 [A-Za-z0-9._:-]。该值会进 MySQL、日志和控制台，
    不做校验会让超长或带换行的内容污染展示与日志格式。
    """
    if not raw:
        return None
    value = raw.strip()
    if not 1 <= len(value) <= _REQUEST_ID_MAX_LEN:
        return None
    if any(ch not in _REQUEST_ID_ALLOWED for ch in value):
        return None
    return value


@contextmanager
def product_scope(product_id: Optional[str]) -> Iterator[None]:
    """设置当前 product_id(per-product token_metrics 路由用)。"""
    token = _PRODUCT_ID.set(product_id)
    try:
        yield
    finally:
        _PRODUCT_ID.reset(token)


def current_product_id() -> Optional[str]:
    return _PRODUCT_ID.get()
