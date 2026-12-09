"""把 SDK 的用量钩子接到 token_metrics 事件总线。

SDK（`mem0/llms/usage_hook.py`）只负责在每次模型调用后把原始响应交出来，
字段推导、开关判断、事件投递都在这里完成，保持 SDK 与计量口径解耦。
"""

import logging
from typing import Any, Dict

from mem0.llms.usage_hook import clear_usage_recorder, set_usage_recorder

from .bus import publish
from .context import current_strategy_id, is_collect_enabled
from .records import (
    build_chat_event,
    build_embedding_event,
    build_error_event,
    build_rerank_event,
    classify_error_type,
)

logger = logging.getLogger(__name__)


def _error_code(error: BaseException) -> str:
    code = getattr(error, "status_code", None)
    if code is None:
        code = getattr(getattr(error, "response", None), "status_code", None)
    if code is not None:
        return str(code)[:64]
    return type(error).__name__[:64]


def build_event(call_kind: str, payload: Dict[str, Any]):
    """把 SDK 回调的原始 payload 转成用量事件；无法识别时返回 None。"""
    provider = str(payload.get("provider") or "")
    model = str(payload.get("model") or "")
    latency_ms = payload.get("latency_ms")
    strategy_id = current_strategy_id()

    error = payload.get("error")
    if error is not None:
        return build_error_event(
            call_kind=call_kind,
            provider=provider,
            model=model,
            error_code=_error_code(error),
            error_type=classify_error_type(error),
            latency_ms=latency_ms,
            strategy_id=strategy_id,
        )

    response = payload.get("response")
    if call_kind == "chat":
        return build_chat_event(response, provider=provider, model=model, latency_ms=latency_ms, strategy_id=strategy_id)
    if call_kind == "embedding":
        return build_embedding_event(
            response, provider=provider, model=model, latency_ms=latency_ms, strategy_id=strategy_id
        )
    if call_kind == "rerank":
        return build_rerank_event(
            response,
            provider=provider,
            model=model,
            latency_ms=latency_ms,
            documents=payload.get("documents"),
            query_chars=payload.get("query_chars"),
            strategy_id=strategy_id,
        )
    return None


def _recorder(call_kind: str, payload: Dict[str, Any]) -> None:
    if not is_collect_enabled():
        return
    event = build_event(call_kind, payload)
    if event is not None:
        publish(event)


def install() -> None:
    """在服务启动时调用，接管所有模型调用的用量采集。"""
    set_usage_recorder(_recorder)
    logger.info("token metrics recorder installed")


def uninstall() -> None:
    clear_usage_recorder()
