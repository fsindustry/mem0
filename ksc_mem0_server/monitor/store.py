"""监控指标聚合表 `monitor_metrics_{pid}` 的读写入口（PG 版）。

- 指标行模型：一行 = (10min 桶, metric_name, tag, value)。维度（token 的 model_type/model_name、
  access 的 operation、storage 无）合并进 tag JSON 串，只放非空 key，消除稀疏列。
- value 一律 BIGINT 整数；avg / failure_rate 在接口层从分量组合，不落小数。
- 时间统一存 TIMESTAMPTZ（aware UTC）；查询时 aware UTC 直接传 PG。
- 查询拉 10m 原始行后在 Python 层按粒度上卷（sum/max/last）；已出现的序列在查询
  窗口内补 0（填满 [start, end)），完全没出现过的序列不返回。

PG 适配（psycopg3 ConnectionPool）：
- `with self._pool.connection() as conn:` 上下文管理连接，自动 commit/rollback；
- DDL：TIMESTAMPTZ / now() / CREATE INDEX IF NOT EXISTS；
- UPSERT：ON CONFLICT (sampled_at, metric_name, tag) DO UPDATE SET value=EXCLUDED.value。
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from ..table_naming import normalize_table_suffix

logger = logging.getLogger(__name__)

MONITOR_METRICS_PREFIX = "monitor_metrics"

# 指标行表 DDL：维度合并进 tag 列（VARCHAR 存 JSON 串，直接做主键）。
# 幂等性靠 Python 侧 _tag_to_str 的 sort_keys + 紧凑 separators 保证同一逻辑 tag 串一致。
# 复合主键保证同一 (桶, metric, tag) 幂等覆盖，支持 worker 重算。
_DDL = """
CREATE TABLE IF NOT EXISTS "{table}" (
  sampled_at  TIMESTAMPTZ  NOT NULL,
  metric_name VARCHAR(64)  NOT NULL,
  tag         VARCHAR(255) NOT NULL,
  value       BIGINT       NOT NULL DEFAULT 0,
  created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
  PRIMARY KEY (sampled_at, metric_name, tag)
)
"""

_INDEX_DDL = 'CREATE INDEX IF NOT EXISTS "idx_{table}_metric_time" ON "{table}" (metric_name, sampled_at)'

# 写入列（created_at 由 DEFAULT 填充）
_COLUMNS = ("sampled_at", "metric_name", "tag", "value")
_INSERT_SQL = (
    'INSERT INTO "{table}" (' + ",".join(f'"{c}"' for c in _COLUMNS) + ")"
    " VALUES (" + ",".join(["%s"] * len(_COLUMNS)) + ")"
    " ON CONFLICT (sampled_at, metric_name, tag) DO UPDATE SET value = EXCLUDED.value"
)

_BUCKET_STEP = {
    "10m": timedelta(minutes=10),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}

# 上卷聚合方式：sum / max / last。last 取窗口内最近一次采样点（累积量用）。
_AGG_SUM = "sum"
_AGG_MAX = "max"
_AGG_LAST = "last"

# tag 维度的固定 key 集合（只放非空值）。token 用 model_type/model_name，access 用 operation。
_TAG_KEYS = ("model_type", "model_name", "operation")
_EMPTY_TAG_STR = "{}"


def _tag_to_str(d: dict) -> str:
    """维度 dict -> 规范 JSON 串（只含非空 key，sort_keys，紧凑分隔）。

    sort_keys + 紧凑 separators 保证同一逻辑 tag 串一致 -> VARCHAR 主键幂等。
    """
    return json.dumps({k: d[k] for k in _TAG_KEYS if d.get(k)}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _tag_from_str(s: str) -> dict:
    """JSON 串 -> 维度 dict（容错：空串/None -> {}）。"""
    if not s:
        return {}
    return json.loads(s)


def _to_aware_utc(value: datetime) -> datetime:
    """aware 原样（若非 UTC 则转 UTC）；naive 假设已是 UTC，补 tzinfo。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _floor_10m(value: datetime) -> datetime:
    return value.replace(minute=(value.minute // 10) * 10, second=0, microsecond=0)


def _floor_to_bucket(value: datetime, granularity: str) -> datetime:
    if granularity == "10m":
        return _floor_10m(value)
    if granularity == "1h":
        return value.replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _fmt_local(ts: datetime) -> str:
    """aware UTC -> 'YYYY-MM-DD HH:MM:SS' 字符串（返回 schema 要求）。

    存储统一 aware UTC；返回给接口层时按 UTC 格式化（与旧版 naive 本地时间口径
    一致，因为 PG 版时间链路全程 UTC）。
    """
    aware = _to_aware_utc(ts)
    return aware.strftime("%Y-%m-%d %H:%M:%S")


class MonitorMetricsStore:
    """指标行表的读写入口。所有方法同步，异步接口由调用方 to_thread 包装。"""

    def __init__(self, pool, product_id: str):
        self._pool = pool
        self.product_id = product_id
        self.table = f"{MONITOR_METRICS_PREFIX}_{normalize_table_suffix(product_id)}"
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_DDL.format(table=self.table))
                cur.execute(_INDEX_DDL.format(table=self.table))
            conn.commit()
        logger.info("[monitor_metrics] table ready table=%s", self.table)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def write_rows(self, rows: Sequence[tuple]) -> int:
        """批量 upsert 指标行；重复写同 (桶, metric, tag) 覆盖（幂等，支持重算）。

        rows 元组顺序：(sampled_at, metric_name, tag_str, value)
        sampled_at 可 aware 或 naive，内部转 aware UTC 落库（TIMESTAMPTZ）。
        tag_str 为 JSON 串（如 '{"model_name":"glm-5.2","model_type":"llm"}'），插入 tag VARCHAR 列。
        """
        if not rows:
            return 0
        payload = [
            (_to_aware_utc(r[0]), str(r[1]), str(r[2]), int(r[3]))
            for r in rows
        ]
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(_INSERT_SQL.format(table=self.table), payload)
            conn.commit()
        return len(payload)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def query(
        self,
        metric_names: Sequence[str],
        start: datetime,
        end: datetime,
        granularity: str,
        agg: str = _AGG_SUM,
    ) -> Dict[Tuple[str, str], List[Tuple[str, str]]]:
        """按粒度上卷查询，返回按 (metric_name, tag_str) 分组的时间序列。

        表存 TIMESTAMPTZ（aware UTC），入参 start/end（aware，任意时区）内部转 aware UTC 查表。
        返回: {(metric_name, tag_str): [(ts_local_str, value_str), ...]}
        - 10m 粒度：每桶原值
        - 1h/1d 粒度：Python 层按上卷桶聚合（agg：sum/max/last）
        - 无数据序列在查询窗口 [start, end) 内按 granularity 补 "0"（首前末后也补，
          即已出现序列填满整个窗口）；完全没出现过的序列不在此结果中。采样值转字符串
        """
        if not metric_names:
            return {}
        if granularity not in _BUCKET_STEP:
            raise ValueError(f"unsupported granularity: {granularity}")
        if agg not in (_AGG_SUM, _AGG_MAX, _AGG_LAST):
            raise ValueError(f"unsupported agg: {agg}")

        placeholders = ",".join(["%s"] * len(metric_names))
        sql = (
            f'SELECT sampled_at, metric_name, tag, value'
            f' FROM "{self.table}"'
            f" WHERE metric_name IN ({placeholders})"
            f" AND sampled_at >= %s AND sampled_at < %s"
            f" ORDER BY sampled_at"
        )
        start_utc = _to_aware_utc(start)
        end_utc = _to_aware_utc(end)
        params = tuple(metric_names) + (start_utc, end_utc)
        rows = self._fetch(sql, params)

        return self._rollup(rows, granularity, agg, start_utc, end_utc)

    def _rollup(
        self,
        rows: List[tuple],
        granularity: str,
        agg: str,
        window_start: Optional[datetime] = None,
        window_end: Optional[datetime] = None,
    ) -> Dict[Tuple[str, str], List[Tuple[str, str]]]:
        """把 10m 原始行按上卷桶聚合成分组序列（表存 UTC，直接分桶）。

        无数据补 0：已出现的序列在查询窗口 [window_start, window_end) 内按 granularity
        填缺失桶为 "0"（首前末后也补，填满整个窗口）。完全没出现过的序列不在此结果中。
        window_start/end 为 None 时回退到序列首末桶之间补 0（旧语义，兼容）。
        """
        # labels -> {bucket_utc -> [values...]}（last 需保留末点时间序，rows 已按 sampled_at 排序）
        grouped: Dict[Tuple[str, str], Dict[datetime, List[int]]] = {}
        for row in rows:
            sampled_at, metric_name, tag, value = (
                row[0], str(row[1]), str(row[2] or _EMPTY_TAG_STR), int(row[3] or 0)
            )
            if isinstance(sampled_at, datetime):
                sampled_utc = _to_aware_utc(sampled_at)
            else:
                continue
            bucket = _floor_to_bucket(sampled_utc, granularity)
            key = (metric_name, tag)
            grouped.setdefault(key, {}).setdefault(bucket, []).append(value)

        step = _BUCKET_STEP[granularity]
        # 补 0 枚举范围：有窗口则 [floor(window_start), window_end)，填满整个窗口；
        # 无窗口则回退到序列首末桶之间（旧语义，兼容 _rollup 直接调用）。
        # 补 0 枚举范围：有窗口则 [floor(window_start), window_end)，填满整个窗口；
        # 无窗口则回退到序列首末桶之间（旧语义，兼容 _rollup 直接调用）。
        # cur 是桶起点；输出 cur + step（终点）。循环条件 cur + step <= last 保证输出点
        # 落在 (首桶起点, last]：有窗口时 last = window_end（末点对齐到 end）；无窗口时
        # last = 末桶 + step（末点 = 末桶终点）。
        win_start = _floor_to_bucket(window_start, granularity) if window_start is not None else None
        result: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        for key, buckets in grouped.items():
            sorted_buckets = sorted(buckets.keys())
            if win_start is not None and window_end is not None:
                cur = win_start
                last = window_end
            else:
                cur = sorted_buckets[0]
                last = sorted_buckets[-1] + step  # 右闭->右开：<= 末桶 等价 < 末桶+step
            idx = 0
            series: List[Tuple[str, str]] = []
            # 终点语义：返回的 ts = 桶起点 + step（区间终点）。表存 sampled_at 仍是桶起点
            # （见 _DDL），此处仅输出时偏移一个 step。循环条件用 cur + step <= last，
            # 保证最后一个输出点 <= last（有窗口即 <= end，末桶终点对齐到 end）。
            while cur + step <= last:
                if idx < len(sorted_buckets) and sorted_buckets[idx] == cur:
                    values = buckets[cur]
                    if agg == _AGG_SUM:
                        v = sum(values)
                    elif agg == _AGG_MAX:
                        v = max(values)
                    else:  # last：rows 已按 sampled_at 排序，末点 = 最后一个
                        v = values[-1]
                    series.append((_fmt_local(cur + step), str(v)))
                    idx += 1
                else:
                    series.append((_fmt_local(cur + step), "0"))
                cur += step
            result[key] = series
        return result

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _fetch(self, sql: str, params: tuple) -> List[tuple]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())
