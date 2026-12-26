"""Apply durable events to the corresponding query row."""

from datetime import datetime

TERMINAL = {"SUCCEEDED", "FAILED", "SKIPPED"}
IDENTITY = ("product_id", "trace_id", "node_type", "node_key")


def node_identity(event):
    """从事件构造查询节点的联合主键。

    Args:
        event: 携带产品、Trace、节点类型及阶段或 Span 标识的事件字典。

    Returns:
        由产品 ID、Trace ID、节点类型和节点键组成的元组。阶段键使用 stage_key，其他节点使用 span_id。
    """
    node_type = event["node_type"]
    # 阶段按业务分组归并，根节点和 Span 保留各自的节点标识。
    key = event["stage_key"] if node_type == "STAGE" else event["span_id"]
    return event["product_id"], event["trace_id"], node_type, key


def _timestamp(value):
    """将明细中的 ISO 时间文本转换为可比较的时间对象。

    Args:
        value: ISO 格式字符串、已有时间值或 None。

    Returns:
        解析后的 datetime 或原输入值。
    """
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _new_node(event, root, revision):
    """按首条事件建立待处理查询节点，并继承可用的根操作类型。

    Args:
        event: 首次收到的节点事件。
        root: 同一链路的根节点字典，可为空。
        revision: 节点首次可见的查询版本号。

    Returns:
        填好标识、登记时间及初始状态的节点字典。
    """
    return {
        **dict(zip(IDENTITY, node_identity(event))),
        "request_id": event["request_id"],
        "parent_span_id": event["parent_span_id"],
        "stage_key": event["stage_key"] if event["node_type"] == "SPAN" else None,
        "operation": event["data_json"].get("operation") or (root and root["operation"]),
        "origin_trace_id": None,
        "status": "WAITING",
        "registered_at": event["occurred_at"],
        "start_at": None,
        "end_at": None,
        "duration_ms": None,
        "total_tokens": None,
        "expected_end_at": None,
        "first_seen_revision": revision,
        "detail_json": {},
    }


def _stage_status(node, detail, run_id, kind, at, measured):
    """用单轮事件更新阶段明细，并按全部轮次汇总阶段状态和耗时。

    Args:
        node: 就地更新的阶段查询节点。
        detail: 用于保存各轮开始和结束时间的阶段明细字典。
        run_id: 执行轮次标识。
        kind: STARTED 或该轮终态。
        at: 本次事件发生时间。
        measured: 该轮已测耗时，None 表示缺少计时。

    Returns:
        None。阶段状态及轮次明细写回 node 和 detail。
    """
    if detail.get("failure_category") == "observability_timeout":
        return
    runs = {key: dict(value) for key, value in detail.get("stage_runs", {}).items()}
    run = runs.setdefault(run_id, {})
    if kind == "STARTED":
        run.setdefault("start", at.isoformat())
    else:
        run.setdefault("end", at.isoformat())
        run.setdefault("status", kind)
        run.setdefault("measured", measured is not None)
        if node["node_key"] == "digest.compose":
            run.setdefault("duration_ms", measured)
    detail["stage_runs"] = runs
    starts = [_timestamp(value["start"]) for value in runs.values() if "start" in value]
    node["start_at"] = min(starts, default=node["start_at"])
    # 同一阶段以最早开始时刻为起点，所有执行轮次收尾后才有最终状态。
    if not all("end" in value for value in runs.values()):
        node.update(status="PROCESSING", end_at=None, duration_ms=None)
        return
    statuses = {value["status"] for value in runs.values()}
    status = "FAILED" if "FAILED" in statuses else "SUCCEEDED" if "SUCCEEDED" in statuses else "SKIPPED"
    end = max(_timestamp(value["end"]) for value in runs.values())
    duration = None
    # 各轮起止信息齐全时，用阶段整体的时间跨度作为耗时。
    if len(starts) == len(runs) and node["start_at"] <= end and all(value["measured"] for value in runs.values()):
        duration = int((end - node["start_at"]).total_seconds() * 1000)
    if node["node_key"] == "digest.compose" and all(r.get("duration_ms") is not None for r in runs.values()):
        # 同一次 Worker 中各轮合并串行执行，间隔中的存储时间属于保存阶段。
        duration = sum(r["duration_ms"] for r in runs.values())
    node.update(status=status, end_at=end, duration_ms=duration)


def project(node, event, *, root=None, revision=0):
    """将一条持久事件应用到对应查询节点，处理终态、关联去重及阶段轮次汇总。

    Args:
        node: 已有节点字典，None 表示需要创建节点。
        event: 包含发生时间、事件类型及明细载荷的持久事件。
        root: 同一 Trace 的根节点，用于新节点继承操作类型，可省略。
        revision: 新节点首次出现的查询版本号。

    Returns:
        应用事件后的节点字典。已有节点和其明细均先复制。
    """
    node = dict(node) if node is not None else _new_node(event, root, revision)
    detail = dict(node["detail_json"])
    payload = event["data_json"]
    # 受理或结束事件可能先入库；开始事件补到时同步补齐查询列。
    if node["operation"] is None:
        node["operation"] = payload.get("operation") or detail.get("operation") or (root and root["operation"])
    kind, at = event["event_type"], event["occurred_at"]
    recovered = kind in TERMINAL and detail.get("failure_category") == "observability_timeout"
    if kind == "MONITOR_EXPIRED" or recovered:
        # 观测超时作为历史异常保留，真实结束事件决定节点最终状态。
        abnormal = detail.get("abnormal") or {}
        detail["abnormal"] = {**abnormal, "reasons": sorted(set(abnormal.get("reasons", ())) | {"timeout"})}
    if recovered:
        detail.pop("failure_category", None)
        detail.pop("result", None)
        if detail.get("completeness_reason") == "reconciliation_unknown":
            detail.pop("completeness_reason")
    stage_run_id = payload.get("stage_run_id")
    if kind == "STARTED":
        if node["start_at"] is None:
            node["start_at"] = at
        if node["status"] not in TERMINAL:
            node["status"] = "PROCESSING"
    if kind in {"STARTED", "QUEUED"}:
        node["registered_at"] = min(node["registered_at"], at)
        expected = _timestamp(payload.get("expected_end_at"))
        if expected and node["expected_end_at"] is None:
            node["expected_end_at"] = expected
        for key, value in payload.items():
            if value is not None:
                detail.setdefault(key, value)
    elif kind in TERMINAL or kind == "MONITOR_EXPIRED":
        if node["status"] not in TERMINAL or recovered:
            node["status"] = "FAILED" if kind == "MONITOR_EXPIRED" else kind
            node["end_at"] = at
            # 终态事件可能不带 duration_ms（finish_context/_deadline_event 等作用域外
            # 回执路径）。retrying 或缺值时统一用节点起止时间兜底，避免首条无值终态把
            # duration_ms 永久置空——后续带值的终态走 elif 分支不再补救。
            duration = payload.get("duration_ms")
            if (duration is None or detail.get("execution", {}).get("retrying")) and node["start_at"] is not None:
                duration = max(0, int((at - node["start_at"]).total_seconds() * 1000))
            node["duration_ms"] = duration
            if "execution" in detail:
                detail["execution"] = {**detail["execution"], "retrying": False}
            detail.update({key: value for key, value in payload.items() if key != "duration_ms"})
        elif stage_run_id and kind in TERMINAL and (node["end_at"] is None or at >= node["end_at"]):
            detail.update({key: value for key, value in payload.items() if key != "duration_ms"})
    elif kind in {"RETRY_BOUND", "RETRY_SCHEDULED", "RETRY_STARTED"}:
        detail.update(payload)
        expected = _timestamp(payload.get("expected_end_at"))
        if expected and (node["expected_end_at"] is None or expected > node["expected_end_at"]):
            node["expected_end_at"] = expected
    elif kind == "LINKED":
        # 来源绑定和跨 Trace 关联共用 LINKED，来源字段保存在对应 Span 上。
        if node["node_type"] == "SPAN":
            for key in ("source_kind", "source_ref"):
                if payload.get(key) is not None:
                    detail[key] = payload[key]
        relations = list(detail.get("relations", []))
        # 按关系方向和目标节点去重，兼容同一关联重复上报。
        fields = ("relation_type", "direction", "trace_id", "root_span_id", "origin_span_id", "task_id")
        relation_key = tuple(payload.get(key) for key in fields)
        if payload.get("trace_id") and not any(
            tuple(rel.get(key) for key in fields) == relation_key for rel in relations
        ):
            detail["relations"] = [*relations, payload]
    else:
        detail.update(payload)
    if stage_run_id and node["node_type"] == "STAGE" and kind in TERMINAL | {"STARTED"}:
        _stage_status(node, detail, stage_run_id, kind, at, payload.get("duration_ms"))
    if node["node_type"] == "ROOT":
        node["origin_trace_id"] = detail.get("origin_trace_id")
    if isinstance(detail.get("total_tokens"), int):
        node["total_tokens"] = detail["total_tokens"]
    node["detail_json"] = detail
    return node
