"""Token 用量查询接口（只读）。

对应控制台 Token 监控页的 5 类查询：卡片汇总、趋势、业务过程分布、调用明细、调用详情，
外加一个采集自检端点。数据来自 `token_usage_{pid}`（明细）与 `token_usage_rollup_{pid}`
（30 秒预聚合）。

接口契约见《设计方案》3.7：
- 时间参数三选一：`range` 快捷值 或 `start`+`end` 自定义；
- 粒度与查询范围强绑定（3.7.2），非法组合返回 400；
- 存储统一 UTC，「今天/昨天」按 `timezone` 计算自然日边界；
- token 字段一律整数，耗时单位毫秒。

feat 适配：auth 依赖改为 `ProductRuntime`（从 `ksc_mem0_server.auth` 取 `get_runtime`），
store 从 `runtime.token_metrics_store` 获取，模块启用状态从 `runtime.facts.config` 读取。
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ksc_mem0_server.auth import get_runtime
from ksc_mem0_server.runtime.product import ProductRuntime
from ksc_mem0_server.token_metrics.enums import TAG_ORDER, CallKind, UsageTag
from ksc_mem0_server.token_metrics.context import normalize_traffic_agent_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/token-metrics", tags=["TokenMetrics"])

DEFAULT_TIMEZONE = "Asia/Shanghai"
MAX_RANGE_DAYS = 30
MAX_PAGE_SIZE = 100


class TimeRangeRequest(BaseModel):
    """所有查询接口共用的时间参数（POST JSON body）。"""

    model_config = ConfigDict(populate_by_name=True)

    range: Optional[str] = None
    start: Optional[str] = None
    end: Optional[str] = None
    timezone: Optional[str] = None


class MetricsFilter(TimeRangeRequest):
    """在时间范围基础上增加筛选条件。"""

    tag: Optional[List[str]] = None
    call_kind: Optional[List[str]] = None
    model: Optional[List[str]] = None
    traffic_agent_id: Optional[List[str]] = None

    @field_validator("tag", "call_kind", "model", "traffic_agent_id", mode="before")
    @classmethod
    def _accept_csv_string(cls, value):
        """兼容逗号分隔字符串；后续统一由 `_split_csv` 拆分。"""
        return [value] if isinstance(value, str) else value


class TrendRequest(MetricsFilter):
    bucket: Optional[str] = None


class CallsRequest(MetricsFilter):
    page: int = Field(1, ge=1)
    page_size: int = Field(20, ge=1, le=MAX_PAGE_SIZE)
    order: str = Field("desc", pattern="^(asc|desc)$")

# range → (允许的 bucket, 是否算作"短期范围")
_RANGE_BUCKETS = {
    "1h": ({"30s", "1m", "1h"}, True),
    "today": ({"1m", "1h", "1d"}, False),
    "yesterday": ({"1m", "1h", "1d"}, False),
    "7d": ({"1h", "1d"}, False),
    "30d": ({"1h", "1d"}, False),
    "24h": ({"1h", "1d"}, False),
}


# ---------------------------------------------------------------------------
# 依赖与工具
# ---------------------------------------------------------------------------


def _get_store(runtime: ProductRuntime):
    store = getattr(runtime, "token_metrics_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="TOKEN_METRICS_DISABLED: 计量未初始化")
    return store


def _bad(code: str, msg: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"{code}: {msg}")


def _parse_timezone(name: Optional[str]) -> ZoneInfo:
    if not isinstance(name, str) or not name.strip():
        name = DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise _bad("INVALID_TIMEZONE", f"unknown timezone {name}") from exc


def _split_csv(values: Any) -> List[str]:
    """兼容 JSON 数组与逗号分隔字符串两种写法。"""
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    out: List[str] = []
    for raw in values:
        for part in str(raw).split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _split_traffic_agent_ids(values: Any) -> List[str]:
    """调用方 Agent 筛选值：兼容数组/逗号分隔，归一化口径与请求头一致。"""
    result: List[str] = []
    for raw in _split_csv(values):
        value = normalize_traffic_agent_id(raw)
        if value and value not in result:
            result.append(value)
    return result


def _agent_kwargs(agent_ids: List[str]) -> Dict[str, Any]:
    """仅在确有 Agent 筛选时附加关键字参数，保持旧 store 调用兼容。"""
    return {"traffic_agent_ids": agent_ids} if agent_ids else {}


def _validate_filters(tags: List[str], kinds: List[str]) -> None:
    valid_tags = {t.value for t in UsageTag}
    for t in tags:
        if t not in valid_tags:
            raise _bad("INVALID_TAG", f"unknown usage_tag {t}")
    valid_kinds = {k.value for k in CallKind}
    for k in kinds:
        if k not in valid_kinds:
            raise _bad("INVALID_CALL_KIND", f"unknown call_kind {k}")


def _parse_iso(value: str, tz: ZoneInfo, field_name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _bad("INVALID_RANGE", f"{field_name} is not ISO8601: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _resolve_range(
    range_name: Optional[str],
    start: Optional[str],
    end: Optional[str],
    tz: ZoneInfo,
) -> tuple[datetime, datetime, Optional[str]]:
    """解析时间范围，返回 (start_utc, end_utc, range_preset)。

    自定义范围返回 preset=None；否则返回快捷值本身用于粒度校验。
    """
    if start or end:
        if not (start and end):
            raise _bad("INVALID_RANGE", "start 与 end 必须成对出现")
        if range_name:
            raise _bad("INVALID_RANGE", "range 与 start/end 不能同时使用")
        start_dt = _parse_iso(start, tz, "start")
        end_dt = _parse_iso(end, tz, "end")
        if start_dt >= end_dt:
            raise _bad("INVALID_RANGE", "start 必须早于 end")
        if end_dt - start_dt > timedelta(days=MAX_RANGE_DAYS):
            raise _bad("RANGE_TOO_LARGE", f"自定义范围最大 {MAX_RANGE_DAYS} 天")
        return start_dt, end_dt, None

    name = (range_name or "1h").strip()
    now = datetime.now(tz)
    if name == "1h":
        return now - timedelta(hours=1), now, "1h"
    if name == "24h":
        return now - timedelta(hours=24), now, "24h"
    if name in ("today", "yesterday"):
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if name == "yesterday":
            day_start -= timedelta(days=1)
        return day_start.astimezone(timezone.utc), (day_start + timedelta(days=1)).astimezone(timezone.utc), name
    if name == "7d":
        return now - timedelta(days=7), now, "7d"
    if name == "30d":
        return now - timedelta(days=30), now, "30d"
    raise _bad("INVALID_RANGE", f"unknown range {name}")


def _default_bucket(preset: Optional[str]) -> str:
    """未显式传 bucket 时按范围选默认粒度（需求 3.2.1 的默认粒度表）。

    - 近 1 小时 / 今天 / 昨天 → 1m
    - 7 天 / 30 天 / 近 24 小时 / 自定义 → 1h
    """
    if preset in (None, "7d", "30d", "24h"):
        return "1h"
    return "1m"


def _check_bucket(bucket: str, start: datetime, end: datetime, preset: Optional[str]) -> None:
    """粒度与范围强绑定：非法组合直接 400，避免前端传出灾难性查询。"""
    if bucket not in ("30s", "1m", "1h", "1d"):
        raise _bad("INVALID_BUCKET", f"unknown bucket {bucket}")

    if preset is not None:
        allowed = _RANGE_BUCKETS[preset][0]
        if bucket not in allowed:
            raise _bad("INVALID_BUCKET_RANGE", f"bucket={bucket} 不适用于 range={preset}")
        return

    # 自定义范围：仅允许 小时/天（即使跨度很小，也不开放分钟级）
    if bucket not in ("1h", "1d"):
        raise _bad("INVALID_BUCKET_RANGE", "自定义范围仅支持 1h/1d 粒度")
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise _bad("RANGE_TOO_LARGE", f"自定义范围最大 {MAX_RANGE_DAYS} 天")


def _fmt(dt: Optional[datetime], tz: ZoneInfo) -> Optional[str]:
    """响应中的时间统一按查询时区输出（带偏移），前端不再做转换。

    `/trend` 的 `ts` 由 store 侧按同一偏移生成，两者口径一致。
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).isoformat()


def _jsonable(value: Any, tz: ZoneInfo) -> Any:
    if isinstance(value, datetime):
        return _fmt(value, tz)
    if isinstance(value, dict):
        return {k: _jsonable(v, tz) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v, tz) for v in value]
    return value


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@router.post("/summary", summary="Token 用量卡片汇总")
async def token_metrics_summary(
    body: MetricsFilter = MetricsFilter(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    tz = _parse_timezone(body.timezone)
    tags = _split_csv(body.tag)
    kinds = _split_csv(body.call_kind)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters(tags, kinds)
    start_dt, end_dt, _ = _resolve_range(body.range, body.start, body.end, tz)

    store = _get_store(runtime)
    raw = await asyncio.to_thread(
        store.summary, start_dt, end_dt, tags, kinds, **_agent_kwargs(agent_ids)
    )
    chat = raw.get(CallKind.CHAT.value, {})
    emb = raw.get(CallKind.EMBEDDING.value, {})
    rerank = raw.get(CallKind.RERANK.value, {})
    return {
        "range": {"start": _fmt(start_dt, tz), "end": _fmt(end_dt, tz)},
        "chat": {
            "cache_hit_tokens": chat.get("cache_hit_tokens", 0),
            "cache_miss_tokens": chat.get("cache_miss_tokens", 0),
            "output_tokens": chat.get("output_tokens", 0),
            "call_count": chat.get("call_count", 0),
        },
        "embedding": {
            "input_tokens": emb.get("input_tokens", 0),
            "call_count": emb.get("call_count", 0),
        },
        "rerank": {
            "input_tokens": rerank.get("input_tokens", 0),
            "missing_count": rerank.get("missing_count", 0),
            "call_count": rerank.get("call_count", 0),
        },
        "totals": {
            "call_count": sum(v.get("call_count", 0) for v in raw.values()),
            "error_count": sum(v.get("error_count", 0) for v in raw.values()),
            "missing_count": sum(v.get("missing_count", 0) for v in raw.values()),
        },
    }


@router.post("/trend", summary="Token 用量趋势")
async def token_metrics_trend(
    body: TrendRequest = TrendRequest(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    """`bucket` 不传时按 range 自动选择：1h/today/yesterday → 1m，7d/30d/24h/自定义 → 1h。"""
    tz = _parse_timezone(body.timezone)
    tags = _split_csv(body.tag)
    kinds = _split_csv(body.call_kind)
    models = _split_csv(body.model)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters(tags, kinds)
    start_dt, end_dt, preset = _resolve_range(body.range, body.start, body.end, tz)
    bucket = body.bucket
    if bucket is None:
        bucket = _default_bucket(preset)
    _check_bucket(bucket, start_dt, end_dt, preset)

    store = _get_store(runtime)
    offset_minutes = int((end_dt.astimezone(tz).utcoffset() or timedelta()).total_seconds() // 60)
    points = await asyncio.to_thread(
        store.trend,
        start_dt,
        end_dt,
        bucket,
        tags,
        kinds,
        offset_minutes,
        models,
        **_agent_kwargs(agent_ids),
    )
    return {"bucket": bucket, "points": _jsonable(points, tz)}


@router.post("/models", summary="可筛选的模型列表")
async def token_metrics_models(
    body: MetricsFilter = MetricsFilter(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    """返回时间范围内实际参与调用的模型，供趋势页「全部模型」下拉使用。"""
    tz = _parse_timezone(body.timezone)
    kinds = _split_csv(body.call_kind)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters([], kinds)
    start_dt, end_dt, _ = _resolve_range(body.range, body.start, body.end, tz)

    store = _get_store(runtime)
    by_kind = await asyncio.to_thread(
        store.active_models, start_dt, end_dt, kinds, **_agent_kwargs(agent_ids)
    )
    flat: List[str] = []
    for names in by_kind.values():
        for name in names:
            if name not in flat:
                flat.append(name)
    return {
        "models": flat,
        "by_kind": by_kind,
        "range": {"start": _fmt(start_dt, tz), "end": _fmt(end_dt, tz)},
    }


def _module_enabled(runtime: ProductRuntime) -> Dict[str, Dict[str, bool]]:
    """各业务过程的启用状态（供卡片「已开启」徽标）。

    `enabled` 表示当前是否在产生用量；`configurable` 表示该过程是否受独立开关
    控制。前端只对 `configurable=true` 的过程渲染「已开启/已关闭」徽标，
    核心能力（生成/检索记忆）恒为启用且不可关闭，不显示徽标。
    """
    flags = {
        "memory_generation": {"enabled": True, "configurable": False},
        "memory_retrieval": {"enabled": True, "configurable": False},
        "user_profile": {"enabled": True, "configurable": True},
        "session_summary": {"enabled": True, "configurable": True},
        "memory_summary": {"enabled": True, "configurable": True},
        "shared_memory": {"enabled": False, "configurable": True},
    }
    try:
        cfg = runtime.facts.config
        flags["user_profile"]["enabled"] = bool(getattr(cfg, "profile_enabled", True))
        flags["session_summary"]["enabled"] = bool(getattr(cfg, "summary_enabled", True))
        flags["memory_summary"]["enabled"] = bool(getattr(cfg, "digests_enabled", True))
        shared_space_store = getattr(runtime, "shared_space_store", None)
        if shared_space_store is not None:
            flags["shared_memory"]["enabled"] = shared_space_store.count_spaces() > 0
    except Exception:
        logger.debug("resolve module enabled flags failed", exc_info=True)
    return flags


@router.post("/by-tag", summary="按业务过程分布")
async def token_metrics_by_tag(
    body: MetricsFilter = MetricsFilter(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    tz = _parse_timezone(body.timezone)
    tags = _split_csv(body.tag)
    kinds = _split_csv(body.call_kind)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters(tags, kinds)
    start_dt, end_dt, _ = _resolve_range(body.range, body.start, body.end, tz)

    store = _get_store(runtime)
    items = await asyncio.to_thread(
        store.by_tag, start_dt, end_dt, tags, kinds, **_agent_kwargs(agent_ids)
    )
    if tags:
        # 传 tag 时按筛选只返回所选业务过程；不传则固定 6 项（见 3.7.5）
        items = [i for i in items if i["usage_tag"] in tags]
    enabled = _module_enabled(runtime)
    for item in items:
        flags = enabled.get(item["usage_tag"], {})
        item["enabled"] = flags.get("enabled", False)
        item["configurable"] = flags.get("configurable", False)
    return {"items": items, "range": {"start": _fmt(start_dt, tz), "end": _fmt(end_dt, tz)}}


@router.post("/calls", summary="调用明细列表")
async def token_metrics_calls(
    body: CallsRequest = CallsRequest(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    tz = _parse_timezone(body.timezone)
    tags = _split_csv(body.tag)
    kinds = _split_csv(body.call_kind)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters(tags, kinds)

    # 明细列表独立时间范围：近 1 小时 / 近 24 小时 / 自定义
    if body.start or body.end:
        start_dt, end_dt, _ = _resolve_range(None, body.start, body.end, tz)
    else:
        preset = body.range or "1h"
        if preset == "24h":
            start_dt, end_dt, _ = _resolve_range("24h", None, None, tz)
        elif preset == "1h":
            start_dt, end_dt, _ = _resolve_range("1h", None, None, tz)
        else:
            raise _bad("INVALID_RANGE", "明细列表仅支持 1h / 24h / 自定义")

    store = _get_store(runtime)
    total, items = await asyncio.to_thread(
        store.list_calls,
        start_dt,
        end_dt,
        tags,
        kinds,
        body.page,
        body.page_size,
        body.order,
        **_agent_kwargs(agent_ids),
    )
    return {"total": total, "page": body.page, "page_size": body.page_size, "items": _jsonable(items, tz)}


@router.get("/calls/{request_id}", summary="单次业务操作的调用详情")
async def token_metrics_call_detail(
    request_id: str,
    timezone_: Optional[str] = Query(None, alias="timezone"),
    runtime: ProductRuntime = Depends(get_runtime),
):
    tz = _parse_timezone(timezone_)
    store = _get_store(runtime)
    detail = await asyncio.to_thread(store.call_detail, request_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"REQUEST_ID_NOT_FOUND: {request_id}")
    return _jsonable(detail, tz)


@router.post("/rate-limits", summary="模型被限流次数（RPM / TPM）")
async def token_metrics_rate_limits(
    body: MetricsFilter = MetricsFilter(),
    runtime: ProductRuntime = Depends(get_runtime),
):
    """按查询时间范围统计被限流拒绝的请求数。

    - RPM：每分钟请求数超限（网管 `RPM Ratelimit` / 旧值 `Too Many Requests`）
    - TPM：每分钟 token 数超限（网关 `TPM Ratelimit`）

    每个模型类型固定返回一行：
    - `has_data=false` 表示该类模型在该时段没有任何调用 → 前端展示「暂无数据」；
    - `has_data=true` 且 `count=0` 表示有调用但未被限流 → 前端展示 0。

    `details` 为按模型名拆分的明细（`[{model, count}]`），`models` 是它的模型名
    投影，`count` 是合计。需求文档要求「每类模型汇总一行，多模型时列出名称」，
    前端若改成每模型一行可直接渲染 `details`。
    """
    tz = _parse_timezone(body.timezone)
    kinds = _split_csv(body.call_kind)
    agent_ids = _split_traffic_agent_ids(body.traffic_agent_id)
    _validate_filters([], kinds)
    start_dt, end_dt, _ = _resolve_range(body.range, body.start, body.end, tz)

    store = _get_store(runtime)
    limits, active = await asyncio.gather(
        asyncio.to_thread(store.rate_limits, start_dt, end_dt, kinds, **_agent_kwargs(agent_ids)),
        asyncio.to_thread(store.active_models, start_dt, end_dt, kinds, **_agent_kwargs(agent_ids)),
    )

    def build(metric: str) -> List[Dict[str, Any]]:
        rows = []
        for kind in CallKind:
            if kinds and kind.value not in kinds:
                continue
            per_model = limits.get(kind.value, {})
            names = list(active.get(kind.value, []))
            # 明细里出现过但聚合表尚无记录的模型（如刚写入）也要列出
            names.extend(m for m in per_model if m not in names)
            details = [{"model": m, "count": per_model.get(m, {}).get(metric, 0)} for m in names]
            rows.append(
                {
                    "call_kind": kind.value,
                    "models": names,
                    "details": details,
                    "count": sum(d["count"] for d in details),
                    "has_data": bool(details),
                }
            )
        return rows

    return {
        "rpm": build("rpm"),
        "tpm": build("tpm"),
        "range": {"start": _fmt(start_dt, tz), "end": _fmt(end_dt, tz)},
    }


@router.get("/self-check", summary="采集自检")
async def token_metrics_self_check(runtime: ProductRuntime = Depends(get_runtime)):
    store = getattr(runtime, "token_metrics_store", None)
    writer = getattr(runtime, "token_metrics_writer", None)
    rollup = getattr(runtime, "token_metrics_rollup", None)

    if store is None or writer is None:
        return {"enabled": False, "message": "token metrics disabled"}
    stats: Dict[str, Any] = writer.stats()
    stats["enabled"] = True
    stats["detail_table"] = store.detail_table
    stats["rollup_table"] = store.rollup_table
    stats["tags"] = [t.value for t in TAG_ORDER]
    if rollup is not None:
        stats["rollup"] = rollup.stats()
    return stats
