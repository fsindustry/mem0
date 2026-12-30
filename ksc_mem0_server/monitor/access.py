"""access 指标内存桶聚合器（10min 粒度，只纳 agentkit 流量）（PG 版）。

从 metrics.py 提取 AccessMetricsBuffer 及相关组件，不含 Prometheus / MetricsMiddleware。

桶生命周期自管：record 在首次创建某桶时挂一个 10min Timer，桶到期自动 flush
落盘，无需独立 flush worker。线程安全：record / _flush_bucket 均持 `self._lock`；
_flush_bucket 持锁 pop 桶后释放锁再写库，避免长事务阻塞 record。

PG 适配：时间全程 aware UTC（表存 TIMESTAMPTZ），桶按 UTC 10min 对齐。
"""

import logging
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# access 指标内存桶（10min 粒度，只纳 agentkit 流量）
# 桶创建时挂 10min Timer，桶到期自动 flush 落盘（无需独立 flush worker）。纯内存，重启/退出丢未到期桶（best-effort）。
_AGENTKIT_TRAFFIC_SOURCE = "agentkit"
_FUNCTION_TO_OPERATION = {"addMemory": "create", "searchMemory": "search"}
_ACCESS_P95_SAMPLE_LIMIT = 2000  # P95 deque 采样上限，超限 FIFO 截断，近似仍可信
_ACCESS_BUCKET_SECONDS = 600.0  # 10min 桶周期，Timer 到期即桶关闭

# access 写入的 5 个分量 metric_name（表内存分量，接口层组合出 avg / failure_rate）
_ACCESS_METRIC_CALL_COUNT = "access_call_count"
_ACCESS_METRIC_LATENCY_SUM = "access_latency_sum_ms"
_ACCESS_METRIC_MAX_LATENCY = "access_max_latency_ms"
_ACCESS_METRIC_P95_LATENCY = "access_p95_latency_ms"
_ACCESS_METRIC_FAIL_COUNT = "access_fail_count"

_TRAFFIC_AGENT_ID_MAX_LEN = 128


def _normalize_traffic_agent_id(raw: str | None) -> str:
    """归一化 X-KSC-AgentId：去空白并截断，口径与 token_metrics 上下文一致。"""
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        raw = next(iter(raw), "")
    return str(raw).strip()[:_TRAFFIC_AGENT_ID_MAX_LEN]


def _floor_10m_utc() -> datetime:
    """当前 UTC 时间向下取整到 10min 桶起点（aware UTC datetime）。

    表存 TIMESTAMPTZ（aware UTC），桶按 UTC 整 10min 对齐。
    """
    ts = datetime.now(timezone.utc)
    return ts.replace(minute=(ts.minute // 10) * 10, second=0, microsecond=0)


class _AccessAgg:
    """单个 (operation, traffic_agent_id, 10min桶) 的累计统计。"""

    __slots__ = ("count", "fail_count", "max_ms", "samples", "sum_ms")

    def __init__(self) -> None:
        self.count = 0
        self.sum_ms = 0
        self.max_ms = 0
        self.fail_count = 0
        self.samples: deque = deque(maxlen=_ACCESS_P95_SAMPLE_LIMIT)

    def add(self, latency_ms: int, failed: bool) -> None:
        self.count += 1
        self.sum_ms += latency_ms
        self.max_ms = max(self.max_ms, latency_ms)
        if failed:
            self.fail_count += 1
        self.samples.append(latency_ms)

    def p95(self) -> int:
        if not self.samples:
            return 0
        ordered = sorted(self.samples)
        # 向上取整的 0.95 分位索引，至少取最后一个样本
        idx = max(0, min(len(ordered) - 1, round(0.95 * (len(ordered) - 1))))
        return int(ordered[idx])

    def snapshot(self) -> dict:
        return {
            "count": self.count,
            "sum_ms": self.sum_ms,
            "max_ms": self.max_ms,
            "p95_ms": self.p95() if self.count else 0,
            "fail_count": self.fail_count,
        }


class AccessMetricsBuffer:
    """access 指标的 10min 内存桶聚合器（只统计 agentkit 流量）。

    桶生命周期自管：record 在首次创建某桶时挂一个 10min Timer，桶到期自动 flush
    落盘，无需独立 flush worker。线程安全：record / _flush_bucket 均持 `self._lock`；
    _flush_bucket 持锁 pop 桶后释放锁再写库，避免长事务阻塞 record。

    `X-KSC-AgentId` 存在时按 Agent 分桶；未传时归入空 Agent key，
    由查询侧跨 Agent 聚合。
    """

    def __init__(self) -> None:
        self._lock = Lock()
        # operation -> {traffic_agent_id: {bucket_utc: _AccessAgg}}
        # 空串表示未传 Agent；不额外维护跨 Agent 汇总桶。
        self._buckets: dict[str, dict] = {"create": {}, "search": {}}
        # (operation, traffic_agent_id, bucket) -> Timer，供 stop cancel
        self._timers: dict[tuple[str, str, datetime], threading.Timer] = {}
        # 落库入口（main.py 构造 store 后注入，延迟取避免循环 import + store 跨 reload）
        self._store_provider: Optional[Callable[[], object]] = None

    def set_store(self, provider: Callable[[], object]) -> None:
        """注入落库 store provider（返回 MonitorMetricsStore 或 None）。main.py 启动时调一次。"""
        self._store_provider = provider

    def record(
        self,
        function_label: str,
        traffic_source: str,
        latency_ms: float,
        status_code: int,
        traffic_agent_id: str = "",
    ) -> None:
        operation = _FUNCTION_TO_OPERATION.get(function_label)
        if operation is None or traffic_source != _AGENTKIT_TRAFFIC_SOURCE:
            return
        latency = round(latency_ms)
        failed = status_code >= 400
        bucket = _floor_10m_utc()
        agent_key = _normalize_traffic_agent_id(traffic_agent_id)
        with self._lock:
            self._add_locked(operation, agent_key, bucket, latency, failed)

    def _add_locked(
        self,
        operation: str,
        traffic_agent_id: str,
        bucket: datetime,
        latency: int,
        failed: bool,
    ) -> None:
        """在持锁状态下累加一个桶；首次创建桶时注册到期 Timer。"""
        per_agent = self._buckets[operation].setdefault(traffic_agent_id, {})
        agg = per_agent.get(bucket)
        if agg is None:
            agg = _AccessAgg()
            per_agent[bucket] = agg
            self._schedule_flush(operation, traffic_agent_id, bucket)
        agg.add(latency, failed)

    def _schedule_flush(
        self, operation: str, traffic_agent_id: str, bucket: datetime
    ) -> None:
        """为新桶注册到期 flush 定时器（在持锁时调用）。

        Timer 在**桶关闭时刻**（bucket + 600s）触发，而非"创建后 600s"——否则首个请求
        落在桶中段（如 19:03）时 Timer 要到 19:13 才触发，比桶边界 19:10 晚。
        interval = bucket + 600s - now，保证低延迟且与桶边界对齐。bucket/now 均为 UTC。
        """
        now = datetime.now(timezone.utc)
        interval = (bucket + timedelta(seconds=_ACCESS_BUCKET_SECONDS) - now).total_seconds()
        # 防御：interval 应在 (0, 600]；异常（时钟回拨/桶已过期）给最小正间隔避免负值/0
        interval = max(min(interval, _ACCESS_BUCKET_SECONDS), 1.0)
        timer = threading.Timer(interval, self._flush_bucket, args=(operation, traffic_agent_id, bucket))
        timer.daemon = True
        timer.start()
        self._timers[(operation, traffic_agent_id, bucket)] = timer

    def _flush_bucket(
        self, operation: str, traffic_agent_id: str, bucket: datetime
    ) -> None:
        """桶到期回调：取桶快照（完整样本）-> 落盘 -> 清理。Timer 线程内执行。

        持锁 pop 桶（原子，与 record 无竞态）后释放锁再 write_rows，避免长事务阻塞 record。
        无数据的桶不写；store 未就绪/落盘失败则丢该桶（best-effort，与重启丢桶同语义）。
        """
        with self._lock:
            per_agent = self._buckets[operation].get(traffic_agent_id, {})
            agg = per_agent.pop(bucket, None)
            if not per_agent:
                self._buckets[operation].pop(traffic_agent_id, None)
            self._timers.pop((operation, traffic_agent_id, bucket), None)
        if agg is None or not agg.count:
            return  # 桶已被 flush / 无请求
        snap = agg.snapshot()  # p95 基于完整样本
        store = self._store_provider() if self._store_provider is not None else None
        if store is None:
            return
        try:
            store.write_rows(
                _access_metric_rows(bucket, operation, snap, traffic_agent_id)
            )
        except Exception:
            logger.warning("[access-metrics] flush bucket=%s op=%s failed, drop", bucket, operation, exc_info=True)

    def stop(self) -> None:
        """进程关闭时 cancel 所有未到期 Timer。不 flush pending 桶（退出丢当前桶，best-effort）。"""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()


def _access_metric_rows(
    bucket: datetime, operation: str, snap: dict, traffic_agent_id: str = ""
) -> list:
    """把单个 (桶, operation, Agent) 的快照转成 monitor_metrics 表行。"""
    from ksc_mem0_server.monitor.store import _tag_to_str

    tag = _tag_to_str({"operation": operation})
    return [
        (bucket, _ACCESS_METRIC_CALL_COUNT, traffic_agent_id, tag, int(snap["count"])),
        (bucket, _ACCESS_METRIC_LATENCY_SUM, traffic_agent_id, tag, int(snap["sum_ms"])),
        (bucket, _ACCESS_METRIC_MAX_LATENCY, traffic_agent_id, tag, int(snap["max_ms"])),
        (bucket, _ACCESS_METRIC_P95_LATENCY, traffic_agent_id, tag, int(snap["p95_ms"])),
        (bucket, _ACCESS_METRIC_FAIL_COUNT, traffic_agent_id, tag, int(snap["fail_count"])),
    ]
