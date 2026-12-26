"""Capture retrieval outcomes at the same boundary as the business reads."""

from contextvars import ContextVar
from dataclasses import dataclass

from .http import record_recall
from .recorder import trace_step


@dataclass
class RecallObservation:
    retry_count: int | None = None
    error: Exception | None = None
    skipped: bool = False


_observation: ContextVar[RecallObservation | None] = ContextVar("trace_recall_observation", default=None)


def note_milvus_retry(count: int):
    """记录当前召回实际到达的重试序号。

    Args:
        count: 由底层重连逻辑报告的实际重试序号。

    Returns:
        无，存在活跃召回上下文时写入该序号。
    """
    observation = _observation.get()
    if observation is not None:
        observation.retry_count = count


def note_milvus_fallback(error: Exception | None = None):
    """记录存储层本次召回短路的原因。

    Args:
        error: 触发降级的异常，None 表示存储层确认跳过。

    Returns:
        无，更新当前通道的异常或跳过状态。
    """
    observation = _observation.get()
    if observation is not None:
        observation.error = error
        observation.skipped = error is None


def _error_fields(error, retry_count):
    """将召回异常归为稳定且可回显的错误字段。

    Args:
        error: 实际底层异常，缺少异常对象时为 None。
        retry_count: 已核实的重试次数，未知时为 None。

    Returns:
        包含依赖、分类、错误码、摘要及可选重试次数的字典。
    """
    error_name = type(error).__name__ if error is not None else "UnavailableResult"
    message = str(error).lower() if error is not None else ""
    timed_out = "timeout" in error_name.lower() or any(
        marker in message for marker in ("deadline_exceeded", "deadline exceeded", "timed out")
    )
    # Trace 回显固定的脱敏摘要。异常原文只用于判断是否超时。
    result = {
        "type": "timeout" if timed_out else error_name,
        "code": "RECALL_TIMEOUT" if timed_out else "RECALL_FAILED",
        "dependency": "Milvus",
        "message": "Milvus 召回超时" if timed_out else "Milvus 召回结果不可用",
    }
    if retry_count is not None:
        result["retry_count"] = retry_count
    return result


def milvus_recall(channel, call, /, *args, **kwargs):
    """执行 Milvus 召回并结算通道 Span 和入口召回信息。

    Args:
        channel: 召回通道名，用于生成 Span 和入口结果字段。
        call: 执行实际召回的函数。
        *args: 透传给召回函数的位置参数。
        **kwargs: 透传给召回函数的关键字参数。

    Returns:
        底层召回调用的原始结果。底层异常完成采集后继续由调用方处理。
    """
    observation = RecallObservation()
    token = _observation.set(observation)
    try:
        with trace_step(
            "search.recall", f"search.{channel}_recall", "retrieval",
            data={"attributes": {"channel": channel, "dependency": "Milvus"}},
        ) as (_, span):
            result = None
            try:
                result = call(*args, **kwargs)
                return result
            except Exception as error:
                observation.error = error
                raise
            finally:
                # 空列表是确认的零候选。None 结合存储层标记判断跳过或失败。
                count = len(result) if result is not None else None
                status = "SKIPPED" if observation.skipped else "FAILED" if count is None else "SUCCEEDED"
                fields = {"channel": channel, "candidate_count": count}
                if observation.retry_count is not None:
                    fields["retry_count"] = observation.retry_count
                if status == "FAILED":
                    span.finish(status, result=fields, error=_error_fields(observation.error, observation.retry_count))
                else:
                    span.finish(status, result=fields)
                record_recall(channel, status, count, span.context.span_id if span.context else None)
    finally:
        _observation.reset(token)
