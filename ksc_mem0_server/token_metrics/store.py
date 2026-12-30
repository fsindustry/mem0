"""Token 用量存储：明细表 + 30 秒预聚合表。

设计要点（见《设计方案》3.4 / 3.8.2）：

- 明细是事实，预聚合是可重建的派生数据；
- 写入路径只写明细；预聚合由 `TokenMetricsRollupBuilder` 定时从明细重算；
- 时间一律按 UTC 存储，时区分桶在查询侧完成；
- 表名按 `{prefix}_{product_id}` 派生，与仓库既有表命名一致。

PG 适配（psycopg3 ConnectionPool）：
- `with self._pool.connection() as conn:` 上下文管理连接，自动 commit/rollback；
- DDL：BIGSERIAL / TIMESTAMPTZ / JSONB / CREATE INDEX IF NOT EXISTS；
- SQL：to_char / INTERVAL / string_agg / CASE WHEN / pg_advisory_lock。
"""

import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from psycopg.types.json import Json

from .enums import TAG_ORDER, CallKind
from .records import TokenUsageEvent
from ..table_naming import normalize_table_suffix
from .context import normalize_traffic_agent_id

logger = logging.getLogger(__name__)

DETAIL_PREFIX = "token_usage"
ROLLUP_PREFIX = "token_usage_rollup"

# 网关限流错误类型 → 对外指标列。TPM 为网关定义的 Tokens Per Minute，
# IPM/批量任务限制暂不展示，但保留统计口径以便后续扩展。
# 旧枚举（rate_limited / concurrency_limited）是设计文档早期命名，线上从未产出；
# 保留映射仅为兼容灰度环境的历史数据，新写入一律使用 *_limited。
_LIMIT_ERROR_TYPE_TO_METRIC = {
    "rpm_limited": "rpm",
    "tpm_limited": "tpm",
    "ipm_limited": "ipm",
    "batch_limited": "batch",
    "rate_limited": "rpm",
    "concurrency_limited": "tpm",
}
_LIMIT_ERROR_TYPES_SQL = "(" + ",".join(f"'{k}'" for k in _LIMIT_ERROR_TYPE_TO_METRIC) + ")"

_DETAIL_DDL = """
CREATE TABLE IF NOT EXISTS "{table}" (
  id                 BIGSERIAL PRIMARY KEY,
  occurred_at        TIMESTAMP(3) WITH TIME ZONE NOT NULL,
  request_id         VARCHAR(64)  NOT NULL,
  call_id            VARCHAR(128) NOT NULL,
  attempt            INT          NOT NULL DEFAULT 1,
  usage_tag          VARCHAR(32)  NOT NULL,
  operation_name     VARCHAR(64)  NOT NULL,
  call_kind          VARCHAR(16)  NOT NULL,
  provider           VARCHAR(32)  NOT NULL,
  model              VARCHAR(64)  NOT NULL,
  model_reported     VARCHAR(64)  NULL,
  input_tokens       INT          NOT NULL DEFAULT 0,
  cache_hit_tokens   INT          NOT NULL DEFAULT 0,
  cache_miss_tokens  INT          NOT NULL DEFAULT 0,
  output_tokens      INT          NOT NULL DEFAULT 0,
  token_source       VARCHAR(16)  NOT NULL,
  metering           JSONB        NULL,
  latency_ms         INT          NULL,
  status             VARCHAR(16)  NOT NULL,
  error_code         VARCHAR(64)  NULL,
  error_type         VARCHAR(32)  NULL,
  strategy_id        VARCHAR(64)  NOT NULL DEFAULT '',
  api_key_fp         VARCHAR(32)  NOT NULL DEFAULT '',
  traffic_source     VARCHAR(64)  NOT NULL DEFAULT '',
  traffic_agent_id   VARCHAR(128) NOT NULL DEFAULT '',
  user_id            VARCHAR(128) NOT NULL DEFAULT '',
  agent_id           VARCHAR(128) NOT NULL DEFAULT '',
  run_id             VARCHAR(128) NOT NULL DEFAULT '',
  created_at         TIMESTAMP(3) WITH TIME ZONE NOT NULL DEFAULT now()
)
"""

# 预聚合表刻意不包含 user_id / agent_id / run_id / traffic_agent_id：这些维度基数
# 接近明细行数，放进主键会让聚合表退化成第二张明细表。按 Agent 筛选时改查明细表
# （idx_traffic_agent_time），将来若需要长期高频按 Agent 出趋势，应另建按天/小时的
# Agent 级汇总，而不是直接扩这张表。
_ROLLUP_DDL = """
CREATE TABLE IF NOT EXISTS "{table}" (
  stat_second        TIMESTAMPTZ  NOT NULL,
  usage_tag          VARCHAR(32)  NOT NULL,
  operation_name     VARCHAR(64)  NOT NULL,
  call_kind          VARCHAR(16)  NOT NULL,
  model              VARCHAR(64)  NOT NULL,
  strategy_id        VARCHAR(64)  NOT NULL DEFAULT '',
  api_key_fp         VARCHAR(32)  NOT NULL DEFAULT '',
  call_count         BIGINT       NOT NULL DEFAULT 0,
  error_count        BIGINT       NOT NULL DEFAULT 0,
  missing_count      BIGINT       NOT NULL DEFAULT 0,
  input_tokens       BIGINT       NOT NULL DEFAULT 0,
  cache_hit_tokens   BIGINT       NOT NULL DEFAULT 0,
  cache_miss_tokens  BIGINT       NOT NULL DEFAULT 0,
  output_tokens      BIGINT       NOT NULL DEFAULT 0,
  latency_sum_ms     BIGINT       NOT NULL DEFAULT 0,
  created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
  PRIMARY KEY (stat_second, api_key_fp, usage_tag, operation_name, call_kind, model, strategy_id)
)
"""

_DETAIL_INDEXES = [
    'CREATE INDEX IF NOT EXISTS "idx_{table}_time" ON "{table}" (occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_request" ON "{table}" (request_id)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_tag_time" ON "{table}" (usage_tag, occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_type_time" ON "{table}" (call_kind, occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_error_time" ON "{table}" (error_type, occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_apikey_time" ON "{table}" (api_key_fp, occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_traffic_time" ON "{table}" (traffic_source, occurred_at)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_traffic_agent_time" ON "{table}" (traffic_agent_id, occurred_at)',
]

_ROLLUP_INDEXES = [
    'CREATE INDEX IF NOT EXISTS "idx_{table}_tag_second" ON "{table}" (usage_tag, stat_second)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_kind_second" ON "{table}" (call_kind, stat_second)',
    'CREATE INDEX IF NOT EXISTS "idx_{table}_apikey_second" ON "{table}" (api_key_fp, stat_second)',
]

_DETAIL_COLUMNS = (
    "occurred_at",
    "request_id",
    "call_id",
    "attempt",
    "usage_tag",
    "operation_name",
    "call_kind",
    "provider",
    "model",
    "model_reported",
    "input_tokens",
    "cache_hit_tokens",
    "cache_miss_tokens",
    "output_tokens",
    "token_source",
    "metering",
    "latency_ms",
    "status",
    "error_code",
    "error_type",
    "strategy_id",
    "api_key_fp",
    "traffic_source",
    "traffic_agent_id",
    "user_id",
    "agent_id",
    "run_id",
)

_DETAIL_INSERT_SQL = (
    'INSERT INTO "{table}" (' + ",".join(f'"{c}"' for c in _DETAIL_COLUMNS) + ")"
    " VALUES (" + ",".join(["%s"] * len(_DETAIL_COLUMNS)) + ")"
)


def to_naive_utc(value: datetime) -> datetime:
    """PG TIMESTAMPTZ 接受 aware datetime；保留 naive 兼容旧调用路径。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def to_aware_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class TokenMetricsStore:
    """明细 + 预聚合的读写入口。所有方法同步，异步接口由调用方 `to_thread` 包装。"""

    def __init__(self, pool, product_id: str):
        self._pool = pool
        self.product_id = product_id
        suffix = normalize_table_suffix(product_id)
        self.detail_table = f"{DETAIL_PREFIX}_{suffix}"
        self.rollup_table = f"{ROLLUP_PREFIX}_{suffix}"
        self._ensure_tables()

    # ------------------------------------------------------------------
    # 建表
    # ------------------------------------------------------------------

    def _ensure_tables(self) -> None:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_DETAIL_DDL.format(table=self.detail_table))
                for idx in _DETAIL_INDEXES:
                    cur.execute(idx.format(table=self.detail_table))
                cur.execute(_ROLLUP_DDL.format(table=self.rollup_table))
                for idx in _ROLLUP_INDEXES:
                    cur.execute(idx.format(table=self.rollup_table))
            conn.commit()
        logger.info(
            "[token_metrics] tables ready detail=%s rollup=%s", self.detail_table, self.rollup_table
        )

    def _ensure_index(self, table: str, index_name: str, columns: str) -> None:
        """索引不存在则创建。失败只记日志，不阻断启动。PG 用 CREATE INDEX IF NOT EXISTS。"""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f'CREATE INDEX IF NOT EXISTS "{index_name}" ON "{table}" ({columns})'
                    )
                conn.commit()
            logger.info("[token_metrics] index ensured table=%s index=%s", table, index_name)
        except Exception as exc:
            logger.error("[token_metrics] index create failed table=%s: %s", table, exc)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def write_batch(self, events: Sequence[TokenUsageEvent]) -> int:
        """单事务写入一批明细事件；失败整批回滚并抛出，由 writer 决定丢弃。

        预聚合表不在写入路径生成——由 `TokenMetricsRollupBuilder` 定时从明细重算，
        明细是唯一事实源（见《设计方案》3.4）。
        """
        if not events:
            return 0

        detail_rows = [self._detail_row(e) for e in events]

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(_DETAIL_INSERT_SQL.format(table=self.detail_table), detail_rows)
            conn.commit()
        return len(detail_rows)

    @staticmethod
    def _detail_row(event: TokenUsageEvent) -> tuple:
        metering = event.to_row()["metering"]
        # psycopg3 Json 适配器：dict → JSONB；None 透传。
        return (
            to_naive_utc(event.occurred_at),
            event.request_id,
            event.call_id,
            event.attempt,
            event.usage_tag,
            event.operation_name,
            event.call_kind,
            event.provider,
            event.model,
            event.model_reported,
            event.input_tokens,
            event.cache_hit_tokens,
            event.cache_miss_tokens,
            event.output_tokens,
            event.token_source,
            Json(metering) if metering is not None else None,
            event.latency_ms,
            event.status,
            event.error_code,
            event.error_type,
            event.strategy_id,
            event.api_key_fp,
            event.traffic_source,
            event.traffic_agent_id,
            event.user_id,
            event.agent_id,
            event.run_id,
        )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def summary(
        self,
        start: datetime,
        end: datetime,
        tags: Optional[Iterable[str]] = None,
        kinds: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Dict[str, int]]:
        agent_ids = _clean_agent_ids(traffic_agent_ids)
        if agent_ids:
            where, params = self._range_where(
                start, end, tags, kinds, traffic_agent_ids=agent_ids
            )
            table = self.detail_table
            error_expr, missing_expr, count_expr = (
                "SUM(CASE WHEN status='error' THEN 1 ELSE 0 END)",
                "SUM(CASE WHEN token_source='missing' THEN 1 ELSE 0 END)",
                "COUNT(*)",
            )
        else:
            where, params = self._range_where(start, end, tags, kinds, time_column="stat_second")
            table = self.rollup_table
            error_expr, missing_expr, count_expr = (
                "SUM(error_count)",
                "SUM(missing_count)",
                "SUM(call_count)",
            )
        sql = (
            "SELECT call_kind,"
            " SUM(input_tokens), SUM(cache_hit_tokens), SUM(cache_miss_tokens), SUM(output_tokens),"
            f" {error_expr}, {missing_expr}, {count_expr}"
            f' FROM "{table}" WHERE {where} GROUP BY call_kind'
        )
        result: Dict[str, Dict[str, int]] = {}
        for row in self._fetch(sql, params):
            result[str(row[0])] = {
                "input_tokens": int(row[1] or 0),
                "cache_hit_tokens": int(row[2] or 0),
                "cache_miss_tokens": int(row[3] or 0),
                "output_tokens": int(row[4] or 0),
                "error_count": int(row[5] or 0),
                "missing_count": int(row[6] or 0),
                "call_count": int(row[7] or 0),
            }
        return result

    def by_tag(
        self,
        start: datetime,
        end: datetime,
        tags: Optional[Iterable[str]] = None,
        kinds: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """按 6 类业务过程聚合，每个模型类型下按模型名称分列。

        返回的每个 tag 固定带 chat / embedding / rerank 三个数组：
        空数组表示该过程没有该类型的调用（前端显示 --），
        有元素但值为 0 表示有调用且用量为 0（前端显示 0）。两者不可混为一谈。
        模型口径用请求侧的 `model`（聚合表主键维度），响应实际模型只在明细里。
        """
        agent_ids = _clean_agent_ids(traffic_agent_ids)
        if agent_ids:
            where, params = self._range_where(
                start, end, tags, kinds, traffic_agent_ids=agent_ids
            )
            table = self.detail_table
            count_expr = "COUNT(*)"
        else:
            where, params = self._range_where(start, end, tags, kinds, time_column="stat_second")
            table = self.rollup_table
            count_expr = "SUM(call_count)"
        sql = (
            "SELECT usage_tag, call_kind, model,"
            " SUM(input_tokens), SUM(cache_hit_tokens), SUM(cache_miss_tokens), SUM(output_tokens),"
            f" {count_expr}"
            f' FROM "{table}" WHERE {where}'
            " GROUP BY usage_tag, call_kind, model"
        )

        collected: Dict[tuple, Dict[str, int]] = {}
        for row in self._fetch(sql, params):
            collected[(str(row[0]), str(row[1]), str(row[2]))] = {
                "input_tokens": int(row[3] or 0),
                "cache_hit_tokens": int(row[4] or 0),
                "cache_miss_tokens": int(row[5] or 0),
                "output_tokens": int(row[6] or 0),
                "call_count": int(row[7] or 0),
            }

        items: List[Dict[str, Any]] = []
        for tag in TAG_ORDER:
            entry: Dict[str, Any] = {"usage_tag": tag.value, "chat": [], "embedding": [], "rerank": []}
            for kind in CallKind:
                rows = [
                    {"model": model, **usage}
                    for (tag_name, kind_name, model), usage in collected.items()
                    if tag_name == tag.value and kind_name == kind.value
                ]
                if kind is CallKind.CHAT:
                    projected = [
                        {
                            "model": r["model"],
                            "cache_hit_tokens": r["cache_hit_tokens"],
                            "cache_miss_tokens": r["cache_miss_tokens"],
                            "output_tokens": r["output_tokens"],
                            "call_count": r["call_count"],
                        }
                        for r in rows
                    ]
                else:
                    projected = [
                        {"model": r["model"], "input_tokens": r["input_tokens"], "call_count": r["call_count"]}
                        for r in rows
                    ]
                # 用量降序：卡片高度有限时可只展示前 N 个模型
                projected.sort(key=lambda r: -(r.get("input_tokens", 0) + r.get("cache_hit_tokens", 0)
                                               + r.get("cache_miss_tokens", 0) + r.get("output_tokens", 0)))
                entry[kind.value] = projected
            items.append(entry)
        return items

    def trend(
        self,
        start: datetime,
        end: datetime,
        bucket: str,
        tags: Optional[Iterable[str]] = None,
        kinds: Optional[Iterable[str]] = None,
        tz_offset_minutes: int = 0,
        models: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """按粒度聚合趋势；预聚合为 30 秒桶，更粗粒度在其上上卷。

        `tz_offset_minutes` 为查询时区相对 UTC 的偏移（如 Asia/Shanghai=+480）。
        数据库里时间统一按 UTC 存储，若直接按 UTC 切「天」，得到的会是"每天 08:00
        到次日 08:00"，与用户理解的自然日相差一个时区。因此分桶前统一按偏移平移。
        """
        offset = int(tz_offset_minutes)
        # PG to_char 格式串：字面量无需 %% 转义（psycopg3 不做 % 转义）。
        # 30 秒桶保留秒位（00/30）；分钟/小时/天在 30 秒桶上合并。
        fmt = {
            "30s": "YYYY-MM-DD HH24:MI:SS",
            "1m": "YYYY-MM-DD HH24:MI:00",
            "1h": "YYYY-MM-DD HH24:00:00",
            "1d": "YYYY-MM-DD 00:00:00",
        }.get(bucket)
        if fmt is None:
            raise ValueError(f"unsupported bucket: {bucket}")
        agent_ids = _clean_agent_ids(traffic_agent_ids)
        if agent_ids:
            table = self.detail_table
            time_column = "occurred_at"
            base_expr = f"{time_column} + INTERVAL '{offset} minutes'"
            if bucket == "30s":
                expr = (
                    f"to_char({base_expr} - INTERVAL '1 second'"
                    f" * (EXTRACT(second FROM {base_expr})::int % 30), '{fmt}')"
                )
            else:
                expr = f"to_char({base_expr}, '{fmt}')"
            extra = ", SUM(CASE WHEN status='error' THEN 1 ELSE 0 END), SUM(CASE WHEN token_source='missing' THEN 1 ELSE 0 END)"
        else:
            table = self.rollup_table
            time_column = "stat_second"
            expr = f"to_char(stat_second + INTERVAL '{offset} minutes', '{fmt}')"
            extra = ", SUM(error_count), SUM(missing_count)"

        where, params = self._range_where(
            start, end, tags, kinds, time_column=time_column, models=models,
            traffic_agent_ids=agent_ids,
        )
        sql = (
            f"SELECT {expr} AS ts, call_kind,"
            " SUM(input_tokens), SUM(cache_hit_tokens), SUM(cache_miss_tokens), SUM(output_tokens)"
            f"{extra} FROM \"{table}\" WHERE {where} GROUP BY ts, call_kind ORDER BY ts"
        )

        points: Dict[datetime, Dict[str, Any]] = {}
        for row in self._fetch(sql, params):
            slot = _parse_bucket_ts(row[0])
            if slot is None:
                continue
            point = points.setdefault(slot, self._empty_point(slot, offset))
            kind = str(row[1])
            usage = {
                "input_tokens": int(row[2] or 0),
                "cache_hit_tokens": int(row[3] or 0),
                "cache_miss_tokens": int(row[4] or 0),
                "output_tokens": int(row[5] or 0),
            }
            if kind == CallKind.CHAT.value:
                point["chat"]["cache_hit_tokens"] += usage["cache_hit_tokens"]
                point["chat"]["cache_miss_tokens"] += usage["cache_miss_tokens"]
                point["chat"]["output_tokens"] += usage["output_tokens"]
            elif kind == CallKind.EMBEDDING.value:
                point["embedding"]["input_tokens"] += usage["input_tokens"]
            elif kind == CallKind.RERANK.value:
                point["rerank"]["input_tokens"] += usage["input_tokens"]
            point["error_count"] += int(row[6] or 0)
            point["missing_count"] += int(row[7] or 0)

        # 补零：横轴必须连续等距，否则前端按 category 铺开会把 4 分钟的间隔画成 1 格。
        # 时间轴按查询时区生成，点数受 3.7.2 的粒度/范围约束，最大约 1440 个。
        return [
            points.get(slot) or self._empty_point(slot, offset)
            for slot in _bucket_axis(start, end, bucket, offset)
        ]

    @staticmethod
    def _empty_point(slot: datetime, offset: int) -> Dict[str, Any]:
        tz = timezone(timedelta(minutes=offset))
        return {
            "ts": slot.replace(tzinfo=tz).isoformat(),
            "chat": {"cache_hit_tokens": 0, "cache_miss_tokens": 0, "output_tokens": 0},
            "embedding": {"input_tokens": 0},
            "rerank": {"input_tokens": 0},
            "error_count": 0,
            "missing_count": 0,
        }

    def list_calls(
        self,
        start: datetime,
        end: datetime,
        tags: Optional[Iterable[str]] = None,
        kinds: Optional[Iterable[str]] = None,
        page: int = 1,
        page_size: int = 20,
        order: str = "desc",
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """按 request_id 聚合的调用明细列表。

        `order` 只允许 asc/desc（由 API 层校验），白名单后再拼进 SQL。
        """
        direction = "ASC" if str(order).lower() == "asc" else "DESC"
        agent_ids = _clean_agent_ids(traffic_agent_ids)
        where, params = self._range_where(
            start, end, tags, kinds, traffic_agent_ids=agent_ids
        )
        offset = max(page - 1, 0) * page_size
        # PG 不支持窗口函数中的 COUNT(DISTINCT)(FeatureNotSupported),改用两条查询:
        # 先取符合筛选的 distinct request_id 总数,再取分页数据。
        count_sql = f'SELECT COUNT(*) FROM (SELECT DISTINCT request_id FROM "{self.detail_table}" WHERE {where}) _c'
        count_rows = self._fetch(count_sql, params)
        total = int(count_rows[0][0]) if count_rows else 0
        sql = (
            "SELECT request_id, MIN(occurred_at), MAX(usage_tag),"
            # 缓存命中/未命中只对 Chat 有意义；Embedding/Rerank 不参与这两个口径。
            " SUM(CASE WHEN call_kind='chat' THEN cache_hit_tokens ELSE 0 END),"
            " SUM(CASE WHEN call_kind='chat' THEN cache_miss_tokens ELSE 0 END),"
            " SUM(CASE WHEN call_kind='chat' THEN output_tokens ELSE 0 END),"
            " SUM(CASE WHEN call_kind='embedding' THEN input_tokens ELSE 0 END),"
            " SUM(CASE WHEN call_kind='rerank' THEN input_tokens ELSE 0 END),"
            " COUNT(*), SUM(CASE WHEN status='error' THEN 1 ELSE 0 END),"
            # 调用类型集合 + 每类的有值/缺失调用数，用于区分「未调用」与「已调用但无用量」
            " string_agg(DISTINCT call_kind, ',' ORDER BY call_kind),"
            " SUM(CASE WHEN call_kind='chat' AND token_source<>'missing' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN call_kind='chat' AND token_source='missing' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN call_kind='embedding' AND token_source<>'missing' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN call_kind='embedding' AND token_source='missing' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN call_kind='rerank' AND token_source<>'missing' THEN 1 ELSE 0 END),"
            " SUM(CASE WHEN call_kind='rerank' AND token_source='missing' THEN 1 ELSE 0 END),"
            # 预留维度：一次业务操作内取值一致，MAX 仅作聚合兜底
            " MAX(user_id), MAX(agent_id), MAX(run_id), MAX(traffic_agent_id)"
            f' FROM "{self.detail_table}" WHERE {where}'
            f" GROUP BY request_id ORDER BY MIN(occurred_at) {direction} LIMIT %s OFFSET %s"
        )
        items = []
        for row in self._fetch(sql, (*params, page_size, offset)):
            items.append(
                {
                    "request_id": str(row[0]),
                    "occurred_at": to_aware_utc(row[1]),
                    "usage_tag": str(row[2]),
                    "chat": {
                        "cache_hit_tokens": int(row[3] or 0),
                        "cache_miss_tokens": int(row[4] or 0),
                        "output_tokens": int(row[5] or 0),
                    },
                    "embedding": {"input_tokens": int(row[6] or 0)},
                    "rerank": {"input_tokens": int(row[7] or 0)},
                    "call_count": int(row[8] or 0),
                    "error_count": int(row[9] or 0),
                    "kinds": [k for k in str(row[10] or "").split(",") if k],
                    "token_sources": {
                        CallKind.CHAT.value: _source_state(row[11], row[12]),
                        CallKind.EMBEDDING.value: _source_state(row[13], row[14]),
                        CallKind.RERANK.value: _source_state(row[15], row[16]),
                    },
                    "user_id": str(row[17] or ""),
                    "agent_id": str(row[18] or ""),
                    "run_id": str(row[19] or ""),
                    "traffic_agent_id": str(row[20] or ""),
                }
            )
        return total, items

    def call_detail(self, request_id: str) -> Optional[Dict[str, Any]]:
        """单次业务操作的全部模型调用，按 call_kind 分组。"""
        sql = (
            "SELECT call_id, call_kind, model, model_reported, operation_name, strategy_id,"
            " attempt, token_source, status, error_code, error_type, latency_ms, occurred_at,"
            " input_tokens, cache_hit_tokens, cache_miss_tokens, output_tokens, metering, usage_tag, request_id,"
            " user_id, agent_id, run_id, traffic_agent_id"
            f' FROM "{self.detail_table}" WHERE request_id=%s ORDER BY occurred_at'
        )
        rows = self._fetch(sql, (request_id,))
        if not rows:
            return None

        groups: Dict[str, List[Dict[str, Any]]] = {}
        first_time = None
        tag = None
        statuses: List[str] = []
        for row in rows:
            first_time = first_time or to_aware_utc(row[12])
            tag = tag or str(row[18])
            statuses.append(str(row[8]))
            metering = _load_json_field(row[17])
            model_requested = str(row[2])
            model_reported = row[3]
            call = {
                "call_id": str(row[0]),
                "model": model_requested,
                "model_reported": model_reported,
                "operation_name": str(row[4]),
                "strategy_id": str(row[5] or ""),
                "attempt": int(row[6] or 1),
                "token_source": str(row[7]),
                "status": str(row[8]),
                "error_code": row[9],
                "error_type": row[10],
                "latency_ms": row[11],
                "occurred_at": to_aware_utc(row[12]),
                "usage": {
                    "input_tokens": int(row[13] or 0),
                    "cache_hit_tokens": int(row[14] or 0),
                    "cache_miss_tokens": int(row[15] or 0),
                    "output_tokens": int(row[16] or 0),
                    # 推理 token 与输出并列，前端无需再 parse metering；无该概念时为 null
                    "reasoning_tokens": (metering or {}).get("reasoning_tokens"),
                },
                "metering": metering,
            }
            groups.setdefault(str(row[1]), []).append(call)

        return {
            "request_id": request_id,
            "occurred_at": first_time,
            "usage_tag": tag,
            # 预留维度：同一次业务操作内应一致，取首条记录
            "user_id": str(rows[0][20] or ""),
            "agent_id": str(rows[0][21] or ""),
            "run_id": str(rows[0][22] or ""),
            "traffic_agent_id": str(rows[0][23] or ""),
            # 整个业务操作的状态：全部成功 / 部分失败 / 全部失败
            "status": ("ok" if all(s == "ok" for s in statuses) else
                       "error" if all(s == "error" for s in statuses) else "partial"),
            "call_count": len(rows),
            "groups": [{"call_kind": k, "calls": v} for k, v in groups.items()],
        }

    def rate_limits(
        self,
        start: datetime,
        end: datetime,
        kinds: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, Dict[str, Dict[str, int]]]:
        """统计被限流拒绝的调用数（RPM / TPM / IPM / 批量任务）。

        走明细表的 `idx_error_time` 索引：限流是低频事件，直接查明细比给预聚合表
        再加一个高基数维度更划算。

        TPM 为网关定义的 **Tokens Per Minute**（不是并发数）。
        """
        where, params = self._range_where(
            start, end, None, kinds, traffic_agent_ids=_clean_agent_ids(traffic_agent_ids)
        )
        sql = (
            "SELECT call_kind, model, error_type, COUNT(*)"
            f' FROM "{self.detail_table}"'
            f" WHERE {where} AND error_type IN {_LIMIT_ERROR_TYPES_SQL}"
            " GROUP BY call_kind, model, error_type"
        )
        result: Dict[str, Dict[str, Dict[str, int]]] = {}
        for row in self._fetch(sql, params):
            kind, model, err = str(row[0]), str(row[1]), str(row[2])
            bucket = result.setdefault(kind, {})
            counts = bucket.setdefault(model, {"rpm": 0, "tpm": 0, "ipm": 0, "batch": 0})
            key = _LIMIT_ERROR_TYPE_TO_METRIC.get(err)
            if key:
                counts[key] += int(row[3] or 0)
        return result

    def active_models(
        self,
        start: datetime,
        end: datetime,
        kinds: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> Dict[str, List[str]]:
        """时间范围内实际参与调用的模型列表，按模型类型分组。

        用于区分「该类模型没有调用（暂无数据）」与「有调用但限流次数为 0」。
        """
        agent_ids = _clean_agent_ids(traffic_agent_ids)
        if agent_ids:
            where, params = self._range_where(start, end, None, kinds, traffic_agent_ids=agent_ids)
            table = self.detail_table
        else:
            where, params = self._range_where(start, end, None, kinds, time_column="stat_second")
            table = self.rollup_table
        sql = (
            f'SELECT DISTINCT call_kind, model FROM "{table}" WHERE {where}'
            " ORDER BY call_kind, model"
        )
        result: Dict[str, List[str]] = {}
        for row in self._fetch(sql, params):
            result.setdefault(str(row[0]), []).append(str(row[1]))
        return result

    def purge_before(self, cutoff: datetime, batch_size: int = 10000) -> int:
        """分批清理过期明细，避免长事务。返回删除行数。

        注意：明细是事实源，默认**不清理**；仅在明确需要释放空间时手工调用。

        PG 无 DELETE ... LIMIT，用 ctid 子查询分批。
        """
        total = 0
        while True:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f'DELETE FROM "{self.detail_table}" WHERE ctid IN ('
                        f" SELECT ctid FROM \"{self.detail_table}\""
                        f" WHERE occurred_at < %s LIMIT %s)",
                        (to_naive_utc(cutoff), batch_size),
                    )
                    affected = cur.rowcount
                conn.commit()
            total += affected or 0
            if not affected or affected < batch_size:
                break
        return total

    def purge_rollup_before(self, cutoff: datetime, batch_size: int = 10000) -> int:
        """分批清理过期预聚合桶，避免长事务。返回删除行数。

        预聚合是派生数据，默认保留 90 天（查询窗口最大 30 天，余量充足）；
        需要回查更早区间时用 `rebuild_rollup` 从明细重算。

        PG 无 DELETE ... LIMIT，用 ctid 子查询分批。
        """
        total = 0
        while True:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f'DELETE FROM "{self.rollup_table}" WHERE ctid IN ('
                        f" SELECT ctid FROM \"{self.rollup_table}\""
                        f" WHERE stat_second < %s LIMIT %s)",
                        (to_naive_utc(cutoff), batch_size),
                    )
                    affected = cur.rowcount
                conn.commit()
            total += affected or 0
            if not affected or affected < batch_size:
                break
        return total

    @contextmanager
    def rollup_lock(self, name: str):
        """PG advisory lock：同一产品多实例部署时，保证只有一处在重算聚合。

        `pg_advisory_lock` 是会话级的，必须与 `pg_advisory_unlock` 使用同一条连接；
        拿不到锁时返回 False，调用方跳过本轮即可（下一轮会重试）。
        name 通过 md5 哈希取 int8 作为 advisory lock key。
        """
        import hashlib

        key = int.from_bytes(hashlib.md5(name.encode()).digest()[:8], "big", signed=False)
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
                row = cur.fetchone()
                acquired = bool(row and row[0])
            yield acquired
            if acquired:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (key,))
                    conn.commit()
                except Exception:
                    logger.debug("[token_metrics] release rollup lock failed", exc_info=True)

    def latest_rollup_second(self) -> Optional[datetime]:
        """聚合表已覆盖到的最新桶起点；空表返回 None。用于重启后补齐缺口。"""
        rows = self._fetch(f'SELECT MAX(stat_second) FROM "{self.rollup_table}"', ())
        if not rows or rows[0][0] is None:
            return None
        return to_aware_utc(rows[0][0])

    def earliest_detail_at(self) -> Optional[datetime]:
        """明细表最早一条记录的时间；空表返回 None。聚合表为空时据此决定回补起点。"""
        rows = self._fetch(f'SELECT MIN(occurred_at) FROM "{self.detail_table}"', ())
        if not rows or rows[0][0] is None:
            return None
        return to_aware_utc(rows[0][0])

    def rebuild_rollup(self, start: datetime, end: datetime) -> int:
        """从明细重算 `[start, end)` 的 30 秒聚合。返回写入的聚合行数。

        定时任务与手工修复共用：整段先删后插、同一事务，天然幂等。调用方应只传入
        **已关闭**的桶（`end` 对齐到 30 秒边界），避免把仍在写入的当前桶算进来。
        起止时间内部会向下/向上对齐到 30 秒，保证 DELETE 范围与 INSERT 产出的桶一致。

        30 秒桶表达式（PG）：
        date_trunc('minute', occurred_at) + INTERVAL '30 seconds' * (EXTRACT(second FROM occurred_at)::int / 30)
        """
        start_naive = _floor_30s(to_naive_utc(start))
        end_naive = _ceil_30s(to_naive_utc(end))
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f'DELETE FROM "{self.rollup_table}" WHERE stat_second >= %s AND stat_second < %s',
                    (start_naive, end_naive),
                )
                cur.execute(
                    f'INSERT INTO "{self.rollup_table}" ('
                    " stat_second, usage_tag, operation_name, call_kind, model, strategy_id, api_key_fp,"
                    " call_count, error_count, missing_count,"
                    " input_tokens, cache_hit_tokens, cache_miss_tokens, output_tokens, latency_sum_ms)"
                    " SELECT"
                    " date_trunc('minute', occurred_at)"
                    " + INTERVAL '30 seconds' * (EXTRACT(second FROM occurred_at)::int / 30),"
                    " usage_tag, operation_name, call_kind, model, strategy_id, api_key_fp,"
                    " COUNT(*),"
                    " SUM(CASE WHEN status='error' THEN 1 ELSE 0 END),"
                    " SUM(CASE WHEN token_source='missing' THEN 1 ELSE 0 END),"
                    " SUM(input_tokens), SUM(cache_hit_tokens), SUM(cache_miss_tokens),"
                    " SUM(output_tokens), SUM(COALESCE(latency_ms, 0))"
                    f' FROM "{self.detail_table}"'
                    " WHERE occurred_at >= %s AND occurred_at < %s"
                    " GROUP BY 1, 2, 3, 4, 5, 6, 7",
                    (start_naive, end_naive),
                )
                affected = cur.rowcount or 0
            conn.commit()
        return affected

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    @staticmethod
    def _range_where(
        start: datetime,
        end: datetime,
        tags: Optional[Iterable[str]],
        kinds: Optional[Iterable[str]],
        time_column: str = "occurred_at",
        models: Optional[Iterable[str]] = None,
        traffic_agent_ids: Optional[Iterable[str]] = None,
    ) -> Tuple[str, tuple]:
        # 明细表用 occurred_at，预聚合表用 stat_second，列名不同不可混用。
        clauses = [f"{time_column} >= %s", f"{time_column} < %s"]
        params: List[Any] = [to_naive_utc(start), to_naive_utc(end)]
        tag_list = [t for t in (tags or []) if t]
        if tag_list:
            clauses.append("usage_tag IN (" + ",".join(["%s"] * len(tag_list)) + ")")
            params.extend(tag_list)
        kind_list = [k for k in (kinds or []) if k]
        if kind_list:
            clauses.append("call_kind IN (" + ",".join(["%s"] * len(kind_list)) + ")")
            params.extend(kind_list)
        model_list = [m for m in (models or []) if m]
        if model_list:
            clauses.append("model IN (" + ",".join(["%s"] * len(model_list)) + ")")
            params.extend(model_list)
        agent_list = _clean_agent_ids(traffic_agent_ids)
        if agent_list:
            clauses.append("traffic_agent_id IN (" + ",".join(["%s"] * len(agent_list)) + ")")
            params.extend(agent_list)
        return " AND ".join(clauses), tuple(params)

    def _fetch(self, sql: str, params: tuple) -> List[tuple]:
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())


def _clean_agent_ids(values: Optional[Iterable[str]]) -> List[str]:
    """归一化、过滤空值并去重，保持入参顺序；空列表等价于不筛选。"""
    if not values:
        return []
    if isinstance(values, str):
        values = (values,)
    result: List[str] = []
    for raw in values:
        value = normalize_traffic_agent_id(raw)
        if value and value not in result:
            result.append(value)
    return result


def _source_state(actual: Any, missing: Any) -> Optional[str]:
    """单个 call_kind 的用量来源状态。

    - `None`：该业务操作没有这类调用（前端显示 `--`）
    - `missing`：调用了但响应无 usage（前端显示「未提供」）
    - `actual`：全部取到真实用量
    - `partial`：部分调用缺 usage
    """
    has = int(actual or 0)
    gap = int(missing or 0)
    if has == 0 and gap == 0:
        return None
    if has == 0:
        return "missing"
    if gap == 0:
        return "actual"
    return "partial"


def _load_json_field(value: Any) -> Optional[dict]:
    """把 JSONB 列读出的值转为对象；psycopg3 自动解析 JSONB 为 dict/None。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, (bytes, bytearray)):
        import json

        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def default_purge_cutoff(days: int, now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)) - timedelta(days=days)


_BUCKET_STEP = {
    "30s": timedelta(seconds=30),
    "1m": timedelta(minutes=1),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}


def _parse_bucket_ts(value: Any) -> Optional[datetime]:
    """把 SQL 返回的桶起点统一成 naive 本地时间（SQL 侧已按偏移平移）。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(value).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _floor_30s(value: datetime) -> datetime:
    """向下取整到 30 秒桶边界（保持 naive/aware 口径）。"""
    return value.replace(second=(value.second // 30) * 30, microsecond=0)


def _ceil_30s(value: datetime) -> datetime:
    """向上取整到 30 秒桶边界；恰在边界时不变。"""
    floored = _floor_30s(value)
    return floored if floored == value else floored + timedelta(seconds=30)


def _floor_to_bucket(value: datetime, bucket: str) -> datetime:
    if bucket == "30s":
        return value.replace(second=(value.second // 30) * 30, microsecond=0)
    if bucket == "1m":
        return value.replace(second=0, microsecond=0)
    if bucket == "1h":
        return value.replace(minute=0, second=0, microsecond=0)
    return value.replace(hour=0, minute=0, second=0, microsecond=0)


def _bucket_axis(start: datetime, end: datetime, bucket: str, offset: int) -> List[datetime]:
    """生成 [start, end) 的完整桶时间轴（naive 本地时间）。

    起点向下取整到桶边界，终点不含：`end` 恰为边界时不额外补一个空点。
    """
    step = _BUCKET_STEP.get(bucket)
    if step is None:
        return []
    tz = timezone(timedelta(minutes=offset))
    local_start = start.astimezone(tz).replace(tzinfo=None) if start.tzinfo else start
    local_end = end.astimezone(tz).replace(tzinfo=None) if end.tzinfo else end
    cursor = _floor_to_bucket(local_start, bucket)
    slots: List[datetime] = []
    # 上限兜底：粒度/范围组合由 API 层校验，这里再防御一次异常输入
    while cursor < local_end and len(slots) <= 20000:
        slots.append(cursor)
        cursor += step
    return slots
