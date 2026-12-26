"""Context propagation and durable begin/end events for business operations."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import timedelta, timezone
from hashlib import sha256
import logging
import secrets
import time
import uuid

from .runtime import CAPTURE_ACK_SECONDS, get_trace_runtime as _runtime
from .store import utcnow

logger = logging.getLogger(__name__)
_context = ContextVar("memory_trace", default=None)
_active_stage = ContextVar("trace_active_stage", default=None)
_stage_progress = ContextVar("trace_stage_progress", default=None)
_model_samples = ContextVar("trace_model_samples", default=None)
_SECRET_KEYS = {"api_key", "authorization", "prompt", "messages", "password", "text", "stack", "traceback"}


@dataclass(frozen=True)
class TraceContext:
    product_id: str
    request_id: str
    trace_id: str
    root_span_id: str
    span_id: str
    parent_span_id: str | None
    operation: str
    node_type: str = "ROOT"
    stage_key: str | None = None

    def to_dict(self):
        """将节点上下文序列化，供来源事件保存和进程间传递。

        Returns:
            包含节点标识、父子关系和业务类型的字典。
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        """从已保存的字段恢复节点上下文。

        Args:
            value: 与 TraceContext 字段对应的字典。

        Returns:
            恢复后的 TraceContext。
        """
        return cls(**value)


def current_trace():
    """读取当前执行节点，已结束的阶段使用其父节点作为后续挂载点。

    Returns:
        当前 TraceContext。当前作用域未绑定时为 None。
    """
    context = _context.get()
    if context and context.node_type == "STAGE":
        stage = _active_stage.get()
        # 阶段提前结束后，后续 Span 继续挂到该阶段的父节点。
        if stage and context is stage.context and stage.finished:
            return stage.parent
    return context


capture_context = current_trace


@contextmanager
def restore_context(state):
    """临时绑定 Trace 上下文，离开作用域时恢复原值。

    Args:
        state: 本次执行的 TraceContext，传 None 表示清空绑定。

    Yields:
        传入的上下文，供作用域内的调用复用。
    """
    token = _context.set(state)
    try:
        yield state
    finally:
        _context.reset(token)


def _safe_data(value, depth=0):
    """将事件载荷转换为限制大小的可落库数据并清理敏感键。

    Args:
        value: 需要转换的载荷或子值。
        depth: 当前递归层级，超过 12 层时返回 None。

    Returns:
        处理后的字典、列表、标量或 None。
    """
    # 入库前递归过滤敏感键，并限制嵌套深度和单项大小。
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {key: _safe_data(item, depth + 1) for key, item in value.items()
                if isinstance(key, str) and key.lower() not in _SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [_safe_data(item, depth + 1) for item in value[:256]]
    if isinstance(value, str):
        return value[:2048]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:128]


def _source_key(product_id, kind, ref):
    """生成按产品隔离的来源查找键。

    Args:
        product_id: Trace 所属产品。
        kind: 来源类型，如任务类型。
        ref: 来源业务标识。

    Returns:
        三者组合后的 SHA-256 十六进制字符串。
    """
    return sha256(f"{product_id}\0{kind}\0{ref}".encode()).hexdigest()


def _event(context, kind, data, *, occurred_at=None):
    """构造单条 Trace 事件，生成事件 ID 并预处理数据载荷。

    Args:
        context: 事件归属节点的上下文。
        kind: 事件类型，如 STARTED、SUCCEEDED。
        data: 业务属性和状态字段。
        occurred_at: 实际发生时间，默认取当前 UTC 时间。

    Returns:
        符合事件表字段的字典。
    """
    source_ref, source_kind = data.get("source_ref"), data.get("source_kind")
    return {
        "product_id": context.product_id,
        "event_id": str(uuid.uuid4()),
        "request_id": context.request_id,
        "trace_id": context.trace_id,
        "node_type": context.node_type,
        "stage_key": context.stage_key,
        "span_id": None if context.node_type == "STAGE" else context.span_id,
        "parent_span_id": context.parent_span_id,
        "event_type": kind,
        "occurred_at": occurred_at or utcnow(),
        "source_key": _source_key(context.product_id, source_kind, source_ref) if source_kind and source_ref else None,
        "data_json": _safe_data(data),
    }


def _retry(runtime, events):
    """将当前事件批次交给补写队列，登记失败时记录日志。

    Args:
        runtime: 当前进程的 Trace 运行时。
        events: 保留原事件 ID 的待补写批次。

    Returns:
        None。
    """
    try:
        runtime.defer_retry(events)
    except Exception as exc:
        logger.warning("Cannot queue Trace events for retry: %s", type(exc).__name__)


def _submit_stage(runtime, *events):
    """异步提交阶段事件，提交或回执失败时登记补写。

    Args:
        runtime: 当前进程的 Trace 运行时。
        *events: 本次提交的零条或多条阶段事件。

    Returns:
        None，提交后由回调处理写入结果。
    """
    if not events:
        return

    def retry_on_failure(submission):
        """检查本批写入回执，失败或取消时沿用原批次补写。

        Args:
            submission: 写线程返回的 Future。

        Returns:
            None。
        """
        if submission.cancelled() or submission.exception() is not None:
            _retry(runtime, events)

    try:
        runtime.submit_events(events).add_done_callback(retry_on_failure)
    except Exception:
        _retry(runtime, events)


def _persist(runtime, *events, retry=True):
    """同步等待一批采集事件的写入确认。

    Args:
        runtime: 当前进程的 Trace 运行时。
        *events: 待提交的事件。
        retry: 写入失败时是否登记补写。

    Returns:
        布尔值。空批次或写入确认成功为 True，写入异常为 False。
    """
    if not events:
        return True
    try:
        runtime.append_events(events)
    except Exception:
        if retry:
            _retry(runtime, events)
        return False
    return True


async def _persist_async(runtime, *events, retry=True):
    """等待写线程确认事件提交，超时或异常时按配置登记补写。

    Args:
        runtime: 当前进程的 Trace 运行时。
        *events: 待提交的事件。
        retry: 写入失败或协程取消时是否登记补写。

    Returns:
        写入确认成功为 True，其他写入异常为 False，协程取消异常继续抛出。
    """
    try:
        await asyncio.wait_for(asyncio.wrap_future(runtime.submit_events(events)), timeout=CAPTURE_ACK_SECONDS)
    except asyncio.CancelledError:
        if retry:
            _retry(runtime, events)
        raise
    except Exception:
        if retry:
            _retry(runtime, events)
        return False
    return True


class TraceHandle:
    def __init__(self, context, runtime=None):
        """创建节点采集句柄，初始化单调计时和阶段轮次标识。

        Args:
            context: 节点上下文，传 None 表示暂无采集节点。
            runtime: 可用于写入事件的 Trace 运行时。

        Returns:
            None。
        """
        self._context = context
        self.confirmed = True
        self.runtime = runtime
        self.started = time.monotonic()
        self.finished = False
        self.status = None
        self.deferred = False
        self.stage_run_id = secrets.token_hex(8) if context and context.node_type == "STAGE" else None

    @property
    def context(self):
        """提供已确认的节点上下文，供子节点或异步任务继续采集。

        Returns:
            已确认时返回 TraceContext。上下文缺失或登记未确认时为 None。
        """
        return self._context if self.confirmed else None

    def record(self, event_type, **fields):
        """记录节点事件，并为可回溯的排队或关联事件保存上下文。

        Args:
            event_type: 事件类型。
            **fields: 事件的业务扩展字段。

        Returns:
            None。
        """
        if self.runtime and self._context:
            if event_type in {"QUEUED", "LINKED"} and fields.get("source_ref"):
                fields.setdefault("trace_context", self._context.to_dict())
                fields.setdefault("operation", self._context.operation)
            self._save(_event(self._context, event_type, fields))

    def _save(self, event):
        """通过同步写入流程保存一条节点事件。

        Args:
            event: 已构造的 Trace 事件字典。

        Returns:
            None，写入失败时进入补写流程。
        """
        _persist(self.runtime, event)

    def defer(self):
        """延后节点自动结算，把终态留给后续业务回执。

        Returns:
            None。
        """
        self.deferred = True

    def finish(self, status="SUCCEEDED", **fields):
        """最多结束节点一次，并为终态事件补充耗时和阶段轮次。

        Args:
            status: 节点终态，默认 SUCCEEDED。
            **fields: 终态事件包含的结果、错误或耗时字段。

        Returns:
            None。
        """
        if self.finished:
            return
        self.finished = True
        self.status = status
        if self.runtime and self._context:
            # 耗时按进程单调时钟计算，事件时间另用 UTC 记录。
            fields.setdefault("duration_ms", int((time.monotonic() - self.started) * 1000))
            if self.stage_run_id:
                fields["stage_run_id"] = self.stage_run_id
            self.record(status, **fields)


def _start_event(handle, data=None, *, queued=False):
    """构造节点开始或排队事件，补充预计结束时间和来源信息。

    Args:
        handle: 持有可用节点上下文和运行时的句柄。
        data: 可选的起始事件属性。
        queued: 为 True 时构造 QUEUED，否则构造 STARTED。

    Returns:
        带 UTC 发生时间的开始或排队事件字典。
    """
    context = handle.context
    data = dict(data or {})
    if handle.stage_run_id:
        # 同一个阶段分组可以执行多轮，按执行轮次匹配开始和结束事件。
        data["stage_run_id"] = handle.stage_run_id
    at = utcnow()
    progress = _stage_progress.get()
    if context.node_type == "STAGE" and progress and progress[0] == context.trace_id:
        progress[1].add(context.stage_key)
    deadline = timedelta(seconds=handle.runtime.expected_seconds(context))
    data.setdefault("expected_end_at", (at + deadline).isoformat())
    if queued and data.get("source_ref"):
        data.setdefault("trace_context", context.to_dict())
        data.setdefault("operation", context.operation)
    return _event(context, "QUEUED" if queued else "STARTED", data, occurred_at=at)


@contextmanager
def _node_scope(handle):
    """在业务执行期间绑定节点上下文，退出时按执行结果结算。

    Args:
        handle: 当前节点的采集句柄。

    Yields:
        采集句柄。异常时记录失败后继续抛出，正常退出且未延后时记录成功。
    """
    context = handle._context
    token = _stage_progress.set((context.trace_id, set())) if context and context.node_type == "ROOT" else None
    try:
        with restore_context(handle.context):
            try:
                yield handle
            except BaseException as exc:
                handle.finish("FAILED", error={"type": type(exc).__name__, "code": "CALL_FAILED"})
                raise
            else:
                if not handle.deferred:
                    handle.finish()

    finally:
        if token is not None:
            _stage_progress.reset(token)


@contextmanager
def _trace_node(context, data=None, *, queued=False):
    """登记节点开始事件并进入节点作用域，根节点确认失败时保留开始与结果供补写。

    Args:
        context: 本次采集的节点上下文。
        data: 可选的开始或排队事件属性。
        queued: 是否以排队事件开始。

    Yields:
        当前采集句柄。根节点等待补写时返回缓冲句柄。
    """
    runtime = _runtime()
    handle = TraceHandle(context, runtime)
    if not runtime or not context:
        yield handle
        return
    start = _start_event(handle, data, queued=queued)
    is_root = context.node_type == "ROOT"
    # 根节点先确认登记，再向下传递可用的 Trace 上下文。
    if _persist(runtime, start, retry=not is_root) or not is_root:
        with _node_scope(handle):
            yield handle
        return

    # 根节点登记未确认时，将开始事件与结果一起补写，沿用原 Trace ID。
    buffered = _BufferedTraceHandle(context, runtime)
    buffered.started = handle.started
    _mark_unconfirmed(buffered)
    try:
        with _node_scope(buffered):
            yield buffered
    finally:
        _retry_unconfirmed_root(buffered, start)


def _root_context(runtime, operation, request_id):
    """生成根节点标识并绑定产品、业务操作与请求。

    Args:
        runtime: 用于确定产品的 Trace 运行时。
        operation: 业务操作类型。
        request_id: 调用方请求 ID。缺省时生成 UUID，最终保存至多 64 个字符。

    Returns:
        新的根节点 TraceContext。
    """
    root_span_id = secrets.token_hex(8)
    request_id = request_id or str(uuid.uuid4())
    return TraceContext(runtime.store.product_id, request_id[:64], secrets.token_hex(16),
                        root_span_id, root_span_id, None, operation)



def seen_stage_keys():
    """读取当前 Trace 本次执行已进入的阶段。

    Returns:
        阶段标识集合的副本，嵌套 Worker 分别记录。
    """
    progress = _stage_progress.get()
    context = current_trace()
    return set(progress[1]) if progress and context and progress[0] == context.trace_id else set()


@contextmanager
def trace_root(operation, request_id=None, *, data=None):
    """建立同步入口 Trace 并管理其生命周期。

    Args:
        operation: 入口业务操作类型。
        request_id: 用于串联业务的请求 ID，缺省时生成。
        data: 可选的入口事件扩展字段。

    Yields:
        入口 TraceHandle，采集未启用时提供空句柄。
    """
    runtime = _runtime()
    if not runtime:
        yield TraceHandle(None)
        return
    context = _root_context(runtime, operation, request_id)
    with _trace_node(context, {"operation": operation, "trace_kind": "ENTRY", **(data or {})}) as handle:
        yield handle


@contextmanager
def trace_span(stage_key, name, span_type="internal", *, data=None, queued=False):
    """在当前节点下建立 Span，并汇集作用域内的模型用量。

    Args:
        stage_key: Span 所属阶段。
        name: 步骤名称。
        span_type: Span 类型，用于区分模型、向量与内部操作。
        data: 可选的 Span 起始属性。
        queued: 是否将起始事件记录为排队。

    Yields:
        当前 Span 的 TraceHandle，供调用方记录业务状态与事件。
    """
    parent = current_trace()
    context = replace(parent, stage_key=stage_key, node_type="SPAN", span_id=secrets.token_hex(8),
                      parent_span_id=parent.span_id) if parent else None
    samples = [] if span_type in {"model", "embedding"} else None
    token = _model_samples.set(samples)
    try:
        with _trace_node(context, {"name": name, "span_type": span_type, **(data or {})}, queued=queued) as handle:
            try:
                yield handle
            finally:
                if samples and context and handle.runtime:
                    _record_usage(handle, samples)
    finally:
        _model_samples.reset(token)


class _BufferedTraceHandle(TraceHandle):
    def __init__(self, context, runtime=None):
        """初始化节点句柄及待提交事件缓冲。

        Args:
            context: 节点上下文，可为 None。
            runtime: 可用于写入缓冲的 Trace 运行时。

        Returns:
            None。
        """
        super().__init__(context, runtime)
        self.events = []

    def _save(self, event):
        """将事件追加到内存缓冲，供阶段或异步节点批量结算。

        Args:
            event: 已构造的节点事件。

        Returns:
            None。
        """
        self.events.append(event)

    def complete(self):
        """结束缓冲节点，由外层作用域统一提交其事件。

        Returns:
            None。
        """
        self.finish()


class _StageTraceHandle(_BufferedTraceHandle):
    def __init__(self, context, runtime=None, parent=None):
        """初始化阶段句柄并记录原父节点。

        Args:
            context: 阶段上下文，可为 None。
            runtime: Trace 运行时。
            parent: 阶段开启前的执行节点，用于阶段结束后继续采集。

        Returns:
            None。
        """
        super().__init__(context, runtime)
        self.parent = parent
        self._outcome = None

    def finish(self, status="SUCCEEDED", **fields):
        """暂存阶段结果，失败结果优先用于阶段终态。

        Args:
            status: 子步骤汇报的阶段结果。
            **fields: 结果或错误字段。

        Returns:
            None。
        """
        # 子 Span 汇报阶段结果，阶段边界统一记录终态。
        if not self.finished and (self._outcome is None or (status == "FAILED" and self._outcome[0] != "FAILED")):
            self._outcome = status, fields

    def complete(self):
        """将暂存结果转换为阶段终态事件，缺省结果为成功。

        Returns:
            None，终态事件追加到缓冲。
        """
        status, fields = self._outcome or ("SUCCEEDED", {})
        super().finish(status, **fields)


@contextmanager
def _stage_scope(stage):
    """临时将句柄设置为当前活跃阶段，退出时恢复原阶段。

    Args:
        stage: 进入作用域的阶段句柄。

    Yields:
        None，调用方在此期间可通过上下文读取当前阶段。
    """
    token = _active_stage.set(stage)
    try:
        yield
    finally:
        _active_stage.reset(token)


def _stage_handle(stage_key, parent, runtime):
    """创建由当前节点进入的独立阶段句柄。

    Args:
        stage_key: 需建立的阶段标识。
        parent: 进入阶段前的节点上下文。
        runtime: 当前 Trace 运行时。

    Returns:
        新的 _StageTraceHandle。
    """
    context = replace(parent, stage_key=stage_key, node_type="STAGE", parent_span_id=None)
    return _StageTraceHandle(context, runtime, parent)


def _matching_stage(stage_key, parent):
    """查找当前 Trace 下仍活跃的指定阶段。

    Args:
        stage_key: 需要匹配的阶段标识。
        parent: 当前节点上下文，用于确定 Trace ID。

    Returns:
        匹配的阶段句柄，未匹配时为 None。
    """
    stage = _active_stage.get()
    if stage and not stage.finished and stage.context.stage_key == stage_key and stage.context.trace_id == parent.trace_id:
        return stage
    return None


@contextmanager
def trace_stage(stage_key, *, data=None):
    """复用活跃阶段或新建阶段，并在作用域结束后提交阶段事件。

    Args:
        stage_key: 进入的阶段标识。
        data: 可选的阶段开始事件属性。

    Yields:
        阶段句柄，缺少运行时或父上下文时提供空句柄。
    """
    runtime = _runtime()
    parent = current_trace()
    if not runtime or not parent:
        yield _StageTraceHandle(None)
        return
    active = _matching_stage(stage_key, parent)
    if active:
        yield active
        return
    stage = _stage_handle(stage_key, parent, runtime)
    # 阶段开始事件先进入同一写队列，由写入线程维持与子 Span 的顺序。
    _submit_stage(runtime, _start_event(stage, data))
    try:
        with _stage_scope(stage), _node_scope(stage):
            yield stage
    finally:
        _submit_stage(runtime, *_finish_events((stage,)))


@asynccontextmanager
async def async_trace_stage(stage_key, *, data=None):
    """在协程中进入阶段作用域，阶段写入继续由写线程处理。

    Args:
        stage_key: 进入的阶段标识。
        data: 可选的阶段开始事件属性。

    Yields:
        复用或新建的阶段句柄。
    """
    with trace_stage(stage_key, data=data) as stage:
        yield stage


def _finish_events(handles):
    """结算未延后的节点并取走各句柄缓冲的事件。

    Args:
        handles: 需要结算的阶段或缓冲句柄集合。

    Returns:
        按给定句柄顺序汇集的事件列表，处理后的句柄缓冲已清空。
    """
    events = []
    for handle in handles:
        if not handle.deferred:
            handle.complete()
        events.extend(handle.events)
        handle.events.clear()
    return events


def finish_active_stage(stage_key):
    """提前关闭当前 Trace 中指定的活跃阶段，结算后恢复父节点的挂载关系。

    Args:
        stage_key: 需提前关闭的阶段标识。

    Returns:
        None。
    """
    parent = current_trace()
    stage = _matching_stage(stage_key, parent) if parent else None
    if stage:
        _submit_stage(stage.runtime, *_finish_events((stage,)))


async def finish_async_handles(*handles):
    """完成一组异步节点并等待批量提交其事件。

    Args:
        *handles: 属于同一运行时且以结算顺序提供的缓冲句柄。

    Returns:
        None。
    """
    events = _finish_events(handles)
    if events:
        await _persist_async(handles[0].runtime, *events)


def _mark_unconfirmed(handle):
    """标记根登记未确认并追加采集缺口事件。

    Args:
        handle: 根节点缓冲句柄，保留原节点标识。

    Returns:
        None。
    """
    handle.confirmed = False
    handle.record("CAPTURE_GAP", completeness_reason="capture_gap")


def _retry_unconfirmed_root(handle, start):
    """补交未确认登记的开始事件及已缓冲的结果，延后节点标记观测不可用。

    Args:
        handle: 登记未确认的根节点缓冲句柄。
        start: 首次登记时生成的开始事件。

    Returns:
        None。整批沿用原有事件 ID。
    """
    if handle.deferred:
        # 入口登记未获确认时，补写观测失败和业务结果未知的状态。
        handle.finish("FAILED", failure_category="observability_unavailable", result={"business_effect": "UNKNOWN"})
    _retry(handle.runtime, (start, *handle.events))


@asynccontextmanager
async def async_trace_root(operation, request_id=None, *, data=None):
    """建立异步入口 Trace，生命周期内以协程等待写线程确认。

    Args:
        operation: 入口业务操作类型。
        request_id: 用于串联业务的请求 ID，缺省时生成。
        data: 可选的入口事件扩展字段。

    Yields:
        异步入口的缓冲句柄，供业务代码汇报终态。
    """
    runtime = _runtime()
    if not runtime:
        yield _BufferedTraceHandle(None)
        return
    context = _root_context(runtime, operation, request_id)
    handle = _BufferedTraceHandle(context, runtime)
    payload = {"operation": operation, "trace_kind": "ENTRY", **(data or {})}
    start = _start_event(handle, payload)
    if not await _persist_async(runtime, start, retry=False):
        _mark_unconfirmed(handle)
    try:
        with _node_scope(handle):
            yield handle
    finally:
        if handle.confirmed:
            await finish_async_handles(handle)
        else:
            _retry_unconfirmed_root(handle, start)


def _prepare_step(stage_key, name, span_type, data):
    """准备步骤与其所属阶段的开始事件，阶段首次出现时先登记阶段。

    Args:
        stage_key: 步骤所属阶段。
        name: 步骤名称。
        span_type: 步骤类型。
        data: 可选的 Span 起始属性。

    Returns:
        阶段句柄、Span 缓冲句柄及开始事件元组。采集上下文缺失时事件元组为空。
    """
    runtime = _runtime()
    parent = current_trace()
    if not runtime or not parent:
        return _StageTraceHandle(None), _BufferedTraceHandle(None), ()
    stage = _matching_stage(stage_key, parent)
    parents = ()
    if stage is None:
        # 首次进入阶段时，将阶段与首个 Span 的开始事件按父子顺序提交。
        stage = _stage_handle(stage_key, parent, runtime)
        parents = (_start_event(stage),)
    span_context = replace(parent, stage_key=stage_key, node_type="SPAN", span_id=secrets.token_hex(8),
                           parent_span_id=parent.span_id)
    span = _BufferedTraceHandle(span_context, runtime)
    payload = {"name": name, "span_type": span_type, **(data or {})}
    return stage, span, (*parents, _start_event(span, payload))


async def start_async_step(stage_key, name, span_type="internal", *, data=None):
    """异步登记步骤开始事件，用于分开控制开始与结束的调用。

    Args:
        stage_key: 步骤所属阶段。
        name: 步骤名称。
        span_type: 步骤类型。
        data: 可选的 Span 起始属性。

    Returns:
        阶段句柄与 Span 句柄组成的二元组，后续可交给 finish_async_handles 结算。
    """
    stage, span, events = _prepare_step(stage_key, name, span_type, data)
    if events:
        await _persist_async(span.runtime, *events)
    return stage, span


@contextmanager
def _step_context(stage, span, span_type, closes_stage):
    """绑定步骤上下文，采集模型用量并在异常时记录失败。

    Args:
        stage: 步骤所属的阶段句柄。
        span: 当前步骤的缓冲句柄。
        span_type: Span 类型，用于判断是否汇聚模型用量。
        closes_stage: 步骤结束时是否结算阶段。

    Yields:
        当前阶段句柄与步骤句柄。
    """
    if span.context is None:
        yield stage, span
        return
    samples = [] if span_type in {"model", "embedding"} else None
    token = _model_samples.set(samples)
    try:
        with _stage_scope(stage), restore_context(span.context):
            try:
                yield stage, span
            except BaseException as exc:
                error = {"type": type(exc).__name__, "code": "CALL_FAILED"}
                span.finish("FAILED", error=error)
                if closes_stage:
                    stage.finish("FAILED", error=error)
                raise
            finally:
                if samples:
                    _record_usage(span, samples)
                if closes_stage and any(event["event_type"] == "FAILED" for event in span.events):
                    stage.finish("FAILED")
    finally:
        _model_samples.reset(token)


@contextmanager
def trace_step(stage_key, name, span_type="internal", *, data=None, completes_stage=False):
    """同步采集单个业务步骤，按阶段归属提交开始和结束事件。

    Args:
        stage_key: 步骤所属阶段。
        name: 步骤名称。
        span_type: 步骤类型。
        data: 可选的 Span 起始属性。
        completes_stage: 是否在退出时关闭已存在的阶段。

    Yields:
        阶段句柄与 Span 句柄，步骤自建的阶段随该步骤结算。
    """
    stage, span, events = _prepare_step(stage_key, name, span_type, data)
    closes_stage = completes_stage or stage is not _active_stage.get()
    if events:
        _persist(span.runtime, *events)
    try:
        with _step_context(stage, span, span_type, closes_stage):
            yield stage, span
    finally:
        completed = _finish_events((span, stage) if closes_stage else (span,))
        if completed:
            _persist(span.runtime, *completed)


@asynccontextmanager
async def async_trace_step(stage_key, name, span_type="internal", *, data=None, completes_stage=False):
    """在协程中采集单个业务步骤，开始和结束时等待写线程回执。

    Args:
        stage_key: 步骤所属阶段。
        name: 步骤名称。
        span_type: 步骤类型。
        data: 可选的 Span 起始属性。
        completes_stage: 是否在退出时关闭已存在的阶段。

    Yields:
        阶段句柄与 Span 句柄，步骤自建的阶段随该步骤结算。
    """
    stage, span = await start_async_step(stage_key, name, span_type, data=data)
    closes_stage = completes_stage or stage is not _active_stage.get()
    try:
        with _step_context(stage, span, span_type, closes_stage):
            yield stage, span
    finally:
        await finish_async_handles(*((span, stage) if closes_stage else (span,)))


def finish_context(context, status="SUCCEEDED", **fields):
    """用保存的上下文补记节点终态，供作用域之外的业务回执使用。

    Args:
        context: 待结算节点的 TraceContext。
        status: 回执报告的终态。
        **fields: 终态的结果或错误字段。

    Returns:
        None。
    """
    runtime = _runtime()
    if runtime and context:
        fields.setdefault("execution", {"retrying": False})
        _persist(runtime, _event(context, status, fields))


def record_context(context, event_type, **fields):
    """在显式指定的节点上记录一条事件。

    Args:
        context: 目标节点的 TraceContext。
        event_type: 事件类型。
        **fields: 事件的扩展载荷。

    Returns:
        None。
    """
    runtime = _runtime()
    if runtime and context:
        _persist(runtime, _event(context, event_type, fields))


def bind_source(context, source_kind, source_ref, **fields):
    """为同一派发节点增加业务查找键，保留节点原有的展示来源。

    Args:
        context: 原派发节点。
        source_kind: 用于恢复上下文的业务来源类型。
        source_ref: 该类型内的稳定业务标识。
        **fields: 恢复执行时需要的附加元数据。

    Returns:
        None，绑定使用已有来源索引和事件补写机制。
    """
    runtime = _runtime()
    if runtime is None or context is None:
        return
    event = _event(context, "LINKED", {
        "trace_context": context.to_dict(), "operation": context.operation, **fields,
    })
    event["source_key"] = _source_key(context.product_id, source_kind, source_ref)
    _persist(runtime, event)


def finish_root_when_sources_complete(context):
    """请持久化层根据来源结果检查并结算入口 Trace。

    Args:
        context: 入口 Trace 任一节点的上下文。

    Returns:
        None。检查异常会记录日志。
    """
    runtime = _runtime()
    if not runtime or not context:
        return
    try:
        runtime.store.finish_entry(_root(context), _event)
    except Exception as exc:
        logger.warning("Cannot resolve source-backed Trace completion: %s", type(exc).__name__)


def _root(context):
    """从任一节点上下文派生同一 Trace 的根节点上下文。

    Args:
        context: 当前 Trace 中任一节点的上下文。

    Returns:
        根节点 TraceContext。
    """
    return replace(context, span_id=context.root_span_id, parent_span_id=None, node_type="ROOT", stage_key=None)


def link_contexts(parent, worker, *, data=None):
    """为来源和实际执行保存双向关联事件。

    Args:
        parent: 派发方来源节点的上下文。
        worker: Worker 执行节点的上下文。
        data: 可选的任务、尝试 ID 或关系类型字段。

    Returns:
        None。
    """
    runtime = _runtime()
    if not runtime or not parent or not worker:
        return
    source = {"relation_type": "EXECUTION_ATTEMPT", "origin_trace_id": parent.trace_id,
              "origin_span_id": parent.span_id, **(data or {})}
    if "attempt_no" not in source:
        number = _attempt_number(parent, source.get("source_ref") or source.get("task_id"))
        if number is not None:
            source["attempt_no"] = number
    # 请求与 Worker 各记一条关联，供查询从任一侧定位。
    forward = {**source, "direction": "OUTBOUND", "trace_id": worker.trace_id, "root_span_id": worker.root_span_id}
    reverse = {**source, "direction": "INBOUND", "trace_id": parent.trace_id, "root_span_id": parent.root_span_id}
    _persist(runtime, _event(_root(parent), "LINKED", forward), _event(_root(worker), "LINKED", reverse))


def _attempt_number(parent, source_ref):
    """分配指定来源下的执行序号，采集不可用时返回 None。

    Args:
        parent: 原派发上下文。
        source_ref: 各次执行共同使用的业务来源标识。

    Returns:
        从 1 开始的序号，或 None。
    """
    runtime = _runtime()
    if runtime is None or not hasattr(runtime.store, "register_attempt"):
        return None
    try:
        ref = source_ref or parent.span_id
        return runtime.store.register_attempt(parent, ref, lambda number: _event(
            parent, "ATTEMPT_STARTED", {"attempt_no": number, "attempt_source_ref": ref},
        ))
    except Exception as exc:
        logger.warning("Cannot register Worker attempt: %s", type(exc).__name__)
        return None


@contextmanager
def trace_worker(operation, parent=None, *, source_ref=None, source_attempt_id=None, data=None):
    """为后台执行创建独立 Trace。有关联来源时记录为 Worker，否则记录为入口。

    Args:
        operation: 执行的业务类型。
        parent: 可选的派发来源上下文，存在时复用其请求 ID。
        source_ref: 来源业务标识，默认同时用于 task_id。
        source_attempt_id: 本轮执行尝试的业务标识。
        data: 可扩展或覆盖默认来源字段的属性。

    Yields:
        Worker 执行的根句柄。
    """
    from .retries import close_retry_source, worker_source

    parent, source_ref = worker_source(operation, parent, source_ref)
    details = {"source_ref": source_ref, "task_id": source_ref, "source_attempt_id": source_attempt_id,
               **(data or {})}
    if parent is not None:
        details.update(trace_kind="WORKER", origin_trace_id=parent.trace_id, origin_span_id=parent.span_id)
        number = _attempt_number(parent, source_ref)
        if number is not None:
            details["attempt_no"] = number
    # 每次 Worker 执行分配独立 Trace ID，沿用入口的 Request ID 串联。
    with trace_root(operation, parent.request_id if parent else None, data=details) as handle:
        if parent and handle.context:
            link_contexts(parent, handle.context, data=details)
        yield handle
    if handle.status in {"SUCCEEDED", "SKIPPED"}:
        close_retry_source()


def contexts_for_source(source_kind, source_ref, event_type="QUEUED"):
    """按持久化来源查找历史事件并恢复关联上下文。

    Args:
        source_kind: 来源类型。
        source_ref: 来源业务标识。
        event_type: 要查找的来源事件类型，默认 QUEUED。

    Returns:
        按读取顺序去重后的 TraceContext 列表，采集不可用时为空。
    """
    runtime = _runtime()
    if not runtime:
        return []
    result = []
    key = _source_key(runtime.store.product_id, source_kind, source_ref)
    try:
        rows = runtime.store.source_events(key, event_type)
    except Exception as exc:
        logger.warning("Cannot locate source Trace: %s", type(exc).__name__)
        return []
    for row in rows:
        fields = row["data_json"].get("trace_context")
        if fields:
            context = TraceContext.from_dict(fields)
        else:
            # 兼容早期来源事件，使用事件列重建上下文。
            context = TraceContext(row["product_id"], row["request_id"], row["trace_id"],
                                   row["parent_span_id"] or row["span_id"], row["span_id"],
                                   row["parent_span_id"], row["data_json"].get("operation", "summary"),
                                   row["node_type"], row["stage_key"])
        if context not in result:
            result.append(context)
    return result


def _capture_token(event):
    """处理计量总线样本，汇入当前模型 Span 或按已知时间补记模型 Span。

    Args:
        event: 模型计量事件，包含调用类型、耗时、状态和用量。

    Returns:
        None。
    """
    samples = _model_samples.get()
    if samples is not None:
        # 已有模型 Span 时，将计量结果汇入当前 Span。
        samples.append(event)
        return
    context = current_trace()
    runtime = _runtime()
    stage = context and (context.stage_key or _model_stage(context.operation, event.operation_name))
    if not runtime or not stage:
        return
    span = replace(context, stage_key=stage, node_type="SPAN", span_id=secrets.token_hex(8),
                   parent_span_id=context.span_id)
    end = event.occurred_at.astimezone(timezone.utc).replace(tzinfo=None)
    payload = _usage_fields([event])
    payload.update(
        name=f"model.{event.call_kind}",
        span_type="embedding" if event.call_kind == "embedding" else "model",
        duration_ms=event.latency_ms,
    )
    status = "SUCCEEDED" if event.status == "ok" else "FAILED"
    if status == "FAILED":
        payload["error"] = {"code": event.error_code or "MODEL_CALL_FAILED", "type": event.error_type}
    events = []
    if event.latency_ms is not None:
        # 隐式模型 Span 用计量结束时间和耗时回推开始时间。
        events.append(_event(span, "STARTED", {"name": payload["name"], "span_type": payload["span_type"]},
                             occurred_at=end - timedelta(milliseconds=event.latency_ms)))
    events.append(_event(span, status, payload, occurred_at=end))
    _persist(runtime, *events)


def _model_stage(operation, purpose):
    """按业务类型和模型调用用途推断采集阶段。

    Args:
        operation: 当前 Trace 业务类型。
        purpose: 计量事件的模型操作名。

    Returns:
        匹配的阶段标识，未配置该业务类型时为 None。
    """
    if operation == "add":
        if purpose.startswith("episode_"):
            return "add.episode"
        if purpose == "entity_embed":
            return "add.enrich"
        return "add.facts"
    return {
        "search": "search.rank" if "rerank" in purpose else "search.prepare",
        "summary": "summary.publish" if purpose == "summary_embed" else "summary.generate",
        "profile": "profile.publish" if purpose == "profile_embed" else "profile.extract",
        "shared": "shared.publish" if purpose == "shared_index_embed" else "shared.extract",
        "digest": "digest.compose",
        "update": "update.apply",
    }.get(operation)


def subscribe_token_metrics():
    """将 Trace 的模型计量采集回调注册到现有计量总线。

    Returns:
        None。
    """
    from mem0_server.token_metrics import bus

    bus.register("memory_trace", _capture_token)


def _record_usage(handle, samples):
    """将模型调用汇总作为 USAGE_REPORTED 事件记到当前节点。

    Args:
        handle: 用量所属节点的采集句柄。
        samples: 至少一条模型计量样本。

    Returns:
        None。
    """
    handle.record("USAGE_REPORTED", **_usage_fields(samples))


def _usage_fields(samples):
    """按调用 ID 去重并生成模型用量字段，实测值与估算值分别保存。

    Args:
        samples: 按采集顺序提供的非空计量样本。

    Returns:
        包含实测 Token 总量、用量明细以及模型属性的事件载荷字典。
    """
    # 同一次模型调用按 call_id 去重，保留最新的计量结果。
    unique = {sample.call_id: sample for sample in samples}
    items = []
    for sample in unique.values():
        items.append({
            "kind": sample.call_kind, "model": sample.model, "provider": sample.provider,
            "call_id": sample.call_id, "latency_ms": sample.latency_ms,
            "input_tokens": sample.input_tokens, "output_tokens": sample.output_tokens,
            "cache_hit_tokens": sample.cache_hit_tokens, "cache_miss_tokens": sample.cache_miss_tokens,
            "usage_source": sample.token_source, "token_source": sample.token_source,
        })
    actual = [item for item in items if item["token_source"] == "actual"]
    # 缓存命中和未命中属于输入 Token 的拆分，总量按输入与输出相加。
    total = sum(item["input_tokens"] + item["output_tokens"] for item in actual) if actual else None
    latest = items[-1]
    return {
        "total_tokens": total,
        "model_usage": {
            "status": "available" if actual else "missing",
            "items": actual,
            "estimated_items": [item for item in items if item["token_source"] == "estimated"],
        },
        "attributes": {"model": latest["model"], "provider": latest["provider"],
                       "call_id": latest["call_id"], "latency_ms": latest["latency_ms"],
                       "model_kind": latest["kind"]},
    }
