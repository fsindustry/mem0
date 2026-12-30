"""monitor_metrics 表的写入链路后台 worker（PG 版）。

均按 10min 周期运行（范式A：`_stop_event.wait(interval)` 可中断），线程骨架
start/stop/is_alive/join。只纳入 `X-Traffic-Source=agentkit` 流量（storage 除外，
物理占用与流量来源无关）。不接 watchdog，由 ProductRuntime 管理生命周期。

- `TokenMetricsCollector`    从 token_usage 明细聚合 -> 写表（token input/output + RPM/TPM 限流）
- `StorageMetricsCollector`  PG pg_total_relation_size 求和 -> 写表（storage_usage）

access 不在本模块：其落盘由 `access.py` 的 `AccessMetricsBuffer` 桶到期 Timer 自触发，
无独立 worker。
"""

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .store import MonitorMetricsStore, _EMPTY_TAG_STR, _tag_to_str

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 600.0  # 10min

# token 写入的 metric_name
_TOKEN_METRIC_INPUT = "token_input_tokens"
_TOKEN_METRIC_OUTPUT = "token_output_tokens"
_TOKEN_METRIC_RPM_LIMITED = "token_rpm_limited"
_TOKEN_METRIC_TPM_LIMITED = "token_tpm_limited"

# 限流 error_type -> 限流类型（与 token_metrics/store.py 的 _LIMIT_ERROR_TYPE_TO_METRIC 一致）
_TOKEN_LIMIT_RPM = "rpm_limited"
_TOKEN_LIMIT_TPM = "tpm_limited"

# call_kind -> model_type 映射
_CALL_KIND_TO_MODEL_TYPE = {
    "chat": "llm",
    "embedding": "embedding",
    "rerank": "rerank",
}


def _floor_10m_utc() -> datetime:
    """当前 UTC 时间向下取整到 10min 桶起点（aware UTC datetime）。表存 UTC。"""
    ts = datetime.now(timezone.utc)
    return ts.replace(minute=(ts.minute // 10) * 10, second=0, microsecond=0)


class _Base10mWorker:
    """范式A 骨架：对齐 10min 桶边界触发 + 可中断等待 + 异常不退出。子类实现 `_round()`。"""

    worker_name = "monitor-base"

    def __init__(self, stop_event: Optional[threading.Event], interval_seconds: float):
        self._stop_event = stop_event or threading.Event()
        self._interval = max(float(interval_seconds), 1.0)
        self._thread: Optional[threading.Thread] = None
        self._runs = 0
        self._last_error: Optional[str] = None

    # 线程骨架契约
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name=self.worker_name, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _seconds_to_next_bucket(self, now: Optional[datetime] = None) -> float:
        """距下一个 10min 桶边界的秒数（对齐整点触发）。

        now 默认取当前 UTC 时间；可传入便于测试。桶边界定义与 _floor_10m_utc 一致。
        """
        if now is None:
            now = datetime.now(timezone.utc)
        bucket = now.replace(minute=(now.minute // 10) * 10, second=0, microsecond=0)
        next_boundary = bucket + timedelta(minutes=10)
        return (next_boundary - now).total_seconds()

    def _run(self) -> None:
        logger.info("[%s] started interval=%ss (aligned to 10m boundary)", self.worker_name, self._interval)
        # 首轮等到下个桶边界（整点）触发，与 access 桶到期语义一致；之后每轮也在整点
        if self._stop_event.wait(max(self._seconds_to_next_bucket(), 1.0)):
            logger.info("[%s] stopped", self.worker_name)
            return
        while not self._stop_event.is_set():
            try:
                self._round()
                self._runs += 1
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("[%s] round failed: %s", self.worker_name, exc, exc_info=True)
            # 等到下一个 10min 桶边界（整点触发），而非固定 interval；兜底防时钟异常
            wait = max(self._seconds_to_next_bucket(), 1.0)
            if self._stop_event.wait(wait):
                break
        logger.info("[%s] stopped", self.worker_name)

    def _round(self) -> None:
        raise NotImplementedError

    def stats(self) -> Dict[str, Any]:
        return {
            "interval_seconds": self._interval,
            "runs": self._runs,
            "last_error": self._last_error,
            "alive": self.is_alive(),
        }


class TokenMetricsCollector(_Base10mWorker):
    """从 token_usage 明细按 agentkit 聚合 10min 桶 -> 写 monitor_metrics 表。

    只写 Agent 级行：真实 ID 或空串；不额外写跨 Agent 汇总行。

    依赖 token_metrics 子系统：若 token_metrics_store / detail_table 不可用则跳过。
    """

    worker_name = "monitor-token-collector"

    def __init__(
        self,
        store: MonitorMetricsStore,
        token_store,
        stop_event: Optional[threading.Event] = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    ):
        super().__init__(stop_event, interval_seconds)
        self._store = store
        self._token_store = token_store  # TokenMetricsStore 或 None
        self._last_bucket: Optional[datetime] = None  # 上一轮处理到的桶（续算）

    def _round(self) -> None:
        if self._token_store is None:
            return  # token_metrics 未启用
        detail_table = getattr(self._token_store, "detail_table", None)
        if not detail_table:
            return
        now_bucket = _floor_10m_utc()
        start_bucket = self._last_bucket if self._last_bucket is not None else (now_bucket - timedelta(minutes=10))
        if start_bucket >= now_bucket:
            return
        rows = self._aggregate(start_bucket, now_bucket, detail_table)
        if rows:
            self._store.write_rows(rows)
        self._last_bucket = now_bucket
        logger.debug("[%s] aggregated window=[%s,%s) rows=%d", self.worker_name, start_bucket, now_bucket, len(rows))

    def _aggregate(
        self, start_bucket: datetime, end_bucket: datetime, detail_table: str
    ) -> List[Tuple[Any, str, str, str, int]]:
        """按 occurred_at(UTC) 向下取整到 10min 桶聚合 input/output token + RPM/TPM 限流次数。

        PG 版：时间全程 aware UTC，start/end 桶已是 UTC aware，直接传 PG 过滤 occurred_at。
        10 分钟桶表达式用 date_trunc('hour', ...) + INTERVAL '10 minutes' * FLOOR(minute/10)。
        SUM(error_type=%s) -> SUM(CASE WHEN error_type=%s THEN 1 ELSE 0 END)。
        psycopg3 无 %% 转义，反引号 -> 双引号。
        """
        sql = (
            f"SELECT"
            f" date_trunc('hour', occurred_at)"
            f" + INTERVAL '10 minutes' * FLOOR(EXTRACT(minute FROM occurred_at)::int / 10) AS bucket,"
            f" call_kind, model, traffic_agent_id,"
            f" SUM(input_tokens), SUM(output_tokens),"
            f" SUM(CASE WHEN error_type=%s THEN 1 ELSE 0 END) AS rpm_cnt,"
            f" SUM(CASE WHEN error_type=%s THEN 1 ELSE 0 END) AS tpm_cnt"
            f' FROM "{detail_table}"'
            f" WHERE traffic_source='agentkit' AND occurred_at >= %s AND occurred_at < %s"
            f" GROUP BY bucket, call_kind, model, traffic_agent_id"
        )
        rows: List[Tuple[Any, str, str, str, int]] = []
        for row in self._token_store._fetch(
            sql,
            (_TOKEN_LIMIT_RPM, _TOKEN_LIMIT_TPM, start_bucket, end_bucket),
        ):
            bucket, call_kind, model, traffic_agent_id, in_tokens, out_tokens, rpm_cnt, tpm_cnt = row
            # PG date_trunc + INTERVAL 返回 TIMESTAMPTZ；统一成 aware UTC datetime。
            if isinstance(bucket, datetime):
                if bucket.tzinfo is None:
                    bucket = bucket.replace(tzinfo=timezone.utc)
                else:
                    bucket = bucket.astimezone(timezone.utc)
            else:
                continue
            model_type = _CALL_KIND_TO_MODEL_TYPE.get(str(call_kind))
            if model_type is None:
                continue
            tag = _tag_to_str({"model_type": model_type, "model_name": str(model or "")})
            in_val = int(in_tokens or 0)
            out_val = int(out_tokens or 0)
            rpm_val = int(rpm_cnt or 0)
            tpm_val = int(tpm_cnt or 0)
            # 4 类分量凡该 (call_kind,model) 有明细行就写（0 也写），让序列在有调用桶连续。
            # output 仅 llm（embedding/rerank 语义无 output，不写 output 行）。
            # 只写 Agent 级行：有 ID 写 ID，无 ID 写空串；不额外写跨 Agent 汇总行。
            agent_id = str(traffic_agent_id or "")
            rows.append((bucket, _TOKEN_METRIC_INPUT, agent_id, tag, in_val))
            if model_type == "llm":
                rows.append((bucket, _TOKEN_METRIC_OUTPUT, agent_id, tag, out_val))
            rows.append((bucket, _TOKEN_METRIC_RPM_LIMITED, agent_id, tag, rpm_val))
            rows.append((bucket, _TOKEN_METRIC_TPM_LIMITED, agent_id, tag, tpm_val))
        return rows


class StorageMetricsCollector(_Base10mWorker):
    """采 PG 各业务表 pg_total_relation_size 求和 -> 写 storage_usage。

    全量采集（不做 agentkit 过滤，磁盘物理占用与流量来源无关）。
    表名从 get_settings() 取（collection_facts/profile/summary/membox/memscene/shared）。
    用当前 schema 下的表大小求和；连接池已在 product 库中，current_schema() 即目标 schema。
    """

    worker_name = "monitor-storage-collector"

    def __init__(
        self,
        store: MonitorMetricsStore,
        pool,
        stop_event: Optional[threading.Event] = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    ):
        super().__init__(stop_event, interval_seconds)
        self._store = store
        self._pool = pool

    def _round(self) -> None:
        bucket = _floor_10m_utc()
        try:
            data_size = self._collect_storage_bytes()
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("[%s] collect failed: %s", self.worker_name, exc, exc_info=True)
            return
        if data_size is None:
            return
        self._store.write_rows([(bucket, "storage_usage", "", _EMPTY_TAG_STR, int(data_size))])
        logger.debug("[%s] wrote storage_usage=%s", self.worker_name, data_size)

    def _collect_storage_bytes(self) -> Optional[int]:
        """查 PG pg_total_relation_size 求和。返回字节数或 None（无表）。"""
        table_names = self._table_names()
        if not table_names:
            return None
        sql = (
            "SELECT COALESCE(SUM(pg_total_relation_size(c.oid)), 0)"
            " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = current_schema() AND c.relname = ANY(%s)"
        )
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (table_names,))
                row = cur.fetchone()
        if not row:
            return None
        return int(row[0] or 0)

    @staticmethod
    def _table_names() -> List[str]:
        """从 get_settings() 取 6 张 pgvector 表名 + token_usage 明细/聚合表。

        pg_total_relation_size 含 TOAST + 索引，反映磁盘真实占用。
        """
        from ksc_mem0_server.config import get_settings

        s = get_settings()
        return [
            s.collection_facts,
            s.collection_profile,
            s.collection_summary,
            s.collection_membox,
            s.collection_memscene,
            s.collection_shared,
        ]
