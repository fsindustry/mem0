"""监控指标查询接口(只读)。

三个 GET 接口共用一套 Prometheus 时序返回 schema,统一从 monitor_metrics 表读:
- GET /v1/metrics/token    token 用量趋势(按 model_type × model_name)
- GET /v1/metrics/access   API 调用量趋势(按 operation;avg/failure_rate 接口层组合)
- GET /v1/metrics/storage  存储用量趋势(无维度)

迁移自 mem0_3 api/metrics.py,适配 feat per-product(Depends(get_runtime))。
入参 start_time/end_time 按服务器本地时区解析;表存 TIMESTAMPTZ(UTC),查询内部转 UTC。
granularity 不传则按跨度自动:≤6h→10m、≤3d→1h、>3d→1d。
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import get_runtime as require_product_auth
from ..runtime.product import ProductRuntime
from ..token_metrics.context import normalize_traffic_agent_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/metrics", tags=["Metrics"])

_LOCAL_TZ = datetime.now().astimezone().tzinfo

_GRANULARITIES = ("10m", "1h", "1d")
_AUTO_10M_MAX = timedelta(hours=6)
_AUTO_1H_MAX = timedelta(days=3)
_MAX_RANGE = timedelta(days=90)


class MetricsQueryParams:
    """已解析的查询参数:start/end 为 aware 本地时间,granularity 为最终生效值。"""

    __slots__ = ("end", "granularity", "start")

    def __init__(self, start: datetime, end: datetime, granularity: str):
        self.start = start
        self.end = end
        self.granularity = granularity


def _common_params(
    start_time: str = Query(..., description="YYYY-MM-DD HH:MM:SS,本地时区"),
    end_time: str = Query(..., description="YYYY-MM-DD HH:MM:SS,本地时区"),
    granularity: Optional[str] = Query(None, description="10m/1h/1d,不传按跨度自动"),
) -> MetricsQueryParams:
    """三端点共用:解析时间 → 校验范围 → 确定粒度。任一失败直接 400。"""
    start = _parse_local_time(start_time, "start_time")
    end = _parse_local_time(end_time, "end_time")
    _validate_range(start, end)
    return MetricsQueryParams(start, end, _resolve_granularity(start, end, granularity))


def _get_store(runtime: ProductRuntime):
    store = getattr(runtime, "monitor_metrics_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="MONITOR_METRICS_DISABLED: 监控聚合未初始化")
    return store


def _parse_local_time(value: str, field: str) -> datetime:
    """解析 'YYYY-MM-DD HH:MM:SS' 为本地时区 aware datetime。"""
    try:
        naive = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except (ValueError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail=f"INVALID_TIME: {field} 格式应为 YYYY-MM-DD HH:MM:SS") from exc
    return naive.replace(tzinfo=_LOCAL_TZ)


def _resolve_granularity(start: datetime, end: datetime, granularity: Optional[str]) -> str:
    if granularity is not None:
        granularity = granularity.strip()
        if granularity not in _GRANULARITIES:
            raise HTTPException(status_code=400, detail=f"INVALID_GRANULARITY: 可选 {list(_GRANULARITIES)}")
        return granularity
    span = end - start
    if span <= _AUTO_10M_MAX:
        return "10m"
    if span <= _AUTO_1H_MAX:
        return "1h"
    return "1d"


def _fmt_local(dt: datetime) -> str:
    """aware/naive 本地时间 → 'YYYY-MM-DD HH:MM:SS'。"""
    if dt.tzinfo is not None:
        dt = dt.astimezone(_LOCAL_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _validate_range(start: datetime, end: datetime) -> None:
    if start >= end:
        raise HTTPException(status_code=400, detail="INVALID_RANGE: start_time 必须早于 end_time")
    if end - start > _MAX_RANGE:
        raise HTTPException(status_code=400, detail="RANGE_TOO_LARGE: 最大 90 天")


def _split_traffic_agent_ids(raw: Optional[str]) -> List[str]:
    """解析可选的 traffic_agent_id（单值或逗号分隔），空值表示不筛选。"""
    result: List[str] = []
    for part in str(raw or "").split(","):
        value = normalize_traffic_agent_id(part)
        if value and value not in result:
            result.append(value)
    return result


def _build_response(
    series: List[Dict[str, Any]],
    params: MetricsQueryParams,
    warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "data": {"result": series},
        "warnings": warnings or [],
        "meta": {
            "granularity": params.granularity,
            "start": _fmt_local(params.start),
            "end": _fmt_local(params.end),
        },
    }


@router.get("/token", summary="Token 用量趋势")
def metrics_token(
    params: MetricsQueryParams = Depends(_common_params),
    traffic_agent_id: Optional[str] = Query(None, description="调用方 Agent ID；逗号分隔可多选"),
    runtime: ProductRuntime = Depends(require_product_auth),
):
    store = _get_store(runtime)
    agent_ids = _split_traffic_agent_ids(traffic_agent_id)
    # token 序列：消耗趋势（input/output token）+ 限流次数（RPM/TPM）。
    # 全部按 SUM 上卷：token 是累计量，限流是次数，跨桶相加语义一致。
    query_kwargs = dict(
        metric_names=[
            "token_input_tokens",
            "token_output_tokens",
            "token_rpm_limited",
            "token_tpm_limited",
        ],
        start=params.start,
        end=params.end,
        granularity=params.granularity,
        agg="sum",
    )
    if agent_ids:
        query_kwargs["traffic_agent_ids"] = agent_ids
    grouped = store.query(**query_kwargs)
    from ..monitor.store import _tag_from_str

    series: List[Dict[str, Any]] = []
    for (metric_name, tag_str), values in grouped.items():
        tag = _tag_from_str(tag_str)
        metric = {"__name__": metric_name}
        if tag.get("model_type"):
            metric["model_type"] = tag["model_type"]
        if tag.get("model_name"):
            metric["model_name"] = tag["model_name"]
        if tag.get("traffic_agent_id"):
            metric["traffic_agent_id"] = tag["traffic_agent_id"]
        series.append({"metric": metric, "values": values})
    return _build_response(series, params)


@router.get("/access", summary="API 调用量趋势")
def metrics_access(
    params: MetricsQueryParams = Depends(_common_params),
    traffic_agent_id: Optional[str] = Query(None, description="调用方 Agent ID；逗号分隔可多选"),
    runtime: ProductRuntime = Depends(require_product_auth),
):
    store = _get_store(runtime)
    agent_ids = _split_traffic_agent_ids(traffic_agent_id)
    warnings = []
    if not agent_ids:
        warnings.append(
            "ACCESS_P95_APPROXIMATED: 未按 Agent 筛选时，p95 为各 Agent p95 的最大值"
        )
    return _build_response(_access_series(store, params, agent_ids), params, warnings)


@router.get("/storage", summary="存储用量趋势")
def metrics_storage(
    params: MetricsQueryParams = Depends(_common_params),
    runtime: ProductRuntime = Depends(require_product_auth),
):
    store = _get_store(runtime)
    # storage 为累积量,取窗口内最近采样点(agg=last)
    grouped = store.query(
        metric_names=["storage_usage"],
        start=params.start,
        end=params.end,
        granularity=params.granularity,
        agg="last",
    )
    series: List[Dict[str, Any]] = [
        {"metric": {"__name__": "storage_usage"}, "values": values} for values in grouped.values()
    ]
    return _build_response(series, params)


# ---------------------------------------------------------------------------
# access 组合逻辑
# ---------------------------------------------------------------------------
_ACCESS_SUM_METRICS = ("access_call_count", "access_latency_sum_ms", "access_fail_count")
_ACCESS_MAX_METRICS = ("access_max_latency_ms", "access_p95_latency_ms")

_ACCESS_OUTPUT_METRICS: List[Tuple[str, Callable[[Dict[str, int]], Any]]] = [
    ("access_call_count", lambda s: s["call_count"]),
    ("access_avg_latency_ms", lambda s: (s["latency_sum"] / s["call_count"]) if s["call_count"] else 0),
    ("access_max_latency_ms", lambda s: s["max"] if s["call_count"] else 0),
    ("access_p95_latency_ms", lambda s: s["p95"] if s["call_count"] else 0),
    ("access_failure_rate", lambda s: (s["fail_count"] / s["call_count"] * 100.0) if s["call_count"] else 0),
]

_ACCESS_SLOT_FIELDS = {
    "access_call_count": ("call_count", "sum"),
    "access_latency_sum_ms": ("latency_sum", "sum"),
    "access_fail_count": ("fail_count", "sum"),
    "access_max_latency_ms": ("max", "max"),
    "access_p95_latency_ms": ("p95", "max"),
}


def _new_access_slot() -> Dict[str, int]:
    return {"call_count": 0, "latency_sum": 0, "max": 0, "p95": 0, "fail_count": 0}


def _access_series(
    store,
    params: MetricsQueryParams,
    traffic_agent_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    from ..monitor.store import _tag_from_str

    common = dict(
        start=params.start,
        end=params.end,
        granularity=params.granularity,
    )
    if traffic_agent_ids:
        common["traffic_agent_ids"] = traffic_agent_ids
    # sum 查询只消费 sum 类分量、max 查询只消费 max 类分量——严格绑定，避免任一查询
    # 返回超预期 metric 时被误聚合（如 sum 查询夹带 max 值会被当 max 累加，结果偏大）。
    queries = (
        (store.query(metric_names=_ACCESS_SUM_METRICS, agg="sum", **common), "sum"),
        (store.query(metric_names=_ACCESS_MAX_METRICS, agg="max", **common), "max"),
    )
    by_op: Dict[Tuple[str, str], Dict[str, Dict[str, int]]] = {}
    for grouped, mode in queries:
        for (metric_name, tag_str), values in grouped.items():
            mapping = _ACCESS_SLOT_FIELDS.get(metric_name)
            if mapping is None or mapping[1] != mode:
                continue
            tag = _tag_from_str(tag_str)
            operation = tag.get("operation", "")
            agent_id = tag.get("traffic_agent_id", "")
            key = (operation, agent_id)
            field = mapping[0]
            for ts, val in values:
                slot = by_op.setdefault(key, {}).setdefault(ts, _new_access_slot())
                num = int(val)
                slot[field] = slot[field] + num if mode == "sum" else max(slot[field], num)

    series: List[Dict[str, Any]] = []
    for (operation, agent_id), ts_map in by_op.items():
        for metric_name, getter in _ACCESS_OUTPUT_METRICS:
            points = _build_access_points(ts_map, getter)
            if points:
                metric = {"__name__": metric_name, "operation": operation}
                if agent_id:
                    metric["traffic_agent_id"] = agent_id
                series.append({"metric": metric, "values": points})
    return series


def _build_access_points(ts_map: Dict[str, Dict[str, int]], getter) -> List[List[str]]:
    points: List[List[str]] = []
    for ts in sorted(ts_map.keys()):
        val = getter(ts_map[ts])
        points.append([ts, _fmt_number(val)])
    return points


def _fmt_number(val: Any) -> str:
    if isinstance(val, float):
        if val == int(val):
            return str(int(val))
        return f"{val:.4f}".rstrip("0").rstrip(".")
    return str(val)
