"""Small helpers for observing existing business operations."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace

from .http import defer_entry, set_business_result

from .recorder import (
    contexts_for_source, current_trace, finish_context, finish_root_when_sources_complete,
    link_contexts, record_context, seen_stage_keys, trace_span, trace_stage, trace_step as trace_step, trace_worker,
)


def add_stage(stage_key: str) -> str:
    """将复用的事实处理步骤映射到当前操作的阶段。

    Args:
        stage_key: 新增记忆流程中原有的阶段标识。

    Returns:
        更新链路返回 update.settle，其余场景返回传入阶段。
    """
    context = current_trace()
    # 更新流程复用事实提取，相关 Span 归入更新后的关联记忆重建。
    return "update.settle" if context and context.operation == "update" else stage_key


STAGE_SKIP_REASONS = {
    "SCENE_VERSION_NOT_REQUESTED": "本次只生成场景内容，无需发布版本",
    "SCENE_CONTENT_EMPTY": "本次没有生成可保存的场景内容",
    "SCENE_RECORD_UNAVAILABLE": "总览记录保存失败，无法发布版本",
    "REVIEW_INPUT_CLAIMED": "本批素材在进入后台执行前已认领",
    "MEMBOX_ONLY": "本次仅封存 MemBox，场景内容由后续合并任务写入",
    "NO_FACT_RECORDS": "没有需要关联实体的事实记录",
    "ENTITY_LINKING_DISABLED": "实体关联未启用",
    "ENTITY_STORE_UNAVAILABLE": "实体存储不可用",
    "ENTITY_LINKING_LOCK_TIMEOUT": "等待实体关联锁超时，本轮未执行",
    "NO_EPISODE": "未生成主记忆，本轮不抽取事实",
    "INFER_DISABLED": "本次写入未启用事实推理",
    "ATOMIC_FACT_DISABLED": "原子事实流水线未启用",
    "SOURCE_ALREADY_WRITTEN": "主记忆已由来源操作写入",
    "PREVIOUS_STEP_FAILED": "前序步骤失败，未执行本阶段",
    "DIRECT_SHARED_UPDATE": "共享记忆直接更新，无需重建事实及实体关联",
    "NO_TARGET": "目标记忆不存在，本次无需删除",
    "DIRECT_ID_LOOKUP": "按ID直接读取，无需融合重排",
    "LIST_QUERY": "列表查询无需融合重排",
    "NO_PENDING_INPUT": "没有待处理素材",
    "ALREADY_IN_PROGRESS": "已有生成任务正在执行，本次未重复派发",
    "NO_VALID_INPUT": "没有有效素材",
    "NO_SELECTED_INPUT": "本轮没有选中的素材",
    "INPUT_CLAIMED_ELSEWHERE": "素材已由其他执行实例领取",
    "SPACE_UNAVAILABLE": "共享空间不存在",
    "EXTRACTION_DISABLED": "共享抽取已关闭",
}


def stage_skip_reason(code):
    """提供阶段未执行原因的稳定代码和可展示说明。

    Args:
        code: 未执行原因代码。

    Returns:
        包含 code、message 的原因对象。
    """
    return {"code": code, "message": STAGE_SKIP_REASONS.get(code, code)}


def skip_stages(stage_keys, reason):
    """记录本分支明确未执行的阶段及原因，保留真实未知状态给缺少证据的流程。

    Args:
        stage_keys: 本分支未执行的阶段标识。
        reason: 未执行原因代码。

    Returns:
        无，提交阶段跳过事件。
    """
    for key in stage_keys:
        with trace_stage(key) as stage:
            stage.finish("SKIPPED", business_result={"reason": stage_skip_reason(reason)})


def skip_missing_stages(stage_keys, reason):
    """在明确停止的分支中，只补记本次Trace从未进入的阶段。

    Args:
        stage_keys: 待确认的阶段标识。
        reason: 未执行原因代码。

    Returns:
        无，仅记录本次尚未进入的阶段。
    """
    observed = seen_stage_keys()
    skip_stages((key for key in stage_keys if key not in observed), reason)


def skip_entity_linking(reason):
    """记录当前事实批次未执行实体关联；更新流程保留外层关联重建阶段。

    Args:
        reason: 本批实体关联未执行的原因代码。

    Returns:
        无，提交阶段和 Span 的跳过事件。
    """
    context = current_trace()
    with trace_step(add_stage("add.enrich"), "add.link_entities", "storage") as (stage, span):
        result = {"reason": stage_skip_reason(reason)}
        abnormal = {"abnormal": {"reasons": ["timeout"]}} if reason == "ENTITY_LINKING_LOCK_TIMEOUT" else {}
        span.finish("SKIPPED", result=result, **abnormal)
        if context is None or context.operation != "update":
            stage.finish("SKIPPED", business_result=result, **abnormal)


def record_entity_timeout():
    """保留调用方等待超时异常，真实后台执行仍由自己的阶段事件收尾。"""
    context = current_trace()
    if context is not None:
        stage = replace(context, stage_key=add_stage("add.enrich"), node_type="STAGE",
                        span_id=context.root_span_id, parent_span_id=context.root_span_id)
        record_context(stage, "RESULT_CONFIRMED", abnormal={"reasons": ["timeout"]})


def model_call(kind: str):
    """为当前阶段内的模型调用准备采集上下文。

    Args:
        kind: 调用类别，embedding 使用独立的 Span 类型。

    Returns:
        活跃阶段的模型 Span 上下文管理器，缺少阶段时返回空上下文。
    """
    context = current_trace()
    if context is None or context.stage_key is None:
        return nullcontext()
    return trace_span(context.stage_key, f"model.{kind}", "embedding" if kind == "embedding" else "model")


def record_root_result(context, result):
    """向当前 Trace 根节点写入已确认的业务结果。

    Args:
        context: 任一当前 Trace 节点的上下文，可为 None。
        result: 业务确认的结果字段字典。

    Returns:
        无，在有效上下文中记录 RESULT_CONFIRMED。
    """
    if context is not None:
        # 持久业务结果挂到当前 Trace 根节点，阶段和 Span 保留各自的执行结果。
        root = replace(context, span_id=context.root_span_id, parent_span_id=None, stage_key=None, node_type="ROOT")
        record_context(root, "RESULT_CONFIRMED", business_result=result)


REVIEW_CLAIM_REASONS = {
    "NO_PENDING_INPUT": "暂无可领取的素材",
    "EXECUTION_IN_PROGRESS": "已有任务正在处理这些素材",
    "RETRY_NOT_DUE": "尚未到下一次重试时间",
    "RETRY_LIMIT_REACHED": "已达到重试次数上限",
    "TARGET_DELETED": "业务对象已删除",
    "STRATEGY_UNAVAILABLE": "画像策略不存在或未启用",
}


def record_unclaimed_review(operation, context, reason, stage, span):
    """记录未领取批次的原因及后续未执行阶段。

    Args:
        operation: summary 或 profile。
        context: 本次入口的 Trace 上下文。
        reason: claim 返回的原因字典，包含 code。
        stage: 当前准备阶段。
        span: 当前领取输入的 Span。

    Returns:
        None，结果写入准备阶段、Span 和入口 Trace。
    """
    code = reason.get("code", "NOT_CLAIMED")
    result = {"claimed": False, "reason": {
        "code": code, "message": REVIEW_CLAIM_REASONS.get(code, "本轮未领取到执行批次"),
    }}
    stage.finish(business_result=result)
    span.finish(result=result)
    following = "generate" if operation == "summary" else "extract"
    root_result = {**result, "skipped_stages": [f"{operation}.{following}", f"{operation}.publish"]}
    if code == "NO_PENDING_INPUT":
        root_result["outcome"] = "NOOP"
        if operation == "summary":
            root_result.update(produced_count=0, write_status="NOT_WRITTEN")
        else:
            root_result.update(added_count=0, updated_count=0)
    record_root_result(context, root_result)


@contextmanager
def storage_stage(stage_key: str, *, applicable: bool = True):
    """汇总一次更新或删除中各存储步骤的实际确认状态。

    Args:
        stage_key: 负责这些存储步骤的业务阶段标识。
        applicable: 该阶段是否适用多存储一致性判断。

    Yields:
        本阶段的存储步骤结果列表，由 storage_step 填充。
    """
    with trace_stage(stage_key) as stage:
        stores = []
        try:
            yield stores
        except BaseException:
            if stores:
                # 前序存储已提交时保留部分完成证据，供入口和阶段回显。
                consistency = "partial" if any(item["effect"] == "COMMITTED" for item in stores) else "unknown"
                result = {"consistency": consistency, "stores": stores}
                set_business_result(**result)
                error = stores[-1].get("error")
                stage.finish("FAILED", business_result=result, **({"error": error} if error else {}))
            raise
        else:
            if stores:
                result = {"consistency": "consistent" if applicable else "not_applicable", "stores": stores}
                set_business_result(**result)
                stage.finish(business_result=result)


_DELETE_RECEIPT_KINDS = {
    "storage.mysql_delete": "source_message", "storage.mysql_write": "target_history",
    "storage.milvus_delete": "target",
}


@contextmanager
def storage_step(stage_key: str, name: str, stores: list, *, dependency: str, action: str, target_kind: str):
    """记录一个存储动作的耗时、影响范围和完成证据。

    Args:
        stage_key: 所属的业务阶段标识。
        name: 动作对应的 Span 名称。
        stores: 由上层阶段维护的存储回执列表。
        dependency: 被调用的存储依赖。
        action: 执行的写入或删除动作。
        target_kind: 受影响的业务对象类别。

    Yields:
        本次存储回执的可写字典，调用方可填 affected_count，退出时追加至 stores。
    """
    fields = {"dependency": dependency, "action": action, "target_kind": target_kind, "required": True}
    with trace_step(stage_key, name, "storage") as (_, span):
        result = {**fields, "affected_count": None}
        try:
            yield result
        except BaseException as exc:
            error = {"type": type(exc).__name__, "code": "CALL_FAILED", "dependency": dependency}
            if isinstance(exc, TimeoutError):
                error.update(type="timeout", code="DEPENDENCY_TIMEOUT")
            if stage_key == "delete.execute" and name in _DELETE_RECEIPT_KINDS:
                from .deletion import observe_delete
                observe_delete(_DELETE_RECEIPT_KINDS[name], failed=True)
            result.update(status="FAILED", effect="UNKNOWN", error=error)
            span.finish("FAILED", result=result, error=error)
            raise
        else:
            result.update(status="SUCCEEDED", effect="NONE" if result["affected_count"] == 0 else "COMMITTED")
            span.finish(result=result)
        finally:
            stores.append(result)


@contextmanager
def dispatch_span(operation, stage, source_kind, source_ref, *, name="execution.accept", trigger_source="manual"):
    """为即将入队的后台业务保存来源关联，并提示入口等待执行。

    Args:
        operation: 应匹配入口的业务操作类别。
        stage: 派发归属的阶段标识。
        source_kind: 后台用于回查的业务来源类型。
        source_ref: 待入队业务记录的稳定 ID。
        name: 派发 Span 名称。
        trigger_source: 派发来源，例如手动触发。

    Yields:
        已登记的派发 Span 句柄，缺少对应入口时为 None。
    """
    context = current_trace()
    if context is None:
        yield None
        if trigger_source == "manual":
            defer_entry(None, operation=operation)
        return
    at_root = context.node_type == "ROOT" or (
        context.node_type == "STAGE" and context.stage_key == stage and context.span_id == context.root_span_id
    )
    if context.operation != operation or not at_root:
        yield None
        return
    with trace_stage(stage):
        # 队列来源与 Span 同步登记，后台领取时可通过已持久化来源恢复链路。
        with trace_span(stage, name, "async_task", queued=True, data={
            "source_kind": source_kind, "source_ref": source_ref,
            "span_scope": "OPERATION", "trigger_source": trigger_source,
        }) as span:
            yield span
            if not span.finished:
                span.defer()
            if trigger_source == "manual":
                defer_entry(span.context.span_id)


@contextmanager
def review_trace(operation, run):
    """为一次摘要或画像领取建立 Worker Trace 并记录输入来源。

    Args:
        operation: 画像或摘要对应的操作类别。
        run: 本次领取的执行记录，含 review_id 和可选的 source_event_ids。

    Yields:
        二元组 (Worker 句柄, 来源上下文与实际来源 ID 的列表)。
    """
    sources = []
    for source_ref in run.get("source_event_ids", ()):
        for context in contexts_for_source(f"{operation}_event", source_ref):
            if (context, source_ref) not in sources:
                sources.append((context, source_ref))
    admission = current_trace()
    if admission is not None and admission.operation != operation:
        admission = None
    first = sources[0] if sources else (admission, None)
    for context, _ in sources:
        record_context(context, "STARTED")
    with trace_worker(operation, first[0], source_ref=first[1] or run.get("review_id"), source_attempt_id=run["review_id"],
                      data={"execution_mode": "async", "trigger_source": "automatic"}) as worker:
        if admission is not None and admission != first[0]:
            link_contexts(admission, worker.context)
        # 认领计入入口准备阶段；Worker 的准备阶段记录为跳过。
        skip_stages((f"{operation}.prepare",), "REVIEW_INPUT_CLAIMED")
        for context, source_ref in sources[1:]:
            link_contexts(context, worker.context, data={
                "source_ref": source_ref, "task_id": source_ref, "source_attempt_id": run["review_id"],
            })
        yield worker, sources


def settle_sources(sources, status):
    """结束一批来源 Span 并尝试结算各自的入口 Trace。

    Args:
        sources: 由来源 Trace 上下文和业务记录 ID 组成的二元组序列。
        status: 根据持久结果确定的终态。

    Returns:
        无，将状态分别写入来源并触发入口完成判断。
    """
    for context, _ in sources:
        finish_context(context, status)
        finish_root_when_sources_complete(context)
