"""保存异步重试的原派发上下文，供下一次业务执行恢复。"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta, timezone
import json
import logging

from .recorder import _event, _persist, _root, _source_key, current_trace
from .runtime import get_trace_runtime
from .store import utcnow

logger = logging.getLogger(__name__)
_execution = ContextVar("trace_retry_execution", default=None)


def retry_key(*parts):
    """生成复合业务来源键。

    Args:
        *parts: 能唯一定位同一待处理业务的字段。

    Returns:
        保留字段边界的 JSON 字符串。
    """
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"), default=str)


def retry_record(source_kind, source_ref):
    """读取仍在等待重试的派发记录。

    Args:
        source_kind: 重试来源类型。
        source_ref: 该类型内稳定的业务标识。

    Returns:
        重试事件明细；没有待重试记录或采集不可用时返回 None。
    """
    runtime = get_trace_runtime()
    if runtime is None:
        return None
    try:
        return runtime.store.pending_retry(_source_key(runtime.store.product_id, source_kind, source_ref))
    except Exception as exc:
        logger.warning("Cannot restore retry Trace: %s", type(exc).__name__)
        return None


@contextmanager
def execution_scope(dispatch, resumed=None, source=None):
    """在一次后台执行中保存原派发节点及业务是否安排了重试。

    Args:
        dispatch: 本次执行对应的原派发 Span。
        resumed: 从持久事件恢复的重试明细。
        source: 可选的稳定业务来源类型及标识。

    Yields:
        本次采集状态；作用域退出后恢复调用方状态。
    """
    state = {"dispatch": dispatch, "resumed": resumed, "source": source,
             "pending": bool(resumed), "resumed_used": False}
    token = _execution.set(state)
    try:
        yield state
    finally:
        _execution.reset(token)


def retry_pending():
    """判断本次后台执行是否仍等待业务重试。

    Returns:
        已记录后续重试，或恢复后尚未领取实际工作时为 True。
    """
    state = _execution.get()
    return bool(state and state["pending"])


def hold_retry():
    """当前尝试已失去业务执行权时，保留原派发等待接管者收尾。

    Returns:
        None，不创建新的业务重试计划。
    """
    state = _execution.get()
    if state:
        state["pending"] = True


def current_dispatch():
    """读取本次后台执行所属的原派发节点。

    Returns:
        原派发 TraceContext，直接调用且没有派发作用域时返回 None。
    """
    state = _execution.get()
    return state["dispatch"] if state else None


def clear_retry():
    """在业务确认无需继续重试时清除本轮等待标记。

    Returns:
        None，实际来源终态仍由原执行流程记录。
    """
    state = _execution.get()
    if state:
        state["pending"] = False
        close_retry_source()


def close_retry_source():
    """关闭已完成业务的恢复绑定，使随后新业务使用独立入口。

    Returns:
        None，原派发 Span 的最终收尾仍由执行流程负责。
    """
    state = _execution.get()
    runtime = get_trace_runtime()
    if not state or not state["source"] or not state["dispatch"] or runtime is None or state.get("source_closed"):
        return
    source_kind, source_ref = state["source"]
    context = state["dispatch"]
    event = _event(context, "RETRY_CLOSED", {})
    event["source_key"] = _source_key(context.product_id, source_kind, source_ref)
    if _persist(runtime, event):
        state["source_closed"] = True


def worker_source(operation, parent, source_ref):
    """为新 Worker 复用首次失败的业务来源，并记录实际开始执行。

    Args:
        operation: Worker 的业务类型。
        parent: 调用方提供的来源上下文。
        source_ref: 本次业务执行提供的来源标识。

    Returns:
        用于关联 Worker 的来源上下文和稳定来源标识。
    """
    state = _execution.get()
    if state and state["dispatch"] and state["dispatch"].operation == operation:
        state["pending"] = False
        resumed = state["resumed"]
        if resumed and not state["resumed_used"]:
            source_ref = resumed.get("attempt_source_ref") or source_ref
            state["resumed_used"] = True
        if parent is not None and parent.trace_id == state["dispatch"].trace_id:
            parent = state["dispatch"]
        state["last_source_ref"] = source_ref
        if state["source"]:
            state["source_closed"] = False
            bind_retry_source(*state["source"], state["dispatch"], attempt_source_ref=source_ref,
                              resumed=bool(resumed))
    return parent, source_ref


def bind_retry_source(source_kind, source_ref, context, *, attempt_source_ref=None, resumed=False):
    """在实际执行前保存稳定来源，覆盖进程未能上报失败就退出的情况。

    Args:
        source_kind: 业务来源类型。
        source_ref: 同一未完成业务的稳定标识。
        context: 原派发 Span。
        attempt_source_ref: 首次执行的批次或任务标识。
        resumed: 本次是否恢复已有执行。

    Returns:
        None，事件写入使用原有持久提交及补写机制。
    """
    runtime = get_trace_runtime()
    if runtime is None or context is None:
        return
    deadline = utcnow() + timedelta(seconds=runtime.expected_seconds(_root(context)))
    fields = {"trace_context": context.to_dict(), "operation": context.operation,
              "retry_source_kind": source_kind, "retry_source_ref": source_ref,
              "attempt_source_ref": attempt_source_ref, "execution": {"retrying": resumed},
              "expected_end_at": deadline.isoformat()}
    event = _event(context, "RETRY_BOUND", fields)
    event["source_key"] = _source_key(context.product_id, source_kind, source_ref)
    events = [event]
    if resumed:
        events.append(_event(_root(context), "RETRY_STARTED", {
            "execution": {"retrying": True}, "expected_end_at": deadline.isoformat(),
        }))
    _persist(runtime, *events)


def schedule_retry(source_kind, source_ref, next_retry_at=None, *, context=None):
    """在业务已安排重试后保存原派发关系和下次执行时间。

    Args:
        source_kind: 可在下一轮重新定位业务的来源类型。
        source_ref: 同一待处理业务的稳定标识。
        next_retry_at: 原业务给出的重试时间；未知时不改变业务调度。
        context: 原派发 Span，缺省取本次后台执行的派发节点。

    Returns:
        None。采集失败交给既有补写机制，不影响业务重试。
    """
    state = _execution.get()
    context = context or (state and state["dispatch"]) or current_trace()
    runtime = get_trace_runtime()
    if runtime is None or context is None:
        return
    if state:
        state["pending"] = True
        state["source_closed"] = False
    at = utcnow()
    due = next_retry_at or at
    if due.tzinfo is not None:
        due = due.astimezone(timezone.utc).replace(tzinfo=None)
    deadline = due + timedelta(seconds=runtime.expected_seconds(_root(context)))
    execution = {"retrying": True, "next_retry_at": due.isoformat() + "Z" if next_retry_at else None}
    fields = {
        "trace_context": context.to_dict(), "operation": context.operation,
        "retry_source_kind": source_kind, "retry_source_ref": source_ref,
        "attempt_source_ref": state.get("last_source_ref") if state else None,
        "execution": execution, "expected_end_at": deadline.isoformat(),
    }
    event = _event(context, "RETRY_SCHEDULED", fields, occurred_at=at)
    event["source_key"] = _source_key(context.product_id, source_kind, source_ref)
    _persist(runtime, event, _event(_root(context), "RETRY_SCHEDULED", {
        "execution": execution, "expected_end_at": deadline.isoformat(),
    }, occurred_at=at))
