"""Read models for the six public Trace endpoints."""

import base64
import binascii
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
from math import ceil
from urllib.parse import urlencode

from .catalog import OPERATIONS, SPAN_NAMES, STAGE_DESCRIPTIONS, selected_values, stages_for
from .retention import retention_cutoff


ACTIVE = {"WAITING", "PROCESSING"}
MAX_QUERY_WINDOW = timedelta(days=30)


class QueryError(Exception):
    def __init__(self, status, code, detail):
        """初始化 Trace 查询错误，供 API 层生成 HTTP 响应。

        Args:
            status: HTTP 状态码。
            code: 面向调用方的错误码。
            detail: 可返回给调用方的错误说明。

        Returns:
            None。
        """
        super().__init__(detail)
        self.status = status
        self.code = code


def utc_now():
    """读取当前 UTC 时间，用于建立查询时刻。

    Returns:
        带时区标记的 UTC datetime，与 store.utcnow() 一致。
    """
    return datetime.now(timezone.utc)


def iso(value):
    """将查询结果中的时间格式化为 UTC 字符串。

    Args:
        value: 待格式化的时间或可直接返回的值。

    Returns:
        带 Z 后缀的 ISO 8601 字符串。非 datetime 值保持原样。
    """
    if not isinstance(value, datetime):
        return value
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def ms(start, end):
    """计算起止时间之间的整毫秒。

    Args:
        start: 起始时间。
        end: 结束时间。

    Returns:
        向下取整的毫秒数。时间缺失或早于起点时返回 None。
    """
    if start is None or end is None or end < start:
        return None
    return (end - start) // timedelta(milliseconds=1)


def detail(row):
    """读取节点已解析的扩展字段。

    Args:
        row: Trace 节点记录。

    Returns:
        detail_json 字典，缺失时返回空字典。
    """
    return row.get("detail_json") or {}


def registered(row):
    """取得节点登记时间，兼容只记录开始时间的节点。

    Args:
        row: Trace 节点记录。

    Returns:
        登记时间，缺失时取开始时间，均缺失时返回 None。
    """
    return row.get("registered_at") or row.get("start_at")


def root_start(row):
    """取得根节点的实际开始时间，用于计算经过时间。

    Args:
        row: Trace 根节点记录。

    Returns:
        开始时间，缺失时回退至登记时间，均缺失时返回 None。
    """
    return row.get("start_at") or registered(row)


def worker(row):
    """识别后台执行 Trace。

    Args:
        row: 待判定的 Trace 节点记录。

    Returns:
        存在来源 Trace ID 或类型标记为 WORKER 时返回 True。
    """
    return bool(row.get("origin_trace_id")) or detail(row).get("trace_kind") == "WORKER"


def trace_status(row):
    """将根节点状态映射为 Trace 查询状态。

    Args:
        row: Trace 根节点记录。

    Returns:
        SUCCEEDED、FAILED 或 PROCESSING。
    """
    return row["status"] if row["status"] in {"SUCCEEDED", "FAILED"} else "PROCESSING"


def source_fields(d):
    """提取 Span 的业务来源、来源状态和执行信息。

    Args:
        d: 节点已解析的扩展字段字典。

    Returns:
        用于查询回包的来源字段字典。
    """
    source_kind, source_ref = d.get("source_kind"), d.get("source_ref")
    # 已整理的封盒节点从持久结果恢复来源，历史 Trace 可直接查询。
    if d.get("name") == "digest.seal_box" and source_kind in (None, "scene_membox"):
        box_id = (d.get("result") or {}).get("membox_id")
        if box_id:
            source_kind = source_kind or "scene_membox"
            source_ref = source_ref or box_id
    return {
        "source_kind": source_kind,
        "source_ref": source_ref,
        "source_status": d.get("source_status"),
        "source_status_at": iso(d.get("source_status_at")),
        "source_attempt_id": d.get("source_attempt_id"),
        "execution": d.get("execution"),
    }


def raw_span_type(row):
    """读取节点记录的原始 Span 类型。

    Args:
        row: Trace 节点记录。

    Returns:
        Span 类型，缺失时返回 internal。
    """
    return detail(row).get("span_type") or "internal"


def error_for(row):
    """从节点错误中提取允许回显的字段。

    Args:
        row: Trace 节点记录。

    Returns:
        错误字典，包含已有的错误码、类型、描述、依赖和重试信息。缺少结构化错误时为 None。
    """
    error = detail(row).get("error")
    if not isinstance(error, dict):
        return None
    return {
        key: error[key] for key in ("code", "type", "message", "dependency", "retry_count", "retryable") if key in error
    }


def abnormalities(row, now):
    """汇总节点的失败、超时、重试、逾期和状态待确认等异常原因。

    Args:
        row: 待判定的 Trace 节点记录。
        now: 本次查询的 UTC 时刻，用于判断截止时间。

    Returns:
        去重后的异常原因集合。
    """
    d = detail(row)
    reasons = set((d.get("abnormal") or {}).get("reasons", ()))
    error = error_for(row) or {}
    if row["status"] == "FAILED":
        reasons.add("failure")
    if error.get("type") == "timeout":
        reasons.add("timeout")
    if row["status"] in ACTIVE:
        if (d.get("execution") or {}).get("retrying"):
            reasons.add("retrying")
        if row.get("expected_end_at") and row["expected_end_at"] <= now:
            reasons.add("overdue")
    if unconfirmed(row):
        reasons.add("indeterminate")
    return reasons


def unconfirmed(row):
    """判断节点是否因观测超时或观测不可用而缺少确认。

    Args:
        row: Trace 节点记录。

    Returns:
        观测结果未确认时返回 True。
    """
    return detail(row).get("failure_category") in {"observability_timeout", "observability_unavailable"}


def matched(reasons):
    """将异常原因转换成列表过滤和详情回显共用的结构。

    Args:
        reasons: 异常原因可迭代对象。

    Returns:
        含 matched 和排序后的 reasons 的字典。
    """
    return {"matched": bool(reasons), "reasons": sorted(reasons)}


def time_quality(row, offset):
    """读取或推导节点耗时及时间偏移的可信状态。

    Args:
        row: 含耗时、状态及可选时间质量记录的节点。
        offset: 相对根节点的毫秒偏移或 None。

    Returns:
        含 duration、offset 和 reason 的字典。
    """
    d = detail(row)
    if "time_quality" in d:
        return d["time_quality"]
    duration = "verified" if row.get("duration_ms") is not None else "unknown"
    reason = None
    if duration == "unknown":
        reason = "in_progress" if row["status"] in ACTIVE else "not_observed"
    return {"duration": duration, "offset": "verified" if offset is not None else "unknown", "reason": reason}


def model_name_from(items):
    """从用量明细提取展示用模型名称，供前端 model_usage.model_name 直接取值。

    Args:
        items: 已格式化的用量明细列表，每项含 model 字段。

    Returns:
        去重后的模型名称，多个模型按首次出现顺序逗号拼接；无可用模型时为 None。
    """
    names = []
    seen = set()
    for item in items or ():
        model = item.get("model") if isinstance(item, dict) else None
        if model and model not in seen:
            seen.add(model)
            names.append(model)
    return ", ".join(names) if names else None


def model_usage(row):
    """格式化节点的模型用量，区分已采集、估算、等待、缺失和不适用。

    Args:
        row: 含模型用量或模型属性的 Trace 节点记录。

    Returns:
        含用量状态、明细及可选估算明细的字典。
    """
    d = detail(row)
    usage = d.get("model_usage")
    if isinstance(usage, dict):
        items = [usage_item(item) for item in usage.get("items", ())]
        result = {
            "status": usage["status"],
            "items": items,
            "model_name": model_name_from(items),
        }
        if usage.get("estimated_items"):
            result["estimated_items"] = [usage_item(item, "estimated") for item in usage["estimated_items"]]
        return result
    if raw_span_type(row) not in {"model", "embedding"}:
        return {"status": "not_applicable", "items": [], "model_name": None}
    status = "pending" if row["status"] in ACTIVE else "missing"
    attributes = d.get("attributes") or {}
    model = attributes.get("model") or d.get("model")
    kind = "embedding" if raw_span_type(row) == "embedding" else attributes.get("model_kind") or "chat"
    items = [usage_item({"model": model, "kind": kind}, "missing")] if model and status == "missing" else []
    return {"status": status, "items": items, "model_name": model or None}


def usage_item(value, source=None):
    """统一模型用量字段并推导可计算的来源和总量。

    Args:
        value: 原始用量记录，含模型类型、来源及 Token 数。
        source: 显式来源，缺失时使用记录中的来源。

    Returns:
        单条模型用量字典。
    """
    kind = value.get("kind") or "chat"
    source = source or value.get("source") or value.get("token_source") or "missing"
    provenance = value.get("provenance")
    if provenance is None:
        if source == "actual":
            provenance = "embedding_usage_event" if kind == "embedding" else "provider_response"
        else:
            provenance = "local_estimate" if source == "estimated" else "unknown"
    input_tokens, output = value.get("input_tokens"), value.get("output_tokens")
    total = value.get("total_tokens")
    if total is None and input_tokens is not None:
        if kind == "embedding":
            total = input_tokens
        elif output is not None:
            total = input_tokens + output
    return {
        "kind": kind,
        "model": value.get("model"),
        "source": source,
        "provenance": provenance,
        "input_tokens": input_tokens,
        "output_tokens": output,
        "total_tokens": total,
        "cache_hit_tokens": value.get("cache_hit_tokens"),
        "cache_miss_tokens": value.get("cache_miss_tokens"),
    }


def unique_model_rows(trace_id, rows):
    """按调用 ID 去重模型和向量化节点，优先保留当前 Trace 的记录。

    Args:
        trace_id: 当前 Trace ID。
        rows: 当前 Trace 和关联执行的节点记录。

    Yields:
        用于 Token 计算的去重节点。
    """
    # 列表排序和详情汇总共用去重顺序。同一 call_id 优先取当前 Trace 的记录。
    candidates = sorted(
        (row for row in rows if raw_span_type(row) in {"model", "embedding"}),
        key=lambda row: (
            row["trace_id"] != trace_id, row["trace_id"], row["node_type"] != "ROOT", row["node_key"],
        ),
    )
    seen = set()
    for row in candidates:
        d = detail(row)
        identity = (d.get("attributes") or {}).get("call_id") or d.get("call_id") or (row["trace_id"], row["node_key"])
        if identity in seen:
            continue
        seen.add(identity)
        yield row


def root_usage(root, spans):
    """汇总可见模型节点的用量和 Token 总数。按模型类型、名称和来源聚合实际用量，估算明细单独回显。

    Args:
        root: 当前 Trace 根节点，无模型节点时使用其用量和总数。
        spans: 当前 Trace 和关联执行的可见节点。

    Returns:
        二元组 (模型用量, Token 总数)。有参与调用缺少总量时总数为 None。
    """
    candidates = list(unique_model_rows(root["trace_id"], spans))
    if not candidates:
        return model_usage(root), root.get("total_tokens")

    items = {}
    # 估算值单独回显。排序用的总量要求参与汇总的调用均已记录用量。
    estimates = []
    states = set()
    total = 0
    complete_total = True
    fields = ("input_tokens", "cache_hit_tokens", "cache_miss_tokens", "output_tokens", "total_tokens")
    for row in candidates:
        usage = model_usage(row)
        states.add(usage["status"])
        estimates.extend(usage.get("estimated_items") or [])
        value = row.get("total_tokens")
        if value is None:
            complete_total = False
        else:
            total += value
        for source in usage.get("items") or []:
            key = tuple(source.get(field) for field in ("kind", "model", "source", "provenance"))
            if key not in items:
                items[key] = dict(source)
                continue
            existing = items[key]
            for field in fields:
                left, right = existing.get(field), source.get(field)
                existing[field] = left + right if left is not None and right is not None else None
    status = next(iter(states)) if len(states) == 1 else "partial"
    aggregated = list(items.values())
    result = {"status": status, "items": aggregated, "model_name": model_name_from(aggregated)}
    if estimates:
        result["estimated_items"] = estimates
    return result, total if complete_total else None


# update/delete 的业务结果只回显计数，不暴露一致性、处理数量和存储明细。
_BUSINESS_RESULT_WHITELIST = {"delete": ("deleted_count",), "update": ("updated_count",)}


def business_result_for(operation, business):
    """按操作类型过滤业务结果展示字段。

    Args:
        operation: 当前 Trace 的业务操作类型。
        business: 原始业务结果字典，可为 None。

    Returns:
        过滤后的业务结果字典；非 update/delete 操作原样返回；白名单字段全缺时为 None。
    """
    if not business or operation not in _BUSINESS_RESULT_WHITELIST:
        return business
    keys = _BUSINESS_RESULT_WHITELIST[operation]
    filtered = {key: business[key] for key in keys if key in business}
    return filtered or None


def _merge_business_results(results):
    """合并多个 Worker 的业务结果，供入口回显聚合关联执行的产出。

    数字字段累加（保持 add 的 added/updated/deleted/noop 等计数口径一致）；
    非数字字段（list/str/dict 等，如 skipped_stages）保留首次出现的值，避免
    异构口径相互覆盖。单结果原样返回。

    Args:
        results: 各 Worker 的 business_result 字典列表。

    Returns:
        合并后的业务结果字典。
    """
    if not results:
        return None
    if len(results) == 1:
        return results[0]
    merged = {}
    keys = []
    seen = set()
    for r in results:
        if not isinstance(r, dict):
            continue
        for key in r:
            if key not in seen:
                seen.add(key)
                keys.append(key)
    for key in keys:
        values = [r.get(key) for r in results if isinstance(r, dict) and key in r]
        if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            merged[key] = sum(values)
        else:
            merged[key] = values[0]
    return merged


def span_payload(row, root, now, *, with_offset=False, with_attributes=False):
    """将根节点或 Span 转成统一响应结构。

    Args:
        row: 待转换的根节点或 Span 记录。
        root: 该节点所属的 Trace 根节点。
        now: 用于计算经过时间和判断超期的 UTC 时刻。
        with_offset: 为 True 时回显相对根节点的毫秒偏移。
        with_attributes: 为 True 时回显模型或向量化 Span 的专属属性。

    Returns:
        Span 详情字典，包含标识、来源、执行状态、耗时、用量及异常。
    """
    d = detail(row)
    elapsed = ms(registered(row), now) if row["status"] in ACTIVE else None
    offset = ms(root.get("start_at"), row.get("start_at")) if with_offset else None
    name = d.get("name") or "memory." + root["operation"]
    label = d.get("business_name") or SPAN_NAMES.get(name)
    if row["node_type"] == "ROOT":
        label = label or OPERATIONS.get(root["operation"], {}).get("name")
    payload = {
        "trace_id": row["trace_id"],
        "root_span_id": root["node_key"],
        "request_id": root["request_id"],
        "span_id": row["node_key"],
        "parent_span_id": row.get("parent_span_id"),
        "span_scope": d.get("span_scope")
        or ("ATTEMPT" if raw_span_type(row) in {"model", "embedding"} else "OPERATION"),
        "required": d.get("required", True),
        "pending_since_at": iso(registered(row)),
        "queue_ms": ms(registered(row), row.get("start_at")),
        **source_fields(d),
        "operation": root["operation"],
        "stage_key": row.get("stage_key"),
        "span_type": raw_span_type(row),
        "name": name,
        "business_name": label,
        "description": d.get("description") or label,
        "status": row["status"],
        "start_at": iso(row.get("start_at")),
        "end_at": iso(row.get("end_at")),
        "duration_ms": row.get("duration_ms"),
        "elapsed_ms": elapsed,
        "total_tokens": row.get("total_tokens"),
        "model_usage": model_usage(row),
        "result": d.get("result"),
        "error": error_for(row),
        "abnormal": matched(abnormalities(row, now)),
        "time_quality": time_quality(row, offset),
    }
    if with_offset:
        payload["offset_ms"] = offset if payload["time_quality"]["offset"] == "verified" else None
    if with_attributes and raw_span_type(row) in {"model", "embedding"}:
        attributes = d.get("attributes") or {}
        fields = ["model_role", "model", "call_id", "attempt_no"]
        if raw_span_type(row) == "embedding":
            fields.extend(("input_count", "vector_dimension", "batch_size"))
        payload["attributes"] = {key: attributes.get(key, d.get(key)) for key in fields}
        payload["attributes"]["invocation_id"] = (
            attributes.get("invocation_id") or d.get("invocation_id") or row["node_key"]
        )
        if raw_span_type(row) == "model":
            payload["attributes"]["model_kind"] = attributes.get("model_kind") or (
                "rerank" if d.get("name") == "model.rerank" else "chat"
            )
    return payload


def node_order(row):
    """生成节点的稳定排序键。

    Args:
        row: Trace 节点记录。

    Returns:
        三元组 (登记时间, Trace ID, 节点键)，时间缺失时使用 datetime.min。
    """
    return (registered(row) or datetime.min, row["trace_id"], row["node_key"])


def attempt_sources(row):
    """读取一次后台执行承接的逻辑任务标识。

    Args:
        row: Worker 根节点，含可选的来源关联记录。

    Yields:
        按任务 ID、来源引用、来源 Span ID、Trace ID 的优先顺序取出的标识。
    """
    records = row.get("_source_links") or (detail(row),)
    for data in records:
        yield data.get("task_id") or data.get("source_ref") or data.get("origin_span_id") or row["trace_id"]


def latest_attempts(root, linked):
    """选取与入口操作一致的每个任务的最新 Worker 尝试，并按 Trace ID 去重。

    Args:
        root: 入口 Trace 根节点。
        linked: 关联 Worker 根节点。

    Returns:
        每个逻辑任务的最新 Worker 尝试所组成的列表。
    """
    # 每个来源有独立序号，一次 Worker 可同时承接多个来源。
    attempts = {}
    orders = {}
    for row in linked:
        if row["operation"] != root["operation"] or not worker(row):
            continue
        records = row.get("_source_links") or (detail(row),)
        for source in records:
            task = source.get("task_id") or source.get("source_ref") or source.get("origin_span_id") or row["trace_id"]
            number = source.get("attempt_no", detail(row).get("attempt_no"))
            order = (number if isinstance(number, int) else 0, node_order(row))
            if task not in orders or order > orders[task]:
                attempts[task] = row
                orders[task] = order
    return list({row["trace_id"]: row for row in attempts.values()}.values())


def paged(rows, page, size):
    """对完成排序的结果按页截取。

    Args:
        rows: 支持切片的结果序列。
        page: 从 1 开始的页码。
        size: 每页条数。

    Returns:
        当前页切片，超过结果范围时为空。
    """
    return rows[(page - 1) * size : page * size]


def sort_rows(rows, attr, order):
    """按指定字段稳定排序，Trace ID 和 Span ID 用于相同值下的固定顺序。

    Args:
        rows: 待排序的行字典。
        attr: 排序字段。
        order: 排序方向，desc 表示降序。

    Returns:
        排序后的新列表，排序值缺失的记录放在末尾。
    """
    stable = sorted(rows, key=lambda row: (row["trace_id"], row.get("span_id", "")))
    values = [row for row in stable if row[attr] is not None]
    missing = [row for row in stable if row[attr] is None]
    return sorted(values, key=lambda row: row[attr], reverse=order == "desc") + missing


def list_links(path, count, page, size, start, end):
    """生成列表计数及保留原始查询窗口的翻页链接。

    Args:
        path: 列表 API 路径。
        count: 命中总数。
        page: 当前页码。
        size: 每页条数。
        start: 查询窗口起点。
        end: 查询窗口终点。

    Returns:
        含 count、next、previous 的字典，无对应页时链接为 None。
    """
    # 翻页链接携带已确定的时间窗口，后续请求沿用首次查询的边界。
    def address(number):
        """生成指定页的列表地址。

        Args:
            number: 目标页码。

        Returns:
            带页码、每页条数和查询窗口的相对地址。
        """
        return (
            path
            + "?"
            + urlencode(
                {
                    "page": number,
                    "page_size": size,
                    "time_start": iso(start),
                    "time_end": iso(end),
                }
            )
        )

    return {
        "count": count,
        "next": address(page + 1) if page * size < count else None,
        "previous": address(page - 1) if page > 1 and count else None,
    }


def trace_url(trace_id, *, stage=None, span=None):
    """生成带可选阶段或 Span 定位条件的 Trace 详情链接。

    Args:
        trace_id: 目标 Trace ID。
        stage: 可选的目标阶段键。
        span: 可选的目标 Span ID。

    Returns:
        可供 API 调用的相对链接。
    """
    arguments = {key: value for key, value in (("focus_stage", stage), ("focus_span", span)) if value}
    path = f"/v1/traces/{trace_id}/"
    return path + ("?" + urlencode(arguments) if arguments else "")


def rate(numerator, denominator):
    """计算事件比例。

    Args:
        numerator: 命中数。
        denominator: 样本总数。

    Returns:
        数值比例，分母为零时返回 None。
    """
    return numerator / denominator if denominator else None


def distribution(samples, minimum):
    """计算有效耗时样本的平均值和 P95。

    Args:
        samples: 耗时样本，缺失值 None 从统计中排除。
        minimum: 判定样本充足的最小数量。

    Returns:
        含平均值、P95、样本数及样本是否充足的字典。
    """
    values = sorted(value for value in samples if value is not None)
    count = len(values)
    return {
        "avg_ms": sum(values) / count if count else None,
        "p95_ms": values[ceil(0.95 * count) - 1] if count else None,
        "sample_count": count,
        "sample_status": "unavailable" if not count else "available" if count >= minimum else "insufficient",
    }


def union_ms(rows, now):
    """计算多个节点执行时间区间的并集长度，重叠时间只计一次。

    Args:
        rows: 含开始及可选结束时间的 Trace 节点记录。
        now: 本次采样时刻，作为当前未结束区间的终点。

    Returns:
        覆盖时长，单位为毫秒。无开始时间时返回 None。
    """
    # 并行 Span 的活跃时段取并集，进行中的节点以本次读快照时刻为区间终点。
    intervals = sorted((row["start_at"], row.get("end_at") or now) for row in rows if row.get("start_at"))
    if not intervals:
        return None
    left, right = intervals[0]
    total = 0
    for start, end in intervals[1:]:
        if start > right:
            total += ms(left, right) or 0
            left = start
        right = max(right, end)
    return total + (ms(left, right) or 0)


def window(start, end, now, pinned_start=None, pinned_end=None):
    """确定并校验查询时间范围，以带时区标记的 UTC 时间用于存储读写。

    Args:
        start: 请求的起始时间，可为空。
        end: 请求的结束时间，可为空，与 start 成对传入。
        now: 本次查询时刻，默认窗口为该时刻之前 24 小时。
        pinned_start: 翻页链接保留的窗口起点。
        pinned_end: 翻页链接保留的窗口终点。

    Returns:
        二元组 (起始时间, 结束时间)。

    Raises:
        QueryError: 起止时间缺少一端、起点晚于终点或范围超过 30 天时返回 400。
    """
    if start is None and end is None:
        start, end = (pinned_start, pinned_end) if pinned_start is not None else (now - timedelta(days=1), now)
    if start is None or end is None:
        raise QueryError(400, "INVALID_ARGUMENT", "time_start and time_end must be provided together")
    start = start.astimezone(timezone.utc) if start.tzinfo is not None else start.replace(tzinfo=timezone.utc)
    end = end.astimezone(timezone.utc) if end.tzinfo is not None else end.replace(tzinfo=timezone.utc)
    if start > end or end - start > MAX_QUERY_WINDOW:
        raise QueryError(400, "INVALID_ARGUMENT", "Invalid time window")
    return start, end


class TraceQuery:
    def __init__(self, reader, now=None):
        """初始化单次 Trace 查询的时间窗口、节点缓存和待整理事件计数。

        Args:
            reader: 读取某个产品查询快照的存储读取器。
            now: 可选 UTC 查询时刻，默认使用读取器时间或当前时间。

        Returns:
            None。
        """
        self.reader = reader
        self.now = now or getattr(reader, "now", None) or utc_now()
        self.retention_cutoff = retention_cutoff(self.now)
        self.rows = {}
        self.roots = {}
        self.loaded = set()
        self.checked_origins = set()
        self.pending_by_trace = {}

    def within_retention(self, row):
        """判断节点是否仍处于查询保留期。

        Args:
            row: 待判定的节点记录。

        Returns:
            已登记、未过保留截止且未进入清理状态时为 True。
        """
        start = registered(row)
        return start is not None and self.retention_cutoff <= start and not detail(row).get("purging")

    def load(self, trace_ids):
        """批量加载尚未读取的 Trace，并登记根节点和子节点。

        Args:
            trace_ids: 待加载的 Trace ID 可迭代对象。

        Returns:
            None，结果写入本次查询缓存。
        """
        missing = set(trace_ids) - self.loaded
        if not missing:
            return
        for row in self.reader.read_rows(trace_ids=sorted(missing)):
            trace_id = row["trace_id"]
            self.rows.setdefault(trace_id, []).append(row)
            if row["node_type"] == "ROOT":
                self.roots[trace_id] = row
        self.loaded.update(missing)

    def visible_root(self, trace_id):
        """读取通过保留期和来源关系校验的 Trace 根节点。

        Args:
            trace_id: 要读取的 Trace ID。

        Returns:
            可见的根节点。节点或其来源入口不可见时返回 None。
        """
        self.load([trace_id])
        root = self.roots.get(trace_id)
        if root is None or not self.within_retention(root):
            return None
        origin = root.get("origin_trace_id")
        if origin:
            # Worker 的可见性同时受自身和业务入口的保留状态约束。
            self.load_origins([root])
            entry = self.roots.get(origin)
            if entry is None or not self.within_retention(entry):
                return None
        return root

    def load_origins(self, roots):
        """批量补读 Worker 所关联的入口根节点。

        Args:
            roots: 可能持有来源 Trace ID 的根节点。

        Returns:
            None，入口根节点和已查标识写入查询缓存。
        """
        origins = {row["origin_trace_id"] for row in roots if row.get("origin_trace_id")}
        missing = origins - self.roots.keys() - self.loaded - self.checked_origins
        if missing:
            rows = self.reader.read_rows(node_types=["ROOT"], trace_ids=sorted(missing))
            self.roots.update((row["trace_id"], row) for row in rows)
            self.checked_origins.update(missing)

    def spans(self, trace_id):
        """从本次查询缓存读取某条 Trace 的 Span。

        Args:
            trace_id: 所属 Trace ID。

        Returns:
            已加载的 Span 列表。
        """
        return [row for row in self.rows.get(trace_id, ()) if row["node_type"] == "SPAN"]

    def worker_roots(self, trace_ids):
        """从来源入口批量读取保留期内的 Worker 根节点。

        Args:
            trace_ids: 查询 Worker 时匹配的来源入口 Trace ID 集合。

        Returns:
            通过可见性校验的 Worker 根节点列表。
        """
        if not trace_ids:
            return []
        rows = self.reader.read_rows(node_types=["ROOT"], origin_trace_ids=sorted(trace_ids))
        self.load(row["trace_id"] for row in rows)
        self.load_origins(rows)
        return [row for row in rows if self.visible_root(row["trace_id"])]

    def workers_by_entry(self, roots, *, with_spans=True, source_nodes=None, include_workers=False):
        """合并 Worker 根节点的来源与入口的显式执行关联。

        Args:
            roots: 本次查询涉及的入口及 Worker 根节点，使用入口作为关联起点。
            with_spans: 为 True 时一并缓存匹配 Worker 的节点。
            source_nodes: 可选的按入口 Trace ID 索引的来源节点，缺省时使用已缓存的 Span。

        Returns:
            以入口 Trace ID 为键的 Worker 列表映射，每项保留该入口对应的来源关联。
        """
        selected = {root["trace_id"]: root for root in roots if include_workers or not worker(root)}
        grouped = defaultdict(list)
        if not selected:
            return grouped

        # 直接归属从 Worker 根节点读取，合并执行或补偿重试通过入口记录的关联记录补齐。
        by_entry = defaultdict(dict)
        workers = {}
        for row in self.reader.read_rows(node_types=["ROOT"], origin_trace_ids=sorted(selected)):
            workers[row["trace_id"]] = row
            by_entry[row["origin_trace_id"]][row["trace_id"]] = []
        for trace_id, root in selected.items():
            spans = source_nodes[trace_id] if source_nodes is not None else self.spans(trace_id)
            for node in (root, *spans):
                for link in detail(node).get("relations") or ():
                    target = link.get("trace_id")
                    if target and link.get("direction") == "OUTBOUND" and link.get("relation_type") == "EXECUTION_ATTEMPT":
                        by_entry[trace_id].setdefault(target, []).append(link)

        unresolved = {target for targets in by_entry.values() for target in targets} - workers.keys()
        if unresolved:
            workers.update(
                (row["trace_id"], row)
                for row in self.reader.read_rows(node_types=["ROOT"], trace_ids=sorted(unresolved))
            )
        for trace_id, root in selected.items():
            self.roots.setdefault(trace_id, root)
        self.load_origins(workers.values())
        visible = {}
        for trace_id, row in workers.items():
            if not worker(row) or not self.within_retention(row):
                continue
            origin_id = row.get("origin_trace_id")
            origin = self.roots.get(origin_id)
            if not origin_id or (origin and self.within_retention(origin)):
                visible[trace_id] = row
        if with_spans:
            self.load(visible)
        for entry, targets in by_entry.items():
            # 同一个 Worker 可关联多个入口，各自保留该入口的任务来源以统计重试。
            grouped[entry].extend(
                dict(visible[target], _source_links=links)
                for target, links in targets.items() if target in visible
            )
        return grouped

    def downstream_trace_ids(self, entry_ids):
        """沿执行尝试和来源关系递归展开入口对应的 Trace。

        Args:
            entry_ids: 展开关系所用的入口 Trace ID。

        Returns:
            二元组 (可见 Trace ID 集合, 已有关联但根节点未查到的 Trace ID 集合)。
        """
        # 沿执行边和来源边逐层展开。待整理的 Trace 单独保留，供精确查询判断等待状态。
        selected = set(entry_ids)
        frontier = selected.copy()
        unprojected = set()
        while frontier:
            self.load(frontier)
            linked = {row["trace_id"] for row in self.worker_roots(frontier)}
            linked.update(
                link["trace_id"]
                for trace_id in frontier
                for node in self.rows.get(trace_id, ())
                if node["node_type"] in {"ROOT", "SPAN"}
                for link in detail(node).get("relations", ())
                if link.get("direction") == "OUTBOUND"
                and link.get("relation_type") in {"EXECUTION_ATTEMPT", "SOURCE"}
                and link.get("trace_id")
            )
            self.load(linked - selected)
            self.load_origins(self.roots[trace_id] for trace_id in linked if trace_id in self.roots)
            unprojected.update(linked - self.roots.keys())
            frontier = {trace_id for trace_id in linked - selected if self.visible_root(trace_id)}
            selected.update(frontier)
        return selected, unprojected

    def pending(self, **filters):
        """读取待整理事件，并更新本次查询缓存中的延迟计数。

        Args:
            **filters: 透传给存储读取器的筛选参数，如 trace_ids。

        Returns:
            含待处理数量、最早事件时间及按 Trace 汇总信息的存储结果。
        """
        result = self.reader.pending(**filters)
        self.pending_by_trace.update(result.get("by_trace") or {})
        if not result.get("by_trace") and len(filters.get("trace_ids", ()) or ()) == 1:
            self.pending_by_trace[filters["trace_ids"][0]] = result["count"]
        return result

    def metadata(self, rows, pending):
        """构造查询时刻、视图更新时刻和整理延迟。

        Args:
            rows: 用于确定最近更新时间的节点记录。
            pending: 待整理事件摘要，用于计算从最早待处理事件至查询时刻的毫秒数。

        Returns:
            含 as_of、query_updated_at、query_lag_ms 的字典。
        """
        latest = max((r["updated_at"] for r in rows if r.get("updated_at")), default=None)
        oldest = pending.get("oldest_at")
        return {
            "as_of": iso(self.now),
            "query_updated_at": iso(latest),
            "query_lag_ms": ms(oldest, self.now) if oldest is not None else 0,
        }

    def find_roots(self, filters, start, end, *, spans=False):
        """根据 Trace ID、请求号、窗口及状态匹配可见根节点。Span 查询可展开入口的下游执行。

        Args:
            filters: 精确 ID、操作类型及状态等筛选条件。
            start: 查询窗口起点（含）。
            end: 查询窗口终点（不含）。
            spans: 为 True 时允许匹配 Worker，按请求号查询时展开入口关系。

        Returns:
            二元组 (根节点列表, 待整理事件摘要)。

        Raises:
            QueryError: 精确 ID 条件冲突时返回 400，已登记但待整理时返回 503。
        """
        if filters.exact_id and (filters.trace_id or filters.request_id):
            raise QueryError(400, "TRACE_FILTER_CONFLICT", "exact_id conflicts with trace_id or request_id")
        if start == end:
            return [], {}
        exact = filters.exact_id
        request_id = filters.request_id or exact
        trace_id = filters.trace_id
        # 通用 ID 同时尝试匹配请求号与符合格式的 Trace ID，由候选集合统一去重。
        if exact and len(exact) == 32 and all(letter in "0123456789abcdef" for letter in exact):
            trace_id = exact
        trace_ids = [trace_id] if trace_id else None
        direct = request_id is None or (exact is not None and trace_id is not None)
        candidates = set()
        pending_linked = set()
        if request_id:
            request_roots = self.reader.read_rows(
                node_types=["ROOT"], request_id=request_id,
                start_at=None if spans else start, end_at=None if spans else end,
            )
            entry_ids = {
                row["trace_id"] for row in request_roots if not worker(row) and self.within_retention(row)
            }
            # 按请求号查 Span 时先展开业务入口的关系，再以各 Trace 的登记时间套用查询窗口。
            if spans:
                matches, unprojected = self.downstream_trace_ids(entry_ids)
                if filters.trace_id:
                    unprojected.intersection_update(trace_ids)
                if unprojected:
                    pending_linked = self.reader.pending_roots(
                        start, end, trace_ids=sorted(unprojected), operation=filters.operation,
                    )
                candidates.update(matches)
            else:
                candidates.update(entry_ids)
            if filters.trace_id:
                candidates.intersection_update(trace_ids)
        if direct:
            candidates.update(
                row["trace_id"] for row in self.reader.read_rows(
                    node_types=["ROOT"], trace_ids=trace_ids, start_at=start, end_at=end,
                )
                if spans or trace_ids or not worker(row)
            )
        self.load(candidates)
        self.load_origins(self.roots[trace_id] for trace_id in candidates if trace_id in self.roots)
        roots = []
        visible_ids = []
        operations = selected_values(filters.operation)
        statuses = selected_values(filters.status)
        for trace_id in candidates:
            root = self.visible_root(trace_id)
            if root is None or not start <= registered(root) < end:
                continue
            visible_ids.append(trace_id)
            if operations and root["operation"] not in operations:
                continue
            if statuses and trace_status(root) not in statuses:
                continue
            roots.append(root)
        if not visible_ids:
            waiting = set(pending_linked)
            if request_id:
                waiting.update(self.reader.pending_roots(
                    start, end, request_id=request_id,
                    trace_ids=[filters.trace_id] if filters.trace_id else None,
                    entry_only=True, operation=filters.operation,
                ))
            if direct and trace_ids:
                waiting.update(self.reader.pending_roots(start, end, trace_ids=trace_ids, operation=filters.operation))
            self.load(waiting)
            if waiting - self.roots.keys():
                raise QueryError(503, "TRACE_QUERY_UNAVAILABLE", "Accepted Trace is still being prepared for querying")
        tracked_ids = sorted(set(visible_ids) | pending_linked)
        return roots, self.pending(trace_ids=tracked_ids) if tracked_ids else {}

    def span_result(self, row, root, linked, **options):
        """根 Span 汇总当前 Trace 及关联 Worker 的模型调用，普通 Span 使用自身用量。"""
        result = span_payload(row, root, self.now, **options)
        if row["node_type"] == "ROOT":
            nodes = [root, *self.spans(root["trace_id"])]
            for attempt in linked:
                nodes.extend(self.spans(attempt["trace_id"]))
            result["model_usage"], result["total_tokens"] = root_usage(root, nodes)
        return result

    def _inherited_business_result(self, worker_root):
        """从直接 Worker 的子 Worker（如 EventLog 抽取层）继承业务结果。

        v3 add 的 input_operation 承接层（manager._run_task）早返回 episode，不写
        business_result；事实计数由其派发的 EventLog Worker 写入。入口回显时沿
        OUTBOUND 关系穿透到该子 Worker 取计数。

        Args:
            worker_root: 直接 Worker 根节点，business_result 已为 None。

        Returns:
            子 Worker 的 business_result；无成功子 Worker 或无可继承值时为 None。
        """
        # workers_by_entry 过滤掉 Worker 节点，这里直接按 origin_trace_id 查子 Worker。
        children = self.reader.read_rows(
            node_types=["ROOT"], origin_trace_ids=[worker_root["trace_id"]]
        )
        self.load_origins(children)
        results = []
        for child in children:
            if child.get("origin_trace_id") != worker_root["trace_id"]:
                continue
            if not self.within_retention(child) or child["status"] != "SUCCEEDED":
                continue
            value = detail(child).get("business_result")
            # 只继承含事实计数的 EventLog Worker 结果，排除补偿重跑等异构 business_result
            #（如 {failure_id, facts_persisted}），避免口径混淆。
            if isinstance(value, dict) and "added_count" in value:
                results.append(value)
        if not results:
            return None
        # 多个 EventLog 子 Worker（多策略 fan-out）时合并计数，保持与入口口径一致。
        return _merge_business_results(results)

    def root_summary(self, root, linked):
        """汇总根节点状态、完整性、业务结果、关联执行和用量。

        Args:
            root: 当前 Trace 根节点。
            linked: 该入口关联的可见 Worker 根节点。

        Returns:
            入口或 Worker 的 Trace 摘要字典。
        """
        d = detail(root)
        trace_id = root["trace_id"]
        nodes = [root, *self.spans(trace_id)]
        linked_nodes = [span for item in linked for span in self.spans(item["trace_id"])]
        reasons = set().union(*(abnormalities(row, self.now) for row in [*nodes, *linked, *linked_nodes]))
        usage, total_tokens = root_usage(root, nodes + linked_nodes)
        revision = int(d.get("query_revision") or 0)
        pending = self.pending_by_trace.get(trace_id, 0)
        summary = None
        if linked:
            linked_real = [*linked, *linked_nodes]
            summary = {
                "worker_trace_count": len(linked),
                "span_count": len(linked_real),
                "error_span_count": sum(node["status"] == "FAILED" for node in linked_real),
            }
        recovery = d.get("completeness_reason")
        # 待处理事件标记查询延迟，事件齐备后以采集或恢复状态确定完整性。
        if pending:
            completeness, reason = "DELAYED", "query_pending"
        elif recovery in {"reconciliation_unknown", "capture_gap"} or unconfirmed(root):
            completeness, reason = "PARTIAL", recovery or "reconciliation_unknown"
        elif recovery == "recovered":
            completeness, reason = "RECOVERED", recovery
        else:
            completeness, reason = "COMPLETE", None
        mode = d.get("execution_mode") or ("async" if linked or worker(root) else "sync")
        progress = self.execution_progress(nodes[1:], linked) if mode == "async" and not worker(root) else None
        business = d.get("business_result")
        attempts = latest_attempts(root, linked)
        # 入口自身不写业务结果时，从成功的关联 Worker 补齐。单 Worker 直接取（必要时
        # 穿透到子 Worker），多 Worker 合并各产出（数字累加、异构字段保留首次值）。
        if business is None and root["status"] == "SUCCEEDED":
            succeeded = [a for a in attempts if a["status"] == "SUCCEEDED"]
            parts = []
            for attempt in succeeded:
                value = detail(attempt).get("business_result")
                # 直接 Worker（如 input_operation 承接层）早返回时不写 business_result，
                # 沿其 OUTBOUND 关系穿透到子 Worker（EventLog 抽取层）取事实计数。
                if value is None:
                    value = self._inherited_business_result(attempt)
                if value:
                    parts.append(value)
            business = _merge_business_results(parts) if parts else None
        business = business_result_for(root["operation"], business)
        return {
            "trace_id": trace_id,
            "root_span_id": root["node_key"],
            "request_id": root["request_id"],
            "trace_kind": "WORKER" if worker(root) else "ENTRY",
            "entry_trace_id": root.get("origin_trace_id"),
            "origin_trace_id": root.get("origin_trace_id"),
            "origin_span_id": d.get("origin_span_id"),
            "operation": root["operation"],
            "execution_mode": mode,
            "execution_progress": progress,
            "status": trace_status(root),
            "completeness": completeness,
            "completeness_reason": reason,
            "start_at": iso(root.get("start_at")),
            "end_at": iso(root.get("end_at")),
            "duration_ms": root.get("duration_ms"),
            "elapsed_ms": ms(root_start(root), self.now) if root["status"] in ACTIVE else None,
            "request_latency_ms": d.get("request_latency_ms", (d.get("admission") or {}).get("request_latency_ms")),
            "span_count": len(nodes),
            "error_span_count": sum(node["status"] == "FAILED" for node in nodes),
            "degraded": bool(d.get("degraded")),
            "failure_category": d.get("failure_category"),
            "result": d.get("result"),
            "business_result": business,
            "model_usage": usage,
            "error": error_for(root),
            "linked_span_summary": summary,
            "revision": revision + pending,
            "query_revision": revision,
            "total_tokens": total_tokens,
            "abnormal": matched(reasons),
            "time_quality": time_quality(root, 0 if root.get("start_at") is not None else None),
        }

    def execution_progress(self, spans, linked):
        """汇总待认领、执行中和正在重试的派发 Span，并按逻辑任务计算重试次数。

        Args:
            spans: 当前入口 Trace 的 Span。
            linked: 当前入口关联的 Worker 执行尝试。

        Returns:
            执行进度字典，重试中数量无法确认时为 None。
        """
        owners = [span for span in spans if detail(span).get("source_ref") or raw_span_type(span) == "async_task"]
        in_progress = [span for span in owners if span["status"] == "PROCESSING"]
        retry_flags = [(detail(span).get("execution") or {}).get("retrying") for span in in_progress]
        # 同一任务的 attempt ID 去重，首次执行之外的尝试计入重试。
        attempts = defaultdict(set)
        for attempt in linked:
            d = detail(attempt)
            for source_id in attempt_sources(attempt):
                attempts[source_id].add(d.get("source_attempt_id") or attempt["trace_id"])
        return {
            "waiting_span_count": sum(span["status"] == "WAITING" for span in owners),
            "processing_span_count": len(in_progress),
            "retrying_span_count": None if None in retry_flags else sum(retry_flags),
            "retry_count": sum(max(0, len(values) - 1) for values in attempts.values()),
        }

    def window_list(self, request, start, end, page, size, *, spans=False):
        """通过存储读取器完成时间窗口内的排序和分页，必要时补算入口与 Worker 合计用量。

        Args:
            request: 包含筛选、排序及可选范围上下文的列表请求。
            start: 查询窗口起点（含）。
            end: 查询窗口终点（不含）。
            page: 从 1 开始的页码。
            size: 每页条数。
            spans: 为 True 时返回 Span 列表，否则返回 Trace 摘要。

        Returns:
            含该页结果、查询元数据和翻页链接的列表响应。
        """
        sort_combined_tokens = request.sort_by == "total_tokens"
        rows, count, latest, oldest = self.reader.window_page(
            request, start, end, self.retention_cutoff, None if sort_combined_tokens else page, page * size if sort_combined_tokens and spans else size,
            spans=spans, now=self.now,
        )
        if sort_combined_tokens and spans:
            roots = [row for row in rows if row["node_type"] == "ROOT"]
            totals = {row["trace_id"]: row["total_tokens"]
                      for row in self.token_sorted_page(roots, request.sort_order, 1, len(roots))}
            for row in rows:
                row["span_id"] = row["node_key"]
                if row["node_type"] == "ROOT":
                    row["total_tokens"] = totals[row["trace_id"]]
            rows = paged(sort_rows(rows, "total_tokens", request.sort_order), page, size)
        elif sort_combined_tokens:
            rows = self.token_sorted_page(rows, request.sort_order, page, size)
        trace_ids = {row["trace_id"] for row in rows}
        self.load(trace_ids)
        if spans:
            rows = [self.roots[row["trace_id"]] if row["node_type"] == "ROOT" else row for row in rows]
            linked = self.workers_by_entry([self.roots[row["trace_id"]] for row in rows if row["node_type"] == "ROOT"])
            results = [self.span_result(row, self.roots[row["trace_id"]], linked[row["trace_id"]]) for row in rows]
        else:
            rows = [self.roots[row["trace_id"]] for row in rows]
            linked = self.workers_by_entry(rows)
            if trace_ids:
                self.pending(trace_ids=sorted(trace_ids))
            results = [self.root_summary(row, linked[row["trace_id"]]) for row in rows]
        return self.list_response(
            request, start, end, page, size, results, count,
            self.metadata([{"updated_at": latest}], {"oldest_at": oldest}), spans=spans,
        )

    def token_sorted_page(self, roots, order, page, size):
        """按入口和关联 Worker 的实际 Token 总量排序，去重后提取当前页。

        Args:
            roots: 查询命中的根节点。
            order: 排序方向。
            page: 从 1 开始的页码。
            size: 每页条数。

        Returns:
            仅含 Trace ID 和 Token 总量的当前页记录。
        """
        if (page - 1) * size >= len(roots):
            return []

        # 只读取排序需要的字段和关联记录，筛出当前页后由 window_list 加载节点明细。
        local = defaultdict(list)
        for row in self.reader.token_sort_rows([root["trace_id"] for root in roots], include_links=True):
            local[row["trace_id"]].append(row)
        linked = self.workers_by_entry(roots, with_spans=False, source_nodes=local)
        worker_ids = {worker["trace_id"] for workers in linked.values() for worker in workers}
        external = defaultdict(list)
        for row in self.reader.token_sort_rows(worker_ids):
            if row["node_type"] == "SPAN":
                external[row["trace_id"]].append(row)

        ranked = []
        for root in roots:
            trace_id = root["trace_id"]
            remote = [node for worker in linked[trace_id] for node in external[worker["trace_id"]]]
            nodes = [*local[trace_id], *remote]
            totals = [row.get("total_tokens") for row in unique_model_rows(trace_id, nodes)]
            total = root.get("total_tokens") if not totals else None if None in totals else sum(totals)
            ranked.append({"trace_id": trace_id, "total_tokens": total})
        return paged(sort_rows(ranked, "total_tokens", order), page, size)

    def lists(self, request, start, end, page, size, *, spans=False):
        """选择存储分页或精确匹配路径，构造 Trace 或 Span 列表。

        Args:
            request: 包含筛选和排序条件的列表请求。
            start: 查询窗口起点（含）。
            end: 查询窗口终点（不含）。
            page: 从 1 开始的页码。
            size: 每页条数。
            spans: 为 True 时应用 Span 级筛选并返回 Span 列表。

        Returns:
            含结果、命中总数、查询时间及分页信息的列表响应。
        """
        f = request.filters
        if (
            start != end and hasattr(self.reader, "window_page")
            and not (f.exact_id or f.request_id or f.trace_id)
            and (request.sort_by != "total_tokens" or hasattr(self.reader, "token_sort_rows"))
        ):
            return self.window_list(request, start, end, page, size, spans=spans)
        roots, pending = self.find_roots(f, start, end, spans=spans)
        root_ids = [root["trace_id"] for root in roots]
        linked_by_origin = self.workers_by_entry(roots)

        span_types = selected_values(f.span_type) if spans else ()
        span_statuses = selected_values(f.span_status) if spans else ()
        matched_rows = []
        for root in roots:
            trace_id = root["trace_id"]
            local = self.spans(trace_id)
            if spans:
                for node in [root, *local]:
                    payload = self.span_result(node, root, linked_by_origin[trace_id])
                    if span_types and payload["span_type"] not in span_types:
                        continue
                    if span_statuses and payload["status"] not in span_statuses:
                        continue
                    if f.only_errors and not payload["abnormal"]["matched"]:
                        continue
                    matched_rows.append(payload)
            else:
                payload = self.root_summary(root, linked_by_origin[trace_id])
                if f.only_errors and not payload["abnormal"]["matched"]:
                    continue
                matched_rows.append(payload)

        ordered = sort_rows(matched_rows, request.sort_by, request.sort_order)
        return self.list_response(
            request, start, end, page, size, paged(ordered, page, size), len(ordered),
            self.metadata((node for tid in root_ids for node in self.rows[tid]), pending), spans=spans,
        )

    def list_response(self, request, start, end, page, size, results, count, metadata, *, spans=False):
        """组装统一列表回包，按查询类型带上祖先引用或范围上下文。

        Args:
            request: 本次列表请求，用于读取 Trace 列表的范围上下文。
            start: 实际查询窗口起点。
            end: 实际查询窗口终点。
            page: 当前页码。
            size: 每页条数。
            results: 当前页结果。
            count: 命中总数。
            metadata: 本次查询读快照与整理延迟相关字段。
            spans: 为 True 时返回 Span 列表结构。

        Returns:
            含分页链接、窗口、元数据和当前页结果的响应字典。
        """
        path = "/v1/spans/" if spans else "/v1/traces/"
        response = {
            **metadata,
            "time_start": iso(start),
            "time_end": iso(end),
            **list_links(path, count, page, size, start, end),
            "results": results,
        }
        if spans:
            ancestors, _ = self.ancestors(results)
            response["ancestor_refs"] = ancestors
        else:
            response["scope_context"] = request.scope_context.model_dump() if request.scope_context else None
        return response

    def ancestors(self, page_rows, locations=None, *, omit_root=False):
        """为当前页 Span 补充跨页父节点引用，并标记无法继续回溯的位置。

        Args:
            page_rows: 已转换的当前页 Span。
            locations: 可选的 (Trace ID, Span ID) 到页码的映射。
            omit_root: 为 True 时由详情回包单独提供根节点。

        Returns:
            二元组 (祖先引用列表, 无法解析的父 Span ID 列表)。
        """
        # 另外回传当前页缺少的祖先引用，前端可据此还原局部调用树。
        present = {(span["trace_id"], span["span_id"]) for span in page_rows}
        references = {}
        missing = set()
        indices = {}
        for span in page_rows:
            trace_id = span["trace_id"]
            if trace_id not in indices:
                indices[trace_id] = {
                    row["node_key"]: row for row in self.rows[trace_id] if row["node_type"] != "STAGE"
                }
            index = indices[trace_id]
            parent = span.get("parent_span_id")
            walked = {span["span_id"]}
            while parent:
                key = (trace_id, parent)
                node = index.get(parent)
                if not node or parent in walked:
                    missing.add(parent)
                    break
                walked.add(parent)
                if key not in present and not (omit_root and node["node_type"] == "ROOT"):
                    references[key] = {
                        "trace_id": trace_id,
                        "span_id": parent,
                        "parent_span_id": node.get("parent_span_id"),
                        "stage_key": node.get("stage_key"),
                        "name": detail(node).get("name") or "memory." + node["operation"],
                        "status": node["status"],
                        "page": (locations or {}).get(key),
                    }
                parent = node.get("parent_span_id")
        return list(references.values()), sorted(missing)

    def stage_workers(self, root, linked):
        """按异步派发关系逐层读取同类业务的 Worker。

        Args:
            root: 当前 Trace 的根节点。
            linked: 已读取的直接关联 Worker。

        Returns:
            去重后的关联执行列表，供阶段汇总使用。
        """
        result = list(linked)
        seen = {root["trace_id"], *(row["trace_id"] for row in linked)}
        frontier = list(linked) if linked else [root]
        while frontier:
            parents = [row for row in frontier if any(
                raw_span_type(span) == "async_task" and detail(span).get("source_kind")
                for span in self.spans(row["trace_id"])
            )]
            if not parents:
                break
            grouped = self.workers_by_entry(parents, include_workers=True)
            frontier = []
            for children in grouped.values():
                for child in children:
                    if child["trace_id"] not in seen and child["operation"] == root["operation"]:
                        seen.add(child["trace_id"])
                        result.append(child)
                        frontier.append(child)
        return result

    def stage_models(self, root, linked=()):
        """按业务目录顺序生成阶段视图，汇入本地和关联执行的状态、耗时及证据。

        Args:
            root: 当前 Trace 根节点。
            linked: 当前入口关联的可见 Worker 根节点。

        Returns:
            阶段列表，含阶段状态、耗时、Span 数和来源 Trace。
        """
        linked = self.stage_workers(root, linked)
        trace_id = root["trace_id"]
        rows = {row["node_key"]: row for row in self.rows[trace_id] if row["node_type"] == "STAGE"}
        local = self.spans(trace_id)
        skipped = (detail(root).get("business_result") or {}).get("skipped_stages") or ()
        attempts = latest_attempts(root, linked)
        linked_ids = {link["trace_id"] for link in linked if link["operation"] == root["operation"]}
        external = [span for link_id in linked_ids for span in self.spans(link_id)]
        linked_stages = {}
        for link_id in linked_ids:
            linked_stages[link_id] = {row["node_key"]: row for row in self.rows[link_id] if row["node_type"] == "STAGE"}
        response = []
        for stage in stages_for(root["operation"]):
            key = stage["stage_key"]
            row = rows.get(key)
            here = [span for span in local if span.get("stage_key") == key]
            elsewhere = [span for span in external if span.get("stage_key") == key]
            evidence = here + elsewhere
            d = detail(row) if row else {}
            start = row.get("start_at") if row else None
            offset = ms(root.get("start_at"), start)
            start_at, end_at = iso(start), iso(row.get("end_at")) if row else None
            duration = row.get("duration_ms") if row else None
            status = row["status"] if row else "WAITING"
            # 后台受理 Span 覆盖整次执行，不能计入素材准备阶段的活动耗时。
            work = [span for span in here
                    if not (raw_span_type(span) == "async_task" and detail(span).get("span_scope") == "OPERATION")]
            active = d["active_ms"] if "active_ms" in d else union_ms(work, self.now)
            error = error_for(row) if row else None
            business = business_result_for(root["operation"], d.get("business_result") or d.get("result"))
            source_ids = {span["trace_id"] for span in evidence} | ({trace_id} if row else set())
            source_ids.update(link_id for link_id, stages in linked_stages.items() if key in stages)
            if row:
                quality = time_quality(row, offset)
            else:
                quality = {"duration": "unknown", "offset": "unknown", "reason": "not_started"}
            if status in ACTIVE or status == "SKIPPED":
                # 入口阶段仍在处理或尚未记录时，可以回显 Worker 已观测到的阶段结果。
                inherited = self.linked_stage(root, attempts, linked_stages, key)
                if inherited:
                    status, start_at, end_at, duration, active, quality, business, error, offset = inherited
                elif row is None and root["status"] not in ACTIVE:
                    worker_skipped = attempts and all(
                        attempt["status"] not in ACTIVE
                        and key in ((detail(attempt).get("business_result") or {}).get("skipped_stages") or ())
                        for attempt in attempts
                    )
                    if worker_skipped:
                        source_ids.update(attempt["trace_id"] for attempt in attempts)
                    status = "SKIPPED" if key in skipped or worker_skipped else "UNKNOWN"
                    quality["reason"] = "skipped" if status == "SKIPPED" else "not_observed"
                    active = None
            if status == "SKIPPED" and not business:
                for node in evidence:
                    result = detail(node).get("result") or {}
                    if node["status"] == "SKIPPED" and isinstance(result, dict) and result.get("reason"):
                        business = {"reason": result["reason"]}
                        break
            response.append(
                {
                    "stage_key": key,
                    "name": stage["name"],
                    "ordinal": stage["ordinal"],
                    "description": d.get("description") or STAGE_DESCRIPTIONS[key],
                    "status": status,
                    "scope": "WORKER_ATTEMPT" if worker(root) else "ENTRY_OPERATION",
                    "start_at": start_at,
                    "end_at": end_at,
                    "duration_ms": duration,
                    "active_ms": active,
                    "offset_ms": offset if quality["offset"] == "verified" else None,
                    "local_span_count": len(here),
                    "linked_span_count": len(elsewhere),
                    "source_trace_ids": sorted(source_ids),
                    "span_count": len(evidence),
                    "span_types": sorted({raw_span_type(span) for span in evidence}),
                    "business_result": business,
                    "error": error,
                    "time_quality": quality,
                }
            )
        return response

    def linked_stage(self, root, attempts, linked_stages, key):
        """从 Worker 执行记录中汇总指定阶段的观测结果。

        Args:
            root: 入口 Trace 根节点，用于判定阶段是否结束。
            attempts: 各逻辑任务的最新 Worker 尝试。
            linked_stages: 按 Worker Trace ID 和阶段键索引的阶段节点。
            key: 待汇总阶段的键。

        Returns:
            含状态、开始和结束时间、耗时、活跃时间、时间质量、业务结果、错误和相对根节点毫秒偏移的元组。无阶段记录时返回 None。
        """
        stage_rows = [
            linked_stages[attempt["trace_id"]][key] for attempt in attempts if key in linked_stages[attempt["trace_id"]]
        ]
        if not stage_rows:
            return None
        observed = [stages[key] for stages in linked_stages.values() if key in stages]
        started = [row["start_at"] for row in observed if row.get("start_at")]
        ended = [row["end_at"] for row in stage_rows if row.get("end_at")]
        # 继承阶段相对入口根起点的偏移；root 无起点或阶段未开始时为 None。
        offset = ms(root.get("start_at"), min(started, default=None))
        # 入口和各任务的最新尝试均结束后确定阶段终态，入口运行中保留后续重试的机会。
        closed = root["status"] not in ACTIVE and all(row["status"] not in ACTIVE for row in stage_rows)
        closed = closed and all(
            attempt["status"] not in ACTIVE for attempt in attempts if key in linked_stages[attempt["trace_id"]]
        )
        failed = next((row for row in stage_rows if row["status"] == "FAILED"), None)
        succeeded = next((row for row in stage_rows if row["status"] == "SUCCEEDED"), None)
        if not closed:
            status = "PROCESSING" if started or ended else "WAITING"
        elif failed:
            status = "FAILED"
        else:
            status = "SUCCEEDED" if succeeded else "SKIPPED"
        # 单次执行可提供可核实的阶段耗时。多次尝试的时间只用于展示阶段范围。
        data = detail(stage_rows[0]) if len(stage_rows) == 1 and closed else {}
        # 多 Worker 时取实际执行（SUCCEEDED）的阶段耗时；全 SKIPPED 时不计样本。
        duration_row = succeeded if (succeeded and closed) else (stage_rows[0] if len(observed) == 1 and closed else None)
        duration = duration_row.get("duration_ms") if duration_row else None
        active = data.get("active_ms") if len(observed) == 1 else None
        if active is None and len(observed) == 1:
            stage_row = stage_rows[0]
            active = union_ms(
                [row for row in self.spans(stage_row["trace_id"]) if row.get("stage_key") == key],
                self.now,
            )
        quality = {
            "duration": "verified" if duration is not None else "unknown",
            "offset": "verified" if offset is not None else "unknown",
            "reason": None if duration is not None else "in_progress" if not closed else "not_observed",
        }
        return (
            status,
            iso(min(started, default=None)),
            iso(max(ended, default=None)) if closed else None,
            duration,
            active,
            quality,
            business_result_for(root["operation"], data.get("business_result") or data.get("result")),
            error_for(failed) if closed and failed else None,
            offset,
        )

    def origin_reference(self, trace_id, span_id):
        """构造可见入口上某个派发 Span 的简要引用。

        Args:
            trace_id: 入口 Trace ID。
            span_id: 派发 Span ID。

        Returns:
            含标识、状态和来源字段的字典。入口或 Span 无法读取时为 None。
        """
        if not trace_id or not span_id or not self.visible_root(trace_id):
            return None
        span = next((row for row in self.spans(trace_id) if row["node_key"] == span_id), None)
        if not span:
            return None
        fields = source_fields(detail(span))
        fields.pop("source_attempt_id")
        return {"trace_id": trace_id, "span_id": span_id, "status": span["status"], **fields}

    def relations(self, root, linked):
        """汇总显式关系、后台派发、待领取任务和入口引用。

        Args:
            root: 当前 Trace 根节点。
            linked: 入口关联且通过可见性校验的 Worker 根节点。

        Returns:
            关联列表，含关系方向、状态及可见目标的定位信息。
        """
        trace_id = root["trace_id"]
        origin = root.get("origin_trace_id")
        related = {}
        relation_rows = [root, *self.spans(trace_id)]
        for node in relation_rows:
            for link in detail(node).get("relations", ()):
                kind, direction, target_id = link.get("relation_type"), link.get("direction"), link.get("trace_id")
                if kind and direction:
                    related[kind, direction, target_id or link.get("task_id"), link.get("origin_span_id")] = link
        # 直接派发可以用 Worker 根节点补齐显式关联，关联键保留来源 Span。
        for node in linked:
            if node.get("origin_trace_id") != trace_id:
                continue
            d = detail(node)
            key = ("EXECUTION_ATTEMPT", "OUTBOUND", node["trace_id"], d.get("origin_span_id"))
            related.setdefault(
                key,
                {
                    "relation_type": key[0],
                    "direction": key[1],
                    "trace_id": key[2],
                    "origin_trace_id": trace_id,
                    "origin_span_id": d.get("origin_span_id"),
                    "task_id": d.get("task_id") or d.get("source_ref"),
                    "source_attempt_id": d.get("source_attempt_id"),
                    "attempt_no": d.get("attempt_no"),
                },
            )
        linked_origins = {
            link.get("origin_span_id")
            for node in linked for link in (node.get("_source_links") or (detail(node),))
        }
        if not worker(root):
            # 等待领取的任务用派发 Span 表示，Worker 出现后由真实执行关联承接。
            for node in relation_rows[1:]:
                d = detail(node)
                if (
                    node["status"] == "WAITING"
                    and raw_span_type(node) == "async_task"
                    and d.get("source_ref")
                    and node["node_key"] not in linked_origins
                ):
                    related.setdefault(
                        ("EXECUTION_ATTEMPT", "OUTBOUND", d["source_ref"], node["node_key"]),
                        {
                            "relation_type": "EXECUTION_ATTEMPT",
                            "direction": "OUTBOUND",
                            "trace_id": None,
                            "origin_trace_id": trace_id,
                            "origin_span_id": node["node_key"],
                            "task_id": d.get("task_id") or d["source_ref"],
                        },
                    )
        if origin:
            d = detail(root)
            related.setdefault(
                ("EXECUTION_ATTEMPT", "INBOUND", origin, d.get("origin_span_id")),
                {
                    "relation_type": "EXECUTION_ATTEMPT",
                    "direction": "INBOUND",
                    "trace_id": origin,
                    "origin_trace_id": origin,
                    "origin_span_id": d.get("origin_span_id"),
                    "task_id": d.get("task_id") or d.get("source_ref"),
                    "source_attempt_id": d.get("source_attempt_id"),
                    "attempt_no": d.get("attempt_no"),
                },
            )
        self.load(item["trace_id"] for item in related.values() if item.get("trace_id"))
        self.load_origins(self.roots[item["trace_id"]] for item in related.values() if item.get("trace_id") in self.roots)
        links = []
        for item in related.values():
            target_id = item.get("trace_id")
            target = self.visible_root(target_id) if target_id else None
            origin_id = item.get("origin_trace_id") or (trace_id if item["direction"] == "OUTBOUND" else origin)
            origin_span = self.origin_reference(origin_id, item.get("origin_span_id"))
            visible = target is not None
            status = "AVAILABLE" if visible else "UNAVAILABLE" if target_id else "PENDING"
            result = {
                "relation_type": item["relation_type"],
                "direction": item["direction"],
                "link_status": status,
                "trace_id": target_id if visible else None,
                "root_span_id": target["node_key"] if visible else None,
                "trace_kind": ("WORKER" if worker(target) else "ENTRY") if visible else None,
                "origin_trace_id": origin_id if origin_span or (visible and origin_id == trace_id) else None,
                "origin_span_id": origin_span["span_id"] if origin_span else None,
                "origin_span": origin_span,
                "task_id": item.get("task_id") if visible or origin_span or not target_id else None,
                "source_attempt_id": item.get("source_attempt_id") if visible else None,
                "attempt_no": item.get("attempt_no") if visible else None,
                "status": trace_status(target) if visible else None,
                "duration_ms": target.get("duration_ms") if visible else None,
                "start_at": iso(target.get("start_at")) if visible else None,
                "end_at": iso(target.get("end_at")) if visible else None,
                "detail_url": trace_url(target_id) if visible else None,
            }
            if status == "UNAVAILABLE":
                result["reason"] = "expired_or_unavailable"
            links.append(result)
        return links

    def root_or_error(self, trace_id, code="TRACE_NOT_FOUND"):
        """读取可见根节点，区分已接收待整理和未命中两种查询失败。

        Args:
            trace_id: 待查 Trace ID。
            code: 根节点不可见时使用的未命中错误码。

        Returns:
            二元组 (根节点, 待整理事件摘要)。

        Raises:
            QueryError: 已登记但待整理时返回 503，未命中或不可见时返回 404。
        """
        pending = self.pending(trace_ids=[trace_id])
        root = self.visible_root(trace_id)
        if root is None:
            # 已受理的根事件等待整理时返回可重试状态。
            pending_roots = pending.get("root_trace_ids", pending.get("trace_ids", ()))
            if trace_id in pending_roots and trace_id not in self.roots:
                raise QueryError(503, "TRACE_QUERY_UNAVAILABLE", "Accepted Trace is still being prepared for querying")
            raise QueryError(404, code, "Trace or Span not found")
        return root, pending

    def diagnosis(self, root, local, linked, stages):
        """挑选主要失败、主要异常和已记录的最慢阶段，生成诊断及定位入口。

        Args:
            root: 当前 Trace 根节点。
            local: 当前 Trace 本地 Span。
            linked: 当前入口的关联 Worker 根节点。
            stages: 已组装的阶段视图。

        Returns:
            含诊断状态、说明、错误码、定位信息和最慢阶段键的字典。
        """
        root_id = root["trace_id"]
        roots = {row["trace_id"]: row for row in [root, *linked]}
        related_nodes = [span for link in linked for span in self.spans(link["trace_id"])]
        candidates = [*local, *related_nodes]
        if not any(row["status"] == "FAILED" for row in local) and root["status"] == "FAILED":
            candidates.append(root)

        # 优先定位当前 Trace 的必需步骤，其次是执行尝试和可选步骤，再提示异常或超时。
        def priority(row):
            """为诊断候选分配排序优先级。

            Args:
                row: 可能失败或异常的 Trace 节点。

            Returns:
                优先级整数，值越小越先展示。
            """
            if row["status"] != "FAILED":
                reasons = abnormalities(row, self.now)
                return 3 if "indeterminate" in reasons else 4 if "overdue" in reasons else 5
            if not detail(row).get("required", True):
                return 2
            return 0 if row["trace_id"] == root_id and detail(row).get("span_scope") != "ATTEMPT" else 1

        def location(row, is_abnormal=False):
            """从失败或异常节点生成诊断定位信息。

            Args:
                row: 要定位的节点或 None。
                is_abnormal: 为 True 时同时回显异常原因。

            Returns:
                含 Trace、阶段、Span、错误码和详情链接的字典，无节点时为 None。
            """
            if row is None:
                return None
            trace_id = row["trace_id"]
            stage_key = row.get("stage_key")
            span_id = row["node_key"]
            error = error_for(row) or error_for(roots[trace_id]) or {}
            result = {
                "trace_id": trace_id,
                "stage_key": stage_key,
                "span_id": span_id,
                "code": error.get("code"),
                "detail_url": trace_url(trace_id, stage=stage_key, span=span_id),
            }
            if is_abnormal:
                result["reasons"] = sorted(abnormalities(row, self.now))
            return result

        ordered = sorted(candidates, key=lambda row: (priority(row), node_order(row)))
        failure = next((row for row in ordered if row["status"] == "FAILED"), None)
        abnormal = next((row for row in ordered if row["status"] != "FAILED" and abnormalities(row, self.now)), None)
        slowest = max(
            (stage for stage in stages if stage["duration_ms"] is not None),
            key=lambda stage: stage["duration_ms"],
            default=None,
        )
        custom = detail(root).get("diagnostic") or {}
        failure_error = (error_for(failure) or {}) if failure else {}
        message = custom.get("message") or failure_error.get("message")
        if not message and (problem := failure or abnormal):
            span = span_payload(problem, roots[problem["trace_id"]], self.now)
            label = span["business_name"] or span["name"]
            if problem["status"] == "SUCCEEDED" and "timeout" in abnormalities(problem, self.now):
                message = f"{label}曾超时，最终执行成功"
            else:
                message = f"{label}执行失败" if failure else f"{label}存在异常"
        if not message and slowest:
            message = f"已记录耗时最长的阶段为{slowest['name']}"
        return {
            "status": "available" if failure or abnormal or slowest or message else "missing",
            "message": message,
            "code": custom.get("code") or failure_error.get("code"),
            "primary_failure": location(failure),
            "primary_abnormal": location(abnormal, True),
            "slowest_stage_key": slowest["stage_key"] if slowest else None,
        }

    def trace_detail(self, trace_id, options, signing_key, generation):
        """构造 Trace 详情及 Span 分页，沿快照和定位条件组织节点。

        Args:
            trace_id: 待查 Trace ID。
            options: Span 分页、快照及可选定位条件。
            signing_key: 用于签发和打开快照的密钥。
            generation: 查询版本标识，作为快照绑定的条件。

        Returns:
            含根节点、阶段、分页 Span、诊断、受理信息和关联关系的详情字典。

        Raises:
            QueryError: Trace 待整理时返回 503，未命中时返回 404，快照失效时返回 410。
        """
        root, pending = self.root_or_error(trace_id)
        linked = self.workers_by_entry([root])[trace_id]
        local = sorted(self.spans(trace_id), key=node_order)

        def cutoff(nodes):
            """取得节点首次进入查询视图的最高版本。

            Args:
                nodes: 参与本次详情分页的节点记录。

            Returns:
                用于限定分页成员的版本号，无节点时为 0。
            """
            return max((row.get("first_seen_revision") or 0 for row in nodes), default=0)

        # 快照以每条 Trace 的首次出现版本固定分页成员，同时保留节点的最新状态。
        context = [self.reader.product_id, trace_id, options.span_page_size, options.focus_stage, generation]
        expiry = self.now + timedelta(minutes=30)
        limits = {trace_id: cutoff(local), **{r["trace_id"]: cutoff(self.spans(r["trace_id"])) for r in linked}}
        if options.span_snapshot:
            value = open_snapshot(options.span_snapshot, signing_key, context, self.now)
            expiry = datetime.fromtimestamp(value["expiry"], timezone.utc).replace(tzinfo=None)
            limits = value["limits"]
            local = [row for row in local if (row.get("first_seen_revision") or 0) <= limits[trace_id]]
            linked = [row for row in linked if row["trace_id"] in limits]
            for item in linked:
                key = item["trace_id"]
                self.rows[key] = [
                    row
                    for row in self.rows[key]
                    if row["node_type"] != "SPAN" or (row.get("first_seen_revision") or 0) <= limits[key]
                ]
        token = options.span_snapshot or sign_snapshot(context, limits, expiry, signing_key)
        stages = self.stage_models(root, linked)
        diagnostic = self.diagnosis(root, local, linked, stages)
        size = options.span_page_size
        positions = {(r["trace_id"], r["node_key"]): 1 + index // size for index, r in enumerate(local)}
        focus = self.focus(root, local, linked, stages, positions, options, diagnostic)
        # 定位本地 Span 时直接返回目标页。关联 Worker 的位置通过目标链接交给客户端。
        page = (
            focus["span_page"]
            if options.focus_span and focus["resolution"] == "local" and focus["span_page"]
            else options.span_page
        )
        selected = [span_payload(row, root, self.now, with_offset=True) for row in paged(local, page, size)]
        ancestors, missing = self.ancestors(selected, positions, omit_root=True)

        def page_url(n):
            """为指定页生成可复用当前快照的详情链接。

            Args:
                n: 目标页码。

            Returns:
                含页码、页大小、快照和可选阶段定位的相对链接。
            """
            query = {"span_page": n, "span_page_size": size, "span_snapshot": token}
            if options.focus_stage:
                query["focus_stage"] = options.focus_stage
            return trace_url(trace_id) + "?" + urlencode(query)

        trace = self.root_summary(root, linked)
        root_span = span_payload(root, root, self.now, with_offset=True)
        root_span.update(total_tokens=trace["total_tokens"], model_usage=trace["model_usage"])
        return {
            **self.metadata(self.rows[trace_id], pending),
            "trace": trace,
            "root_span": root_span,
            "stages": stages,
            "spans": {
                "count": len(local),
                "next": page_url(page + 1) if page * size < len(local) else None,
                "previous": page_url(page - 1) if page > 1 and local else None,
                "results": selected,
                "ancestor_refs": ancestors,
                "closure": {
                    "status": "DELAYED" if missing and pending["count"] else "PARTIAL" if missing else "COMPLETE",
                    "missing_parent_count": len(missing),
                    "unresolved_parent_ids": missing,
                },
                "page": page,
                "page_size": size,
                "snapshot": token,
                "snapshot_expires_at": iso(expiry),
            },
            "focus": focus,
            "diagnostic": diagnostic,
            "admission": self.admission(root, local),
            "relations": self.relations(root, linked),
            "timeline_origin_at": iso(root.get("start_at")),
        }

    def admission(self, root, local):
        """汇总入口请求的受理、触发来源及 HTTP 信息。

        Args:
            root: 当前 Trace 根节点。
            local: 本地 Span 列表，用于补充入口受理 Span。

        Returns:
            受理详情字典。Worker 或缺少受理证据的入口为 None。
        """
        if worker(root):
            return None
        d = detail(root)
        recorded = d.get("admission") or {}
        span = next((row for row in local if detail(row).get("name") == "execution.accept"), None)
        http_status = d.get("http_status")
        if not recorded and not span and http_status is None:
            return None
        status = None
        if span:
            status = {"SUCCEEDED": "ACCEPTED", "FAILED": "REJECTED"}.get(span["status"], "PROCESSING")
        elif http_status is not None and http_status >= 400:
            status = "REJECTED"
        return {
            "status": recorded.get("status", status),
            "trigger_source": recorded.get("trigger_source", (detail(span).get("trigger_source") if span else None)),
            "accepted_at": iso(recorded.get("accepted_at")),
            "http_status": recorded.get("http_status", http_status),
            "request_latency_ms": recorded.get("request_latency_ms", d.get("request_latency_ms")),
            "span_id": recorded.get("span_id", span["node_key"] if span else None),
        }

    def focus(self, root, local, linked, stages, positions, options, diagnostic):
        """确定详情应定位的阶段或 Span，定位条件缺省时使用诊断建议。

        Args:
            root: 当前 Trace 根节点。
            local: 本地 Span 列表。
            linked: 可参与定位的关联 Worker 根节点。
            stages: 阶段视图，用于校验阶段范围。
            positions: (Trace ID, Span ID) 到页码的映射。
            options: 详情请求的阶段或 Span 定位条件。
            diagnostic: 主失败和主异常等诊断定位信息。

        Returns:
            含目标 Trace、阶段、Span 页码、详情链接及定位结果的字典。
        """
        trace_id = root["trace_id"]
        requested_stage, requested_span = options.focus_stage, options.focus_span
        related = sorted((row for item in linked for row in self.spans(item["trace_id"])), key=node_order)
        target = None
        reason = None
        valid_stages = {stage["stage_key"] for stage in stages}
        stage = requested_stage
        mode = "none"
        # 定位优先级为显式 Span、显式阶段、诊断建议。
        if requested_span:
            mode = "explicit"
            target = next((row for row in [root, *local, *related] if row["node_key"] == requested_span), None)
            if not target:
                reason = "not_found"
            stage = target.get("stage_key") if target else None
        elif requested_stage:
            mode = "explicit"
            if stage not in valid_stages:
                reason, stage = "invalid_scope", None
            else:
                target = next((row for row in local + related if row.get("stage_key") == stage), None)
                if not target:
                    reason = "declared_not_observed"
        else:
            for key in ("primary_failure", "primary_abnormal"):
                found = diagnostic[key]
                if found:
                    mode, stage = key, found["stage_key"]
                    target = next(
                        (
                            row
                            for row in [root, *local, *related]
                            if row["trace_id"] == found["trace_id"] and row["node_key"] == found["span_id"]
                        ),
                        None,
                    )
                    break
        destination = target["trace_id"] if target else trace_id if stage else None
        span_id = target["node_key"] if target else None
        resolution = "related" if destination and destination != trace_id else "local" if destination else "absent"
        return {
            "requested_stage": requested_stage,
            "requested_span": requested_span,
            "mode": mode,
            "resolution": resolution,
            "resolved": bool(destination),
            "stage_key": stage,
            "span_id": span_id,
            "span_page": positions.get((destination, span_id)),
            "target_trace_id": destination,
            "target_url": trace_url(destination, stage=stage, span=span_id) if destination else None,
            "reason": reason,
        }

    def span_detail(self, trace_id, span_id):
        """查询指定 Span 的明细、所在阶段和入口关联。

        Args:
            trace_id: 目标 Span 所属的 Trace ID。
            span_id: 根节点或 Span 的节点 ID。

        Returns:
            含 Span、阶段位置、详情跳转链接和关联入口的响应字典。

        Raises:
            QueryError: 已登记但待整理时返回 503，目标不可用时返回 404。
        """
        root, pending = self.root_or_error(trace_id, "SPAN_NOT_FOUND")
        rows = self.rows[trace_id]
        row = next((r for r in rows if r["node_type"] != "STAGE" and r["node_key"] == span_id), None)
        if row is None:
            if pending["count"] and "node_keys" in pending:
                if span_id in pending["node_keys"]:
                    raise QueryError(
                        503, "TRACE_QUERY_UNAVAILABLE", "Accepted Span is still being prepared for querying"
                    )
            raise QueryError(404, "SPAN_NOT_FOUND", "Span not found")
        linked = self.workers_by_entry([root])[trace_id] if row["node_type"] == "ROOT" else []
        span = self.span_result(row, root, linked, with_attributes=True)
        stage = None
        stage_id = span["stage_key"]
        previous = next_stage = None
        position = stage_count = None
        stages = self.stage_models(root, linked)
        for i, value in enumerate(stages):
            if value["stage_key"] == stage_id:
                stage = {k: value[k] for k in ("stage_key", "name", "description", "duration_ms")}
                previous = stages[i - 1]["stage_key"] if i else None
                next_stage = stages[i + 1]["stage_key"] if i + 1 < len(stages) else None
                group = sorted(
                    (node for node in self.spans(trace_id) if node.get("stage_key") == stage_id), key=node_order
                )
                stage_count = len(group)
                position = next((idx for idx, node in enumerate(group, 1) if node["node_key"] == span_id), None)
                break
        result = {
            **self.metadata(rows, pending),
            "span": span,
            "location": {
                "trace_id": trace_id,
                "root_span_id": root["node_key"],
                "span_id": span_id,
                "trace_detail_url": trace_url(trace_id, stage=stage_id, span=span_id),
                "root": {
                    "name": detail(root).get("name") or "memory." + root["operation"],
                    "description": detail(root).get("description") or OPERATIONS[root["operation"]]["name"],
                    "duration_ms": root.get("duration_ms"),
                },
                "stage": stage,
                "previous_stage_key": previous,
                "next_stage_key": next_stage,
                "stage_position": position,
                "stage_span_count": stage_count,
                "span_description": span["description"],
            },
            "linked_entry": None,
        }
        entry_id = root.get("origin_trace_id")
        entry = self.visible_root(entry_id) if entry_id else None
        if entry:
            d = detail(root)
            origin_span = self.origin_reference(entry_id, d.get("origin_span_id"))
            result["linked_entry"] = {
                "task_id": d.get("task_id") or d.get("source_ref"),
                "entry_trace_id": entry_id,
                "entry_root_span_id": entry["node_key"],
                "request_id": entry["request_id"],
                "origin_trace_id": entry_id,
                "origin_span_id": d.get("origin_span_id"),
                "origin_span": origin_span,
            }
        return result

    def overview(self, start, end, operation, minimum=20):
        """汇总窗口内入口 Trace 的成功率、耗时、异步任务失败率和语义检索空召回率。

        Args:
            start: 统计窗口起点（含）。
            end: 统计窗口终点（不含）。
            operation: 用于选择回显阶段列表的业务操作。
            minimum: 判定耗时样本充足的最小数量。

        Returns:
            含总览、所有操作统计、选定操作的阶段统计及全局阶段 P95 排名的字典。
        """
        roots = self.entry_rows(start, end)
        ids = sorted(row["trace_id"] for row in roots)
        read_pending = getattr(self.reader, "overview_pending", None)
        pending = read_pending(ids) if read_pending else self.pending(trace_ids=ids)
        # 同步完成且没有关联的入口直接统计，只对可能涉及后台执行的入口读取 Worker。
        async_roots = [
            row for row in roots
            if (row["status"] in ACTIVE or detail(row).get("execution_mode") != "sync"
                or detail(row).get("relations"))
        ]
        workers_by_entry = self.workers_by_entry(async_roots, with_spans=False)
        stage_ids = sorted(set(ids).union(row["trace_id"] for rows in workers_by_entry.values() for row in rows))
        stages = []
        if stage_ids:
            entry_stages = getattr(self.reader, "overview_entry_stages", None)
            read_stages = getattr(self.reader, "overview_stages", None)
            if entry_stages and read_stages:
                entry_ids = set(ids)
                stages = [row for row in entry_stages(start, end, self.retention_cutoff) if row["trace_id"] in entry_ids]
                worker_ids = sorted(set(stage_ids) - entry_ids)
                if worker_ids:
                    stages.extend(read_stages(worker_ids, self.retention_cutoff))
            elif read_stages:
                stages = read_stages(stage_ids, self.retention_cutoff)
            else:
                stages = self.reader.read_rows(trace_ids=stage_ids, node_types=["STAGE"])
        rows_by_trace = defaultdict(dict)
        for row in stages:
            rows_by_trace[row["trace_id"]][row["node_key"]] = row
        stage_samples = defaultdict(list)
        roots_by_operation = defaultdict(list)
        for root in roots:
            entry = root["trace_id"]
            roots_by_operation[root["operation"]].append(root)
            linked = workers_by_entry[entry]
            attempts = latest_attempts(root, linked)
            linked_stages = {
                row["trace_id"]: rows_by_trace[row["trace_id"]]
                for row in linked
                if row["operation"] == root["operation"]
            }
            for stage in stages_for(root["operation"]):
                key = stage["stage_key"]
                local = rows_by_trace[entry].get(key)
                # SKIPPED 阶段未执行（duration_ms=0），不计入耗时分布；回退关联 Worker
                # 的真实执行记录。仅入口侧跳过但 Worker 实际执行时取继承耗时。
                if local and local["status"] not in ACTIVE and local["status"] != "SKIPPED":
                    duration = local.get("duration_ms")
                else:
                    inherited = self.linked_stage(root, attempts, linked_stages, key)
                    # 关联 Worker 也跳过该阶段时不计入耗时分布。
                    duration = inherited[3] if inherited and inherited[0] != "SKIPPED" else None
                if duration is not None:
                    stage_samples[root["operation"], key].append(duration)

        def operation_stats(op):
            """计算单个业务操作的 Trace 数量、错误率和耗时分布。

            Args:
                op: 需要计算的业务操作标识。

            Returns:
                该操作的统计字典。
            """
            selected = roots_by_operation[op]
            succeeded = sum(row["status"] == "SUCCEEDED" for row in selected)
            failures = sum(row["status"] == "FAILED" for row in selected)
            return {
                "operation": op,
                "trace_count": len(selected),
                "error_count": failures,
                "unconfirmed_count": sum(unconfirmed(row) for row in selected),
                "error_rate": rate(failures, succeeded + failures),
                "duration": distribution([row.get("duration_ms") for row in selected], minimum),
            }

        stage_stats = []
        for op in OPERATIONS:
            for stage in stages_for(op):
                key = stage["stage_key"]
                stage_stats.append(
                    {
                        "operation": op,
                        "stage_key": key,
                        "ordinal": stage["ordinal"],
                        "duration": distribution(stage_samples[op, key], minimum),
                    }
                )

        # 空召回率按有已核实召回结果的成功语义查询统计，分母与空结果使用同一口径。
        search = []
        for row in roots:
            d = detail(row)
            business = d.get("business_result") or {}
            if (
                row["operation"] == "search"
                and row["status"] == "SUCCEEDED"
                and business.get("search_kind") == "semantic"
                and business.get("recall_evidence") == "verified"
            ):
                count = business.get("result_count", business.get("returned_count"))
                if type(count) is int:
                    search.append(count == 0)

        duration = distribution([row.get("duration_ms") for row in roots], minimum)
        succeeded = sum(row["status"] == "SUCCEEDED" for row in roots)
        failed = sum(row["status"] == "FAILED" for row in roots)
        tasks = self.async_task_failures(roots, workers_by_entry)
        ranking = sorted(
            (stage for stage in stage_stats if stage["duration"]["sample_count"]),
            key=lambda stage: (-stage["duration"]["p95_ms"], stage["operation"], stage["stage_key"]),
        )
        return {
            **self.metadata((*roots, *stages), pending),
            "time_start": iso(start),
            "time_end": iso(end),
            "summary": {
                "trace_count": len(roots),
                "success_count": succeeded,
                "failure_count": failed,
                "processing_count": len(roots) - succeeded - failed,
                "unconfirmed_count": sum(unconfirmed(row) for row in roots),
                "success_rate": rate(succeeded, succeeded + failed),
                "total_duration": duration,
                "async_failure": {
                    "unit": "logical_task",
                    "failure_count": sum(tasks.values()),
                    "sample_count": len(tasks),
                    "rate": rate(sum(tasks.values()), len(tasks)),
                },
                "search_empty": {
                    "empty_count": sum(search),
                    "sample_count": len(search),
                    "rate": rate(sum(search), len(search)),
                },
            },
            "operations": [operation_stats(op) for op in OPERATIONS],
            "stages": [stage for stage in stage_stats if stage["operation"] == operation],
            "stage_p95_ranking": ranking,
        }

    def async_task_failures(self, roots, workers_by_entry):
        """按逻辑任务计算异步终态并去除合并执行和重复尝试带来的重复计数。

        Args:
            roots: 窗口内的业务入口根节点。
            workers_by_entry: 按入口 Trace ID 整理的 Worker 根节点列表。

        Returns:
            以 (操作标识, 任务标识) 为键、是否失败为值的映射。
        """
        tasks = {}
        deferred = {}
        aliases = {}

        def canonical(key):
            """沿任务标识归并关系查找统一的统计键。

            Args:
                key: (操作标识, 任务标识) 二元组。

            Returns:
                当前任务对应的统一统计键。
            """
            while key in aliases:
                key = aliases[key]
            return key

        # 多个请求可合并为同一次执行。将派发任务 ID 归到同一统计键。
        for root in roots:
            operation = root["operation"]
            for attempt in workers_by_entry[root["trace_id"]]:
                if attempt["operation"] != operation:
                    continue
                data = detail(attempt)
                primary = data.get("task_id") or data.get("source_ref") or next(attempt_sources(attempt))
                anchor = canonical((operation, primary))
                for source in attempt_sources(attempt):
                    key = canonical((operation, source))
                    if key != anchor:
                        aliases[key] = anchor

        def record(operation, row):
            """读取任务标识并记录可确认的最新业务终态。

            Args:
                operation: 业务操作标识。
                row: 携带任务信息的入口、派发 Span 或 Worker 节点记录。

            Returns:
                找到任务标识时为 True，用于决定是否改查关联执行。
            """
            data = detail(row)
            business = data.get("business_result") or {}
            result = data.get("result") or {}
            task = data.get("task_id") or business.get("task_id") or data.get("source_ref")
            if not task:
                return False
            status = result.get("business_effect") if unconfirmed(row) else row["status"]
            outcome = business.get("outcome") or result.get("outcome")
            final_result = unconfirmed(row) or str(outcome).upper() not in {"ABORTED", "RETRYING", "UNKNOWN", "SKIPPED"}
            if status in {"SUCCEEDED", "FAILED"} and final_result:
                key = canonical((operation, task))
                stamp = row.get("updated_at") or datetime.min, row["trace_id"]
                if key not in tasks or tasks[key][0] < stamp:
                    tasks[key] = stamp, status == "FAILED"
            return True

        for root in roots:
            linked = workers_by_entry[root["trace_id"]]
            mode = detail(root).get("execution_mode") or ("async" if linked else "sync")
            if unconfirmed(root) and (detail(root).get("result") or {}).get("business_effect") not in {
                "SUCCEEDED", "FAILED",
            }:
                continue
            if mode == "async" and root["status"] not in ACTIVE and not record(root["operation"], root):
                deferred[root["trace_id"]] = root
        if deferred:
            # 入口缺少任务 ID 时依次取派发 Span 和最新 Worker 结果。
            read_dispatches = getattr(self.reader, "overview_dispatches", None)
            dispatches = (
                read_dispatches(deferred, self.retention_cutoff) if read_dispatches
                else [row for row in self.reader.read_rows(trace_ids=deferred, node_types=["SPAN"])
                      if raw_span_type(row) == "async_task"]
            )
            resolved = set()
            for row in dispatches:
                root = deferred[row["trace_id"]]
                if record(root["operation"], row):
                    resolved.add(row["trace_id"])
            for trace_id, root in deferred.items():
                if trace_id not in resolved:
                    for worker_root in latest_attempts(root, workers_by_entry[trace_id]):
                        record(root["operation"], worker_root)
        return {key: status for key, (_, status) in tasks.items()}

    def entry_rows(self, start, end):
        """读取查询窗口内通过保留期检查的入口根节点。

        Args:
            start: 窗口起点（含）。
            end: 窗口终点（不含）。

        Returns:
            窗口内可见的入口根节点列表。
        """
        if start == end:
            return []
        rows = self.reader.read_rows(node_types=["ROOT"], start_at=start, end_at=end)
        return [row for row in rows if not worker(row) and self.within_retention(row)]


def sign_snapshot(context, limits, expiry, key):
    """为指定查询范围和 Span 版本边界签发分页快照。

    Args:
        context: 产品、Trace、页大小、定位阶段及查询版本等绑定条件。
        limits: 按 Trace ID 保存的节点首次出现版本上限。
        expiry: 快照到期的 UTC 时间。
        key: HMAC 密钥。

    Returns:
        可回传给 Trace 详情接口的快照字符串。
    """
    value = json.dumps(
        {"context": context, "limits": limits, "expiry": int(expiry.replace(tzinfo=timezone.utc).timestamp())},
        separators=(",", ":"),
    ).encode()
    body = base64.urlsafe_b64encode(value).rstrip(b"=")
    signature = hmac.digest(key, body, sha256).hex()
    return body.decode() + "." + signature


def open_snapshot(token, key, context, now):
    """校验分页快照的签名、绑定条件及有效期。

    Args:
        token: 客户端提供的分页快照字符串。
        key: 用于校验签名的 HMAC 密钥。
        context: 本次查询应匹配的快照绑定条件。
        now: 用于判断到期的 UTC 查询时刻。

    Returns:
        通过校验的快照字典，含查询上下文、版本上限和到期时间。

    Raises:
        QueryError: 快照损坏、签名不符、条件变化或过期时返回 410。
    """
    try:
        body, signature = token.split(".", 1)
        encoded = body.encode("ascii")
        if not hmac.compare_digest(hmac.digest(key, encoded, sha256).hex(), signature):
            raise ValueError("Invalid signature")
        value = json.loads(base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4)))
        expires = datetime.fromtimestamp(value["expiry"], timezone.utc).replace(tzinfo=None)
        # 签名通过后还要校验查询范围和有效期，令牌仅供原详情查询继续翻页。
        if value["context"] != context or expires <= now or context[1] not in value["limits"]:
            raise ValueError("Expired or changed query")
        return value
    except (ValueError, TypeError, KeyError, OverflowError, binascii.Error) as exc:
        raise QueryError(410, "SPAN_SNAPSHOT_EXPIRED", "Span snapshot expired or no longer matches this query") from exc
