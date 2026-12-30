"""Token 用量事件：从模型响应推导出的单次调用记录。

字段与明细表 `token_usage_{product_id}` 一一对应。所有推导函数只做纯计算，
不读环境、不写日志，便于单测覆盖。

用量口径见《设计方案》3.5.1（已按 2026-10-30 实测确认）：

- Chat：`prompt_tokens` / `completion_tokens` /
  `prompt_tokens_details.cached_tokens`（**仅命中时存在**，未命中时整体为 None）
- Embedding：`usage.prompt_tokens`
- Rerank：Jina 后端返 `prompt_tokens`，DashScope 后端仅 `total_tokens`
"""

import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .context import (
    current_agent_id,
    current_api_key_fp,
    current_attempt,
    current_operation_name,
    current_request_id,
    current_run_id,
    current_traffic_agent_id,
    current_traffic_source,
    current_usage_tag,
    current_user_id,
    new_request_id,
)
from .enums import UNSET_OPERATION, UNSET_TAG, CallKind, TokenSource

_CALL_ID_PREFIX = "call"


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """兼容 pydantic 对象与 dict 的字段读取。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _to_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _model_dump(obj: Any) -> Optional[dict]:
    if obj is None:
        return None
    try:
        if isinstance(obj, dict):
            return obj
        dumped = obj.model_dump()  # pydantic v2
        return dumped if isinstance(dumped, dict) else None
    except Exception:
        return None


@dataclass
class TokenUsageEvent:
    """一次模型调用的用量记录。"""

    call_kind: str
    provider: str
    model: str
    input_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    output_tokens: int = 0
    token_source: str = TokenSource.ACTUAL.value
    metering: Optional[dict] = None
    latency_ms: Optional[int] = None
    status: str = "ok"
    error_code: Optional[str] = None
    error_type: Optional[str] = None
    model_reported: Optional[str] = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    usage_tag: str = UNSET_TAG
    operation_name: str = UNSET_OPERATION
    request_id: str = ""
    call_id: str = ""
    attempt: int = 1
    strategy_id: str = ""
    # 业务实体维度：本期只落库预留，不参与查询与聚合口径。
    user_id: str = ""
    agent_id: str = ""
    run_id: str = ""
    api_key_fp: str = ""
    # 流量来源（X-Traffic-Source 归一化值）。随 ctx 跨线程携带，写入明细表供
    # monitor_metrics 按 agentkit 过滤 token 用量。
    traffic_source: str = ""
    # 调用方 Agent（X-KSC-AgentId 归一化值），与业务 agent_id 独立。
    traffic_agent_id: str = ""

    def __post_init__(self) -> None:
        # 模型未返回 id 时（embedding / rerank / 失败调用）本地生成，保证单次调用可标识。
        if not self.call_id:
            self.call_id = f"{_CALL_ID_PREFIX}-{secrets.token_hex(8)}"

    def to_row(self) -> dict:
        """转成便于写库的 dict（metering 序列化为 JSON 文本）。"""
        row = asdict(self)
        row["metering"] = json.dumps(self.metering, ensure_ascii=False) if self.metering else None
        return row


def _base_fields(
    *,
    call_kind: str,
    provider: str,
    model: str,
    latency_ms: Optional[int],
    strategy_id: str = "",
) -> dict:
    return {
        "call_kind": call_kind,
        "provider": provider,
        "model": model,
        "latency_ms": latency_ms,
        "usage_tag": current_usage_tag(),
        "operation_name": current_operation_name(),
        "request_id": current_request_id() or new_request_id(call_kind),
        "attempt": current_attempt(),
        "strategy_id": strategy_id or "",
        "api_key_fp": current_api_key_fp(),
        "traffic_source": current_traffic_source(),
        "traffic_agent_id": current_traffic_agent_id(),
        "user_id": current_user_id(),
        "agent_id": current_agent_id(),
        "run_id": current_run_id(),
    }


def build_chat_event(
    response: Any,
    *,
    provider: str,
    model: str,
    latency_ms: Optional[int] = None,
    strategy_id: str = "",
) -> TokenUsageEvent:
    """从 Chat 响应构造事件。

    `prompt_tokens_details` 为 None 表示本次未命中缓存，属于正常语义而非数据缺失：
    token_source 仍为 actual，未命中量 = 输入总量。
    """
    usage = _attr(response, "usage")
    raw_completion = _attr(usage, "completion_tokens")
    raw_total = _attr(usage, "total_tokens")
    prompt_tokens = _to_int(_attr(usage, "prompt_tokens"))
    completion_tokens = _to_int(raw_completion) or 0
    details = _attr(usage, "prompt_tokens_details")
    hit = _to_int(_attr(details, "cached_tokens"))

    metering = {}
    reasoning = _to_int(_attr(usage, "reasoning_tokens"))
    if reasoning is not None:
        metering["reasoning_tokens"] = reasoning
    # 原始用量字段留底：抽屉在「未提供」缓存拆分时要展示 prompt_tokens 原文
    if prompt_tokens is not None:
        metering["prompt_tokens"] = prompt_tokens
        # 网关只在命中缓存时返回 prompt_tokens_details；false 表示拆分缺失
        metering["cache_split"] = hit is not None
    if raw_completion is not None:
        metering["completion_tokens"] = completion_tokens
    if raw_total is not None:
        metering["total_tokens"] = _to_int(raw_total)

    base = _base_fields(
        call_kind=CallKind.CHAT.value,
        provider=provider,
        model=model,
        latency_ms=latency_ms,
        strategy_id=strategy_id,
    )

    if prompt_tokens is None:
        return TokenUsageEvent(
            **base,
            output_tokens=completion_tokens,
            token_source=TokenSource.MISSING.value,
            metering=metering or None,
            model_reported=_attr(response, "model"),
            call_id=str(_attr(response, "id") or ""),
        )

    hit_tokens = hit if hit is not None else 0
    return TokenUsageEvent(
        **base,
        input_tokens=prompt_tokens,
        cache_hit_tokens=hit_tokens,
        cache_miss_tokens=max(prompt_tokens - hit_tokens, 0),
        output_tokens=completion_tokens,
        token_source=TokenSource.ACTUAL.value,
        metering=metering or None,
        model_reported=_attr(response, "model"),
        call_id=str(_attr(response, "id") or ""),
    )


def build_embedding_event(
    response: Any,
    *,
    provider: str,
    model: str,
    latency_ms: Optional[int] = None,
    strategy_id: str = "",
) -> TokenUsageEvent:
    """从 Embedding 响应构造事件（只有输入 token）。"""
    usage = _attr(response, "usage")
    prompt_tokens = _to_int(_attr(usage, "prompt_tokens"))
    base = _base_fields(
        call_kind=CallKind.EMBEDDING.value,
        provider=provider,
        model=model,
        latency_ms=latency_ms,
        strategy_id=strategy_id,
    )
    if prompt_tokens is None:
        return TokenUsageEvent(
            **base,
            token_source=TokenSource.MISSING.value,
            model_reported=_attr(response, "model"),
            call_id=str(_attr(response, "id") or ""),
        )
    return TokenUsageEvent(
        **base,
        input_tokens=prompt_tokens,
        token_source=TokenSource.ACTUAL.value,
        model_reported=_attr(response, "model"),
        call_id=str(_attr(response, "id") or ""),
    )


def build_rerank_event(
    response: Any,
    *,
    provider: str,
    model: str,
    latency_ms: Optional[int] = None,
    documents: Optional[int] = None,
    query_chars: Optional[int] = None,
    strategy_id: str = "",
) -> TokenUsageEvent:
    """从 Rerank 响应构造事件。

    网关背后有 Jina / DashScope 两种后端，usage 字段不一致：
    Jina 返 `prompt_tokens`，DashScope 仅 `total_tokens`（getter 顺序兜底）。
    """
    usage = _attr(response, "usage")
    raw = _model_dump(response) or {}
    is_dashscope = "output" in raw and "results" not in raw

    tokens = (
        _to_int(_attr(usage, "prompt_tokens"))
        or _to_int(_attr(usage, "input_tokens"))
        or _to_int(_attr(usage, "total_tokens"))
    )
    metering = {
        "backend": "dashscope" if is_dashscope else "jina",
        "documents": documents,
        "query_chars": query_chars,
    }
    metering = {k: v for k, v in metering.items() if v is not None or k == "backend"}

    base = _base_fields(
        call_kind=CallKind.RERANK.value,
        provider=provider,
        model=model,
        latency_ms=latency_ms,
        strategy_id=strategy_id,
    )
    if tokens is None:
        return TokenUsageEvent(
            **base,
            token_source=TokenSource.MISSING.value,
            metering=metering,
            model_reported=_attr(response, "model"),
            call_id=str(_attr(response, "id") or ""),
        )
    return TokenUsageEvent(
        **base,
        input_tokens=tokens,
        token_source=TokenSource.ACTUAL.value,
        metering=metering,
        model_reported=_attr(response, "model"),
        call_id=str(_attr(response, "id") or ""),
    )


def build_error_event(
    *,
    call_kind: str,
    provider: str,
    model: str,
    error_code: str,
    error_type: Optional[str] = None,
    latency_ms: Optional[int] = None,
    strategy_id: str = "",
) -> TokenUsageEvent:
    """调用失败时仍落一条记录：token 记 0，保留错误信息。"""
    base = _base_fields(
        call_kind=call_kind,
        provider=provider,
        model=model,
        latency_ms=latency_ms,
        strategy_id=strategy_id,
    )
    return TokenUsageEvent(
        **base,
        token_source=TokenSource.MISSING.value,
        status="error",
        error_code=error_code,
        error_type=error_type,
    )


def _error_semantics(error: BaseException) -> tuple[str, str]:
    """从网关错误体提取 (error.type, message)，两者都转小写。

    网关错误结构：{"error": {"type": "RPM Ratelimit", "message": "..."}, "type": "error"}。
    openai SDK 的 APIStatusError 带 `.body`；缺失时退回原始异常文本。
    """
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        response = getattr(error, "response", None)
        try:
            body = json.loads(getattr(response, "text", "") or "")
        except Exception:
            body = None
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict):
            return str(inner.get("type") or "").lower(), str(inner.get("message") or "").lower()
        return str(body.get("type") or "").lower(), str(body.get("message") or "").lower()
    return "", str(error).lower()


def classify_error_type(error: BaseException) -> str:
    """把异常归一到有限集合，供限流统计使用。

    取值依据网关约定的 `error.type`（见限流错误格式表）：
      - `TPM Ratelimit`          → tpm_limited（每分钟 token 数超限）
      - `RPM Ratelimit`          → rpm_limited（每分钟请求数超限）
      - `Too Many Requests`      → rpm_limited（RPM 优化前的旧值）
      - `IPM Ratelimit`          → ipm_limited（每分钟图片数超限）
      - `ExceededDailyLimit`     → batch_limited（批量任务 token 限制）
    接入点级限流（message 含 "for endpoint"）与模型级归为同类，差异保留在 metering。
    """
    err_type, message = _error_semantics(error)
    probe = f"{err_type} {message}"
    code = getattr(error, "status_code", None) or getattr(
        getattr(error, "response", None), "status_code", None
    )

    # 先按 error.type 精确归类，再退回 message 关键词
    if "tpm" in err_type or "tpm" in message:
        return "tpm_limited"
    if "ipm" in err_type or "ipm" in message:
        return "ipm_limited"
    if "exceededailylimit" in err_type or "exceededdailylimit" in probe or "batch inference" in message:
        return "batch_limited"
    if "rpm" in err_type or "rpm" in message:
        return "rpm_limited"
    if "too many requests" in err_type:
        # 网关优化前 RPM 的旧值
        return "rpm_limited"
    if code == 429:
        # 429 语义为"请求过多"，未识别到更细分类时按 RPM 兜底
        return "rpm_limited"
    if code in (401, 403) or "unauthorized" in probe or "forbidden" in probe or "invalid api key" in probe:
        return "auth_failed"
    if "timeout" in probe or "timed out" in probe:
        return "timeout"
    return "other"
