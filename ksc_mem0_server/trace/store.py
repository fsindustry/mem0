"""PostgreSQL persistence for trace events and query nodes.

迁移自参考库 release-v2.4 ksc-mem0/mem0_server/trace/store.py(MySQL→PG)。
feat 分库不分表:每 product 独立 PG 库,库内表名固定 trace_event/trace_node(无后缀)。
psycopg3 ConnectionPool + dict_row cursor;TIMESTAMPTZ/JSONB/now()/pg_advisory_lock。
"""

from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import uuid

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Json

from ..runtime_settings import validate_product_id

from .catalog import selected_values
from .projection import IDENTITY, node_identity, project
from .retention import retention_cutoff

logger = logging.getLogger(__name__)

TRACE_EVENT_TABLE = "trace_event"
TRACE_NODE_TABLE = "trace_node"

SHARDS = 16
ROOT_STARTS = {"STARTED", "QUEUED"}
TERMINAL_STATUS = {"FAILED", "SUCCEEDED", "SKIPPED"}
EVENT_KEYS = (
    "product_id", "event_id", "request_id", "trace_id", "node_type", "stage_key",
    "span_id", "parent_span_id", "event_type", "occurred_at", "data_json", "source_key",
)
NODE_KEYS = (
    *IDENTITY, "request_id", "parent_span_id", "stage_key", "operation", "origin_trace_id",
    "status", "registered_at", "start_at", "end_at", "duration_ms", "total_tokens",
    "expected_end_at", "first_seen_revision", "detail_json", "updated_at",
)

EVENT_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
  product_id VARCHAR(64) NOT NULL, event_id CHAR(36) NOT NULL,
  request_id VARCHAR(64) NOT NULL, trace_id CHAR(32) NOT NULL,
  node_type VARCHAR(8) NOT NULL, stage_key VARCHAR(64), span_id CHAR(16),
  parent_span_id CHAR(16), event_type VARCHAR(24) NOT NULL,
  occurred_at TIMESTAMPTZ NOT NULL, data_json JSONB NOT NULL, source_key CHAR(64),
  received_at TIMESTAMPTZ NOT NULL, processed_at TIMESTAMPTZ,
  project_shard CHAR(1) GENERATED ALWAYS AS (LEFT(trace_id, 1)) STORED,
  PRIMARY KEY (product_id, event_id)
)
"""

NODE_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
  product_id VARCHAR(64) NOT NULL, trace_id CHAR(32) NOT NULL,
  node_type VARCHAR(8) NOT NULL, node_key VARCHAR(64) NOT NULL,
  request_id VARCHAR(64) NOT NULL, parent_span_id CHAR(16), stage_key VARCHAR(64),
  operation VARCHAR(16), origin_trace_id CHAR(32), status VARCHAR(16) NOT NULL,
  registered_at TIMESTAMPTZ NOT NULL, start_at TIMESTAMPTZ, end_at TIMESTAMPTZ,
  duration_ms BIGINT, total_tokens BIGINT, expected_end_at TIMESTAMPTZ,
  first_seen_revision BIGINT NOT NULL, detail_json JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (product_id, trace_id, node_type, node_key)
)
"""

_EVENT_INDEXES = [
    "CREATE INDEX IF NOT EXISTS trace_pending ON {table} (product_id, processed_at, trace_id, received_at, event_id)",
    "CREATE INDEX IF NOT EXISTS trace_events ON {table} (product_id, trace_id, received_at, event_id)",
    "CREATE INDEX IF NOT EXISTS trace_event_request ON {table} (product_id, request_id, processed_at)",
    "CREATE INDEX IF NOT EXISTS trace_source ON {table} (product_id, source_key)",
    "CREATE INDEX IF NOT EXISTS trace_retry_source ON {table} (product_id, source_key, received_at, event_type)",
    "CREATE INDEX IF NOT EXISTS trace_root_lookup ON {table} (product_id, trace_id, node_type, event_type, occurred_at)",
    "CREATE INDEX IF NOT EXISTS trace_pending_shard ON {table} (product_id, processed_at, project_shard, received_at, event_id)",
]

_NODE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS trace_request ON {table} (product_id, request_id, node_type)",
    "CREATE INDEX IF NOT EXISTS trace_origin ON {table} (product_id, origin_trace_id, node_type)",
    "CREATE INDEX IF NOT EXISTS trace_node_key ON {table} (product_id, node_type, node_key)",
    "CREATE INDEX IF NOT EXISTS trace_window ON {table} (product_id, node_type, registered_at)",
    "CREATE INDEX IF NOT EXISTS trace_due ON {table} (product_id, status, expected_end_at)",
]


def utcnow():
    """获取用于 PostgreSQL TIMESTAMPTZ 字段的 UTC 当前时间。

    Returns:
        带时区标记的 UTC datetime。
    """
    return datetime.now(timezone.utc)


def _decode(row, field):
    """将查询行指定字段的 JSON 值解析为 Python 对象。

    psycopg3 从 JSONB 列返回的是已解析的 Python 对象(str/dict/list 等),
    不再是 JSON 文本;仅当收到 str/bytes 时才做 json.loads。

    Args:
        row: 需要就地更新的数据库行字典。
        field: 应解析的 JSON 字段名。

    Returns:
        解码后的原行字典。
    """
    value = row[field]
    if isinstance(value, (str, bytes)):
        row[field] = json.loads(value)
    return row


def _values(fields):
    """按字段数量构造 SQL 参数占位符。

    Args:
        fields: 确定占位符个数的有长度序列。

    Returns:
        以逗号和空格分隔的 %s 占位符字符串。
    """
    return ", ".join(["%s"] * len(fields))


def _where(product_id, **filters):
    """构造产品隔离的 SQL 筛选条件。None 表示忽略该列,空集合表示无匹配。

    Args:
        product_id: 当前产品的标识。
        **filters: 以数据库列名为键,值为单个字符串、候选值集合或 None。

    Returns:
        SQL 条件及按占位符顺序排列的参数列表。
    """
    checks = ["product_id = %s"]
    params = [product_id]
    for column, values in filters.items():
        if values is None:
            continue
        if not values:
            return "0", []
        values = sorted(values) if not isinstance(values, str) else [values]
        checks.append(f"{column} IN ({_values(values)})")
        params.extend(values)
    return " AND ".join(checks), params


def _table_names(product_id):
    """校验产品 ID 并返回固定的(无后缀)表名。

    feat 分库不分表:每 product 独立 PG 库,库内表名固定 trace_event/trace_node。
    """
    validate_product_id(product_id)
    return TRACE_EVENT_TABLE, TRACE_NODE_TABLE


class TraceReader:
    def __init__(self, cursor, product_id, generation):
        """固定一次读事务的查询时刻和保留期下界。

        Args:
            cursor: 当前读事务的字典行游标。
            product_id: 当前产品的标识。
            generation: 查询快照代次,用于识别可继续翻页的快照。

        Returns:
            None。
        """
        self.cursor = cursor
        self.product_id = product_id
        self.event_table, self.node_table = _table_names(product_id)
        self.generation = generation
        self.now = utcnow()
        self.read_cutoff = retention_cutoff(self.now)

    def window_page(self, request, start, end, cutoff, page, size, *, spans=False, now=None):
        """读取指定窗口的 Trace 或 Span 列表,解析结果行的明细字段。

        Args:
            request: 含筛选、排序和分页口径的列表请求。
            start: 窗口开始时间,包含该时刻。
            end: 窗口结束时间,不含该时刻。
            cutoff: Trace 保留期下界。
            page: 页号。None 表示为 Token 排序读取筛中的候选行。
            size: 每页记录数。
            spans: 为 True 时按 Span 查询,否则按 Trace 入口查询。
            now: 异常判断使用的 UTC 快照时刻,默认使用读事务时刻。

        Returns:
            四元组,依次为已解码的结果行、筛中总数、最新更新时间、最旧待整理事件的接收时间。
        """
        from .list_reader import window_page

        rows, total, latest, oldest = window_page(
            self, request, start, end, cutoff, page, size, spans=spans, now=now or self.now,
        )
        return [_decode(row, "detail_json") for row in rows], total, latest, oldest

    def overview_stages(self, trace_ids, cutoff):
        """读取指定链路各阶段的状态和计时字段。

        Args:
            trace_ids: 需要汇总阶段数据的 Trace ID 集合。
            cutoff: 阶段登记时间的包含下界。

        Returns:
            阶段行列表,含 Trace ID、阶段键及计时字段。
        """
        where, args = _where(self.product_id, trace_id=trace_ids)
        self.cursor.execute(
            f"SELECT trace_id, node_key, status, start_at, end_at, duration_ms, updated_at FROM {self.node_table} "
            f"WHERE {where} AND node_type='STAGE' AND registered_at >= %s",
            [*args, cutoff],
        )
        return list(self.cursor.fetchall())

    def token_sort_rows(self, trace_ids, *, include_links=False):
        """读取 Token 排序所需的精简节点字段,并可加载 Worker 关联。

        Args:
            trace_ids: 待读取的 Trace ID 集合。
            include_links: 是否同时返回含关联信息的 Span。

        Returns:
            含 Token、调用标识及关联字段的节点行列表。空 ID 集合返回空列表。
        """
        if not trace_ids:
            return []
        where, args = _where(self.product_id, trace_id=trace_ids)
        span_type = "detail_json->'span_type'"
        relations = "detail_json->'relations'"
        condition = "(detail_json->>'span_type') IN ('model','embedding')"
        if include_links:
            # 按 Token 排序只读取计量字段及定位关联 Worker 所需的关系字段。
            condition = f"({condition}) OR (node_type='SPAN' AND {relations} IS NOT NULL)"
        self.cursor.execute(
            "SELECT trace_id, node_key, node_type, total_tokens, "
            f"jsonb_build_object('span_type', {span_type}, 'relations', {relations}, "
            "'call_id', detail_json->'call_id', "
            "'attributes', jsonb_build_object('call_id', detail_json->'attributes'->'call_id')) AS detail_json "
            f"FROM {self.node_table} WHERE {where} AND node_type IN ('ROOT','SPAN') AND registered_at >= %s "
            f"AND ({condition})",
            [*args, self.read_cutoff],
        )
        return [_decode(row, "detail_json") for row in self.cursor.fetchall()]

    def overview_pending(self, trace_ids):
        """查询总览范围内最早收到的未整理事件。

        Args:
            trace_ids: 总览涉及的 Trace ID 集合。

        Returns:
            含 oldest_at 的字典。无积压时该字段为 None。
        """
        if not trace_ids:
            return {"oldest_at": None}
        where, args = _where(self.product_id, trace_id=trace_ids)
        self.cursor.execute(
            f"SELECT MIN(received_at) AS oldest_at FROM {self.event_table} WHERE {where} AND processed_at IS NULL",
            args,
        )
        return self.cursor.fetchone()

    def overview_entry_stages(self, start, end, cutoff):
        """按入口登记窗口读取入口 Trace 的阶段,供总览汇总。

        Args:
            start: 入口窗口开始时间,包含该时刻。
            end: 入口窗口结束时间,不含该时刻。
            cutoff: 入口与阶段共同使用的保留期下界。

        Returns:
            满足入口窗口及保留期的阶段行列表。
        """
        self.cursor.execute(
            "SELECT s.trace_id, s.node_key, s.status, s.start_at, s.end_at, s.duration_ms, s.updated_at "
            f"FROM {self.node_table} r JOIN {self.node_table} s ON s.product_id=r.product_id AND s.trace_id=r.trace_id "
            "WHERE r.product_id=%s AND r.node_type='ROOT' AND r.origin_trace_id IS NULL "
            "AND r.registered_at >= %s AND r.registered_at < %s "
            "AND s.node_type='STAGE' AND s.registered_at >= %s",
            (self.product_id, max(start, cutoff), end, cutoff),
        )
        return list(self.cursor.fetchall())

    def overview_dispatches(self, trace_ids, cutoff):
        """读取异步任务派发 Span 的状态和明细,供总览聚合。

        Args:
            trace_ids: 候选 Trace ID 集合。
            cutoff: 派发 Span 登记时间的包含下界。

        Returns:
            明细已解码的异步派发行列表。
        """
        where, args = _where(self.product_id, trace_id=trace_ids)
        self.cursor.execute(
            f"SELECT trace_id, status, updated_at, detail_json FROM {self.node_table} "
            f"WHERE {where} AND node_type='SPAN' AND registered_at >= %s "
            "AND (detail_json->>'span_type')='async_task'",
            [*args, cutoff],
        )
        return [_decode(row, "detail_json") for row in self.cursor.fetchall()]

    def read_rows(self, *, trace_ids=None, request_id=None, node_types=None,
                  node_keys=None, origin_trace_ids=None, start_at=None, end_at=None):
        """按标识、类型和登记窗口读取当前产品的查询节点。

        Args:
            trace_ids: Trace ID 集合。None 表示不限制链路。
            request_id: 请求标识。None 表示不限制请求。
            node_types: 节点类型集合。None 表示保留各类型。
            node_keys: 节点键集合。None 表示不限制节点键。
            origin_trace_ids: 来源 Trace ID 集合,用于筛选关联链路。
            start_at: 节点登记时间的包含下界,可省略。
            end_at: 节点登记时间的排除上界,可省略。

        Returns:
            保留期内符合条件的节点行列表,detail_json 已解码。
        """
        where, args = _where(self.product_id, trace_id=trace_ids, request_id=request_id,
                             node_type=node_types, node_key=node_keys, origin_trace_id=origin_trace_ids)
        if start_at is not None:
            where += " AND registered_at >= %s"
            args.append(start_at)
        if end_at is not None:
            where += " AND registered_at < %s"
            args.append(end_at)
        self.cursor.execute(
            f"SELECT * FROM {self.node_table} WHERE {where} AND registered_at >= %s",
            [*args, self.read_cutoff],
        )
        return [_decode(row, "detail_json") for row in self.cursor.fetchall()]

    def pending(self, *, trace_ids=None, request_id=None):
        """统计当前快照下等待整理的事件,并按筛选范围定位相关节点。

        Args:
            trace_ids: Trace ID 集合,可省略。
            request_id: 请求标识,可省略。

        Returns:
            包含积压总数、最早接收时间及各 Trace 计数的字典。有筛选条件时附带根链路和 Span 标识。
        """
        where, args = _where(self.product_id, trace_id=trace_ids, request_id=request_id)
        self.cursor.execute(
            f"SELECT trace_id, COUNT(*) AS event_count, MIN(received_at) AS oldest_at FROM {self.event_table} "
            f"WHERE {where} AND processed_at IS NULL GROUP BY trace_id", args,
        )
        rows = self.cursor.fetchall()
        counts = {row["trace_id"]: row["event_count"] for row in rows}
        root_trace_ids = []
        node_keys = []
        if trace_ids is not None or request_id is not None:
            self.cursor.execute(
                f"SELECT DISTINCT trace_id,node_type,span_id FROM {self.event_table} "
                f"WHERE {where} AND processed_at IS NULL AND node_type IN ('ROOT','SPAN')",
                args,
            )
            for row in self.cursor.fetchall():
                if row["node_type"] == "ROOT":
                    root_trace_ids.append(row["trace_id"])
                if row["span_id"]:
                    node_keys.append(row["span_id"])
        return {
            "count": sum(counts.values()),
            "oldest_at": min((row["oldest_at"] for row in rows), default=None),
            "trace_ids": sorted(counts),
            "by_trace": counts,
            "root_trace_ids": sorted(set(root_trace_ids)),
            "node_keys": sorted(set(node_keys)),
        }

    def pending_roots(self, start, end, *, request_id=None, trace_ids=None, entry_only=False, operation=None):
        """定位指定窗口中已登记且等待整理的根事件。

        Args:
            start: 根事件发生时间的包含下界。
            end: 根事件发生时间的排除上界。
            request_id: 可选的请求标识。
            trace_ids: 可选的 Trace ID 集合。
            entry_only: 是否将范围限制为入口 Trace。
            operation: 可选的业务操作类型。

        Returns:
            符合窗口、保留期和筛选条件的 Trace ID 集合。
        """
        where, args = _where(self.product_id, trace_id=trace_ids, request_id=request_id)
        where += (
            " AND processed_at IS NULL AND node_type='ROOT' AND event_type IN ('QUEUED','STARTED')"
            " AND occurred_at >= %s AND occurred_at < %s"
        )
        args.extend((max(start, self.read_cutoff), end))
        if entry_only:
            where += " AND COALESCE(data_json->>'trace_kind', 'ENTRY') = 'ENTRY'"
        operations = selected_values(operation)
        if operations:
            where += f" AND (data_json->>'operation') IN ({_values(operations)})"
            args.extend(operations)
        self.cursor.execute(f"SELECT DISTINCT trace_id FROM {self.event_table} WHERE {where}", args)
        return {row["trace_id"] for row in self.cursor.fetchall()}


class TraceStore:
    def __init__(self, pool, product_id, generation="1"):
        """绑定 Trace 存储所用的连接池、产品和查询快照代次。

        Args:
            pool: 提供 connection() 的 psycopg3 连接池。
            product_id: 当前产品的标识。
            generation: 查询快照代次,默认值为字符串 1。

        Returns:
            None。
        """
        self.pool = pool
        self.product_id = product_id
        self.event_table, self.node_table = _table_names(product_id)
        self.generation = generation

    @contextmanager
    def _transaction(self, read_only=False):
        """借用连接并建立事务。退出时提交或回滚,随后归还连接。

        psycopg3 默认 autocommit=False,无需显式 begin()。
        pool.connection() 上下文管理器在退出时自动提交/回滚;
        这里显式 commit/rollback 以精确控制异常路径。

        只读快照:在执行任何查询前设置 isolation_level + readonly,
        psycopg3 据此在首个查询前发送合适的 BEGIN。

        Args:
            read_only: 是否开启 REPEATABLE READ 的只读一致性快照。

        Yields:
            供事务体使用的字典行游标。
        """
        with self.pool.connection() as conn:
            if read_only:
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                conn.read_only = True
            try:
                with conn.cursor(row_factory=dict_row) as cursor:
                    yield cursor
                    conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def ensure_schema(self):
        """启动时按业务库规范初始化当前产品的事件表和节点表。

        feat 模式:CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS,
        DDL 自管(无 ensure_table/rename_legacy_table)。
        """
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(EVENT_DDL.format(table=self.event_table))
                for idx in _EVENT_INDEXES:
                    cur.execute(idx.format(table=self.event_table))
                cur.execute(NODE_DDL.format(table=self.node_table))
                for idx in _NODE_INDEXES:
                    cur.execute(idx.format(table=self.node_table))
            conn.commit()

    @contextmanager
    def read_snapshot(self):
        """在只读一致性快照中创建产品范围内的读对象。

        Yields:
            绑定当前事务的 TraceReader,供上下文内的多次查询复用。
        """
        with self._transaction(read_only=True) as cursor:
            yield TraceReader(cursor, self.product_id, self.generation)

    def read_rows(self, **filters):
        """开启读快照并查询当前产品的节点行。

        Args:
            **filters: 传给 TraceReader.read_rows 的标识、类型及时间筛选项。

        Returns:
            明细已解码的节点行列表。
        """
        with self.read_snapshot() as reader:
            return reader.read_rows(**filters)

    def pending(self, **filters):
        """开启读快照并统计等待整理的事件。

        Args:
            **filters: 传给 TraceReader.pending 的 Trace 或请求标识筛选项。

        Returns:
            事件积压统计字典。
        """
        with self.read_snapshot() as reader:
            return reader.pending(**filters)

    def source_events(self, source_key, event_type="QUEUED"):
        """按来源键读取仍有有效根登记的历史事件,用于恢复派发上下文。

        Args:
            source_key: 关联业务派发项的来源键。
            event_type: 待查的事件类型,默认读取 QUEUED。

        Returns:
            载荷已解码的事件行列表。
        """
        with self._transaction(read_only=True) as cursor:
            cursor.execute(
                f"SELECT e.* FROM {self.event_table} e WHERE e.product_id=%s AND e.source_key=%s AND e.event_type=%s "
                f"AND EXISTS (SELECT 1 FROM {self.event_table} r WHERE r.product_id=e.product_id AND r.trace_id=e.trace_id "
                "AND r.node_type='ROOT' AND r.event_type IN ('STARTED','QUEUED') "
                "AND r.occurred_at >= now() - INTERVAL '6 months')",
                (self.product_id, source_key, event_type),
            )
            return [_decode(row, "data_json") for row in cursor.fetchall()]

    def pending_retry(self, source_key):
        """读取同一业务最后登记且尚未结束的重试来源。

        Args:
            source_key: 产品、来源类型和稳定业务标识组成的散列。

        Returns:
            包含原派发上下文的事件明细,已结束或过期时返回 None。
        """
        with self._transaction(read_only=True) as cursor:
            cursor.execute(
                f"SELECT trace_id, span_id, event_type, data_json FROM {self.event_table} WHERE product_id=%s "
                "AND source_key=%s AND event_type IN ('RETRY_BOUND','RETRY_SCHEDULED','RETRY_CLOSED') AND node_type='SPAN' "
                "AND occurred_at >= %s ORDER BY received_at DESC, event_id DESC LIMIT 1",
                (self.product_id, source_key, retention_cutoff(utcnow())),
            )
            row = cursor.fetchone()
            if row is None or row["event_type"] == "RETRY_CLOSED":
                return None
            # 观测超时不结束业务重试,后续执行继续关联原入口。
            cursor.execute(
                f"SELECT event_id FROM {self.event_table} WHERE product_id=%s AND trace_id=%s "
                "AND event_type IN ('SUCCEEDED','FAILED','SKIPPED') "
                "AND (node_type='ROOT' OR (node_type='SPAN' AND span_id=%s)) LIMIT 1",
                (self.product_id, row["trace_id"], row["span_id"]),
            )
            if cursor.fetchone() is not None:
                return None
            return _decode(row, "data_json")["data_json"]

    def register_attempt(self, context, source_ref, build_event):
        """在原入口锁内分配同一业务的 Worker 尝试序号。

        Args:
            context: 原派发节点上下文。
            source_ref: 各次重试共同使用的业务来源标识。
            build_event: 接收尝试序号并构造登记事件的函数。

        Returns:
            从 1 开始的尝试序号。
        """
        with self._transaction() as cursor:
            cursor.execute(
                f"SELECT event_id FROM {self.event_table} "
                "WHERE product_id=%s AND trace_id=%s AND node_type='ROOT' "
                "AND event_type IN ('STARTED','QUEUED') FOR UPDATE",
                (self.product_id, context.trace_id),
            )
            if not cursor.fetchall():
                return 1
            key = sha256(f"{self.product_id}\0trace_attempt\0{context.trace_id}:{context.span_id}:{source_ref}".encode()).hexdigest()
            cursor.execute(
                f"SELECT data_json FROM {self.event_table} WHERE product_id=%s AND source_key=%s "
                "AND event_type='ATTEMPT_STARTED' ORDER BY received_at DESC, event_id DESC LIMIT 1",
                (self.product_id, key),
            )
            previous = cursor.fetchone()
            attempt = int(_decode(previous, "data_json")["data_json"]["attempt_no"]) + 1 if previous else 1
            event = build_event(attempt)
            event["source_key"] = key
            self._append(cursor, [event])
            return attempt

    def purge_expired(self, limit=100, *, now=None):
        """按批删除超出保留期的事件及查询节点。删除前锁定根事件并复核其登记时间。

        Args:
            limit: 单次扫描最多选取的候选 Trace 数。
            now: 计算保留期下界的 UTC 基准,默认使用当前时刻。

        Returns:
            实际删除数据的 Trace 数。
        """
        cutoff = retention_cutoff(now or utcnow())
        with self._transaction(read_only=True) as cursor:
            cursor.execute(
                f"SELECT trace_id FROM {self.node_table} WHERE product_id=%s AND node_type='ROOT' "
                "AND registered_at < %s ORDER BY registered_at LIMIT %s",
                (self.product_id, cutoff, limit),
            )
            trace_ids = [row["trace_id"] for row in cursor.fetchall()]
            if len(trace_ids) < limit:
                # 尚在事件表等待整理的入口同样纳入保留期清理。
                cursor.execute(
                    f"SELECT DISTINCT trace_id FROM {self.event_table} WHERE product_id=%s AND processed_at IS NULL "
                    "AND node_type='ROOT' AND event_type IN ('STARTED','QUEUED') AND occurred_at < %s LIMIT %s",
                    (self.product_id, cutoff, limit - len(trace_ids)),
                )
                trace_ids.extend(row["trace_id"] for row in cursor.fetchall())

        deleted = 0
        for trace_id in dict.fromkeys(trace_ids):
            with self._transaction() as cursor:
                identity = (self.product_id, trace_id)
                # 锁住根登记事件,在删除前复核保留期并与并发写入互斥。
                cursor.execute(
                    f"SELECT occurred_at FROM {self.event_table} WHERE product_id=%s AND trace_id=%s AND node_type='ROOT' "
                    "AND event_type IN ('STARTED','QUEUED') ORDER BY occurred_at FOR UPDATE",
                    identity,
                )
                starts = cursor.fetchall()
                if starts and starts[0]["occurred_at"] >= cutoff:
                    continue
                cursor.execute(f"DELETE FROM {self.event_table} WHERE product_id=%s AND trace_id=%s", identity)
                removed = cursor.rowcount
                cursor.execute(f"DELETE FROM {self.node_table} WHERE product_id=%s AND trace_id=%s", identity)
                deleted += bool(removed or cursor.rowcount)
        return deleted

    def finish_entry(self, root, build_event):
        """根据 HTTP 或后台函数返回结果及派发终态,在事务内尝试收尾入口 Trace。

        Args:
            root: 提供入口 Trace ID 和事件上下文的对象。
            build_event: 接收 root、终态和明细字典并构造事件的回调。

        Returns:
            None。入口是否收尾以事件表为准。
        """
        with self._transaction() as cursor:
            self._finish_entry(cursor, root.trace_id, lambda status: build_event(root, status, {}))

    def _finish_entry(self, cursor, trace_id, build_event):
        """锁住根登记,汇总已受理入口的各派发 Span 终态。

        Args:
            cursor: 当前写事务的游标。
            trace_id: 需要收尾的入口 Trace ID。
            build_event: 接收汇总终态并构造入口终态事件的回调。

        Returns:
            入口已有终态或本次已写入终态时返回 True,否则返回 False。
        """
        # 以同一个入口登记事件串行化请求回执、后台回执和超时扫描触发的收尾。
        cursor.execute(
            f"SELECT event_id, occurred_at FROM {self.event_table} "
            "WHERE product_id=%s AND trace_id=%s AND node_type='ROOT' AND event_type IN ('STARTED','QUEUED') "
            "AND occurred_at >= %s FOR UPDATE",
            (self.product_id, trace_id, retention_cutoff(utcnow())),
        )
        starts = cursor.fetchall()
        if not starts:
            return False
        started_at = min(row["occurred_at"] for row in starts)
        cursor.execute(
            f"SELECT span_id, node_type, event_type, source_key, data_json FROM {self.event_table} "
            "WHERE product_id=%s AND trace_id=%s AND ((node_type='ROOT' "
            "AND event_type IN ('HTTP_OBSERVED','EXECUTION_FINISHED','FAILED','SUCCEEDED','SKIPPED')) "
            "OR (node_type='SPAN' "
            "AND ((event_type='QUEUED' AND source_key IS NOT NULL) OR event_type IN ('FAILED','SUCCEEDED','SKIPPED')))) "
            "ORDER BY received_at, event_id FOR UPDATE",
            (self.product_id, trace_id),
        )
        known = {}
        dispatched = set()
        admitted = False
        for row in cursor.fetchall():
            event_type = row["event_type"]
            if row["node_type"] == "ROOT":
                if event_type in TERMINAL_STATUS:
                    return True
                code = _decode(row, "data_json")["data_json"].get("http_status")
                admitted |= event_type == "EXECUTION_FINISHED" or (isinstance(code, int) and code < 400)
            elif event_type == "QUEUED":
                dispatched.add(row["span_id"])
            else:
                known[row["span_id"]] = event_type
        # 入口已返回且所有已登记的派发 Span 均有终态时,汇总入口结果。
        if admitted and dispatched and dispatched <= known.keys():
            status = "FAILED" if any(known[span] == "FAILED" for span in dispatched) else "SUCCEEDED"
            event = build_event(status)
            # 异步入口可能由另一消费线程收尾,使用已保存的入口时间计算完整等待区间。
            if event["occurred_at"] >= started_at:
                event["data_json"]["duration_ms"] = int((event["occurred_at"] - started_at).total_seconds() * 1000)
            self._append(cursor, [event])
            return True
        return False

    def append(self, *events):
        """在一个事务内写入一批 Trace 事件。

        Args:
            *events: 一个或多个待写入的 Trace 事件字典。

        Returns:
            None。空批次直接返回。
        """
        if not events:
            return
        with self._transaction() as cursor:
            self._append(cursor, events)

    def _append(self, cursor, events):
        """在已有事务内写入根登记有效的事件,按事件 ID 校验重放一致性。

        Args:
            cursor: 当前写事务的游标。
            events: 同一产品的事件序列,允许根节点和子节点同批登记。

        Returns:
            None。产品不匹配或同一事件 ID 载荷冲突时抛出 ValueError。
        """
        cutoff = retention_cutoff(utcnow())
        registered = set()
        awaiting_root = set()
        for event in events:
            if event["product_id"] != self.product_id:
                raise ValueError("Trace event product does not match the store")
            if event["node_type"] == "ROOT" and event["event_type"] in ROOT_STARTS:
                if event["occurred_at"] >= cutoff:
                    registered.add(event["trace_id"])
            else:
                awaiting_root.add(event["trace_id"])
        unseen = sorted(awaiting_root - registered)
        if unseen:
            # 子节点和补写事件以仍在保留期内的根登记为准,允许同批登记。
            cursor.execute(
                f"SELECT trace_id FROM {self.event_table} WHERE product_id=%s "
                f"AND trace_id IN ({_values(unseen)}) AND node_type='ROOT' AND event_type IN ('STARTED','QUEUED') "
                "AND occurred_at >= %s FOR SHARE",
                (self.product_id, *unseen, cutoff),
            )
            registered.update(row["trace_id"] for row in cursor.fetchall())
        accepted = [event for event in events if event["trace_id"] in registered and event["occurred_at"] >= cutoff]
        if not accepted:
            return
        # 同一批内以微秒偏移保存入队顺序,供整理线程稳定读取。
        row = f"({_values(EVENT_KEYS)}, now() + make_interval(secs => %s / 1e6))"
        values = [
            value
            for index, event in enumerate(accepted)
            for value in (
                *(Json(event[key]) if key == "data_json" else event.get(key) for key in EVENT_KEYS),
                index,
            )
        ]
        # ON CONFLICT DO NOTHING:冲突行不计入 rowcount,rowcount < len(accepted) 即有重放。
        cursor.execute(
            f"INSERT INTO {self.event_table} ({', '.join(EVENT_KEYS)}, received_at) "
            f"VALUES {', '.join([row] * len(accepted))} "
            f"ON CONFLICT (product_id, event_id) DO NOTHING",
            values,
        )
        if cursor.rowcount != len(accepted):
            # 重放使用原事件 ID,回读载荷校验同一 ID 的内容一致性。
            ids = sorted({event["event_id"] for event in accepted})
            cursor.execute(
                f"SELECT * FROM {self.event_table} WHERE product_id=%s AND event_id IN ({_values(ids)})",
                (self.product_id, *ids),
            )
            matches = {row["event_id"]: _decode(row, "data_json") for row in cursor.fetchall()}
            for event in accepted:
                existing = matches[event["event_id"]]
                if any(existing[key] != event.get(key) for key in EVENT_KEYS):
                    raise ValueError("Trace event ID already has different data")

    def _write_nodes(self, cursor, nodes, now):
        """批量新增或更新查询节点,并写入统一的更新时间。

        Args:
            cursor: 当前写事务的游标。
            nodes: 待写入的节点字典序列,会就地更新 updated_at。
            now: 本批提交使用的 UTC 更新时间。

        Returns:
            None。
        """
        values = []
        for node in nodes:
            node["updated_at"] = now
            values.append(tuple(
                Json(node[key]) if key == "detail_json" else node[key]
                for key in NODE_KEYS
            ))
        updates = ", ".join(f"{key}=EXCLUDED.{key}" for key in NODE_KEYS if key not in IDENTITY)
        cursor.executemany(
            f"INSERT INTO {self.node_table} ({', '.join(NODE_KEYS)}) VALUES ({_values(NODE_KEYS)}) "
            f"ON CONFLICT ({', '.join(IDENTITY)}) DO UPDATE SET {updates}", values,
        )

    def _merge(self, cursor, events):
        """按 Trace 整理事件,在同一事务内更新节点、根摘要和事件处理标记。

        Args:
            cursor: 当前写事务的游标。
            events: 本批待整理的已解码事件序列。

        Returns:
            实际标记为已处理的事件数。查询表与本批都缺少根节点时,子事件留待后续批次。
        """
        by_trace = defaultdict(list)
        for event in events:
            by_trace[event["trace_id"]].append(event)
        if not by_trace:
            return 0
        trace_ids = sorted(by_trace)
        cursor.execute(
            f"SELECT * FROM {self.node_table} WHERE product_id=%s AND trace_id IN ({_values(trace_ids)}) FOR UPDATE",
            (self.product_id, *trace_ids),
        )
        existing = defaultdict(dict)
        for row in cursor.fetchall():
            existing[row["trace_id"]][tuple(row[key] for key in IDENTITY)] = _decode(row, "detail_json")
        now = utcnow()
        updates = []
        ids = []
        for trace_id, trace_events in sorted(by_trace.items()):
            rows = existing[trace_id]
            root = next((row for row in rows.values() if row["node_type"] == "ROOT"), None)
            operation_missing = root is not None and root["operation"] is None
            revision = (root or {}).get("detail_json", {}).get("query_revision", 0)
            if root is None and not any(e["node_type"] == "ROOT" for e in trace_events):
                continue
            changed = {}
            # 同一 Trace 先整理根事件,子节点可继承当前根节点的操作类型。
            for index, event in enumerate(sorted(trace_events, key=lambda e: e["node_type"] != "ROOT"), start=1):
                key = node_identity(event)
                node = project(changed.get(key, rows.get(key)), event, root=root, revision=revision + index)
                changed[key] = node
                if node["node_type"] == "ROOT":
                    root = node
            previous_count = root["detail_json"].get("span_count", 0)
            previous_errors = root["detail_json"].get("error_span_count", 0)
            changed_spans = [row for row in changed.values() if row["node_type"] == "SPAN"]
            added = 0
            error_delta = 0
            # 比较同一 Span 更新前后的状态,按增量汇总节点数和失败数。
            for row in changed_spans:
                previous = rows.get(tuple(row[key] for key in IDENTITY))
                added += previous is None
                error_delta += (row["status"] == "FAILED") - (previous is not None and previous["status"] == "FAILED")
            root["detail_json"].update(
                query_revision=revision + len(trace_events),
                span_count=previous_count + added,
                error_span_count=previous_errors + error_delta,
            )
            all_rows = rows | changed
            # 根开始事件补到后,将已整理的子节点同步归入该业务操作。
            if operation_missing and root["operation"]:
                for key, row in all_rows.items():
                    if row["operation"] is None:
                        changed[key] = dict(row, operation=root["operation"])
            model_rows = [
                row for row in all_rows.values()
                if row["detail_json"].get("span_type") in {"model", "embedding"}
            ]
            if model_rows:
                root["total_tokens"] = (
                    sum(row["total_tokens"] for row in model_rows)
                    if all(row["total_tokens"] is not None for row in model_rows) else None
                )
            changed[tuple(root[key] for key in IDENTITY)] = root
            updates.extend(changed.values())
            ids.extend(event["event_id"] for event in trace_events)
        if ids:
            # 节点更新和事件的已整理标记在同一个事务提交。
            self._write_nodes(cursor, updates, now)
            cursor.execute(
                f"UPDATE {self.event_table} SET processed_at=%s WHERE product_id=%s AND event_id IN ({_values(ids)})",
                [now, self.product_id, *ids],
            )
        return len(ids)

    def process_batch(self, shard, limit=100, byte_limit=512 * 1024):
        """获取产品分片的命名锁并整理一批未处理事件,提交后释放锁。

        Args:
            shard: 由 Trace ID 首位十六进制字符确定的整数分片。
            limit: 单次最多读取的事件数。
            byte_limit: 本批载荷字节上限,始终保留首个事件以推进队列。

        Returns:
            本次已整理的事件数。分片锁被占用时返回 0。
        """
        lock = "mem0-trace:" + sha256(f"{self.product_id}:{shard}".encode()).hexdigest()[:40]
        with self._transaction() as cursor:
            # 同一产品分片在多实例间互斥,不同分片独立并发。
            # pg_advisory_lock 在同一 connection 内持锁,事务提交前不会释放。
            cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock,))
            cursor.fetchone()
            try:
                cursor.execute(
                    f"SELECT * FROM {self.event_table} WHERE product_id=%s "
                    "AND project_shard=%s "
                    "AND processed_at IS NULL ORDER BY received_at,event_id LIMIT %s FOR UPDATE SKIP LOCKED",
                    (self.product_id, format(shard, "x"), limit),
                )
                events = []
                size = 0
                # 同时限制批次的事件数与载荷大小,保留首个事件以推进队列。
                for raw in cursor.fetchall():
                    encoded = raw["data_json"]
                    # psycopg3 从 JSONB 列返回的是已解析的 Python 对象,重新编码以计算字节大小。
                    if not isinstance(encoded, (str, bytes)):
                        encoded = json.dumps(encoded, ensure_ascii=False)
                    size += len(encoded.encode("utf-8") if isinstance(encoded, str) else encoded)
                    if size > byte_limit and events:
                        break
                    events.append(_decode(raw, "data_json"))
                count = self._merge(cursor, events)
                # 提交整理结果后再交出分片锁,下一批从已提交状态继续。
                conn = cursor.connection
                conn.commit()
                return count
            finally:
                cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock,))
                cursor.fetchone()

    def pending_shards(self):
        """查询当前产品仍有未处理事件的分片。

        Returns:
            按升序排列的整数分片列表。
        """
        with self._transaction(read_only=True) as cursor:
            cursor.execute(
                f"SELECT DISTINCT project_shard AS shard FROM {self.event_table} "
                "WHERE product_id=%s AND processed_at IS NULL", (self.product_id,),
            )
            return sorted(int(row["shard"], 16) for row in cursor.fetchall())

    def expire_due(self, grace_s=30):
        """获取产品级超时扫描锁,恢复可确认的业务终态或写入观测超时事件。

        Args:
            grace_s: 预期结束后再等待的宽限秒数。

        Returns:
            None。扫描锁被其他实例持有时直接返回。
        """
        lock = "mem0-trace-expiry:" + sha256(self.product_id.encode()).hexdigest()[:40]
        with self._transaction() as cursor:
            cursor.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock,))
            cursor.fetchone()
            try:
                self._expire_due(cursor, grace_s)
                cursor.connection.commit()
            finally:
                cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock,))
                cursor.fetchone()

    def _expire_due(self, cursor, grace_s):
        """扫描超时节点,先处理子节点,再恢复或收尾异步入口。

        Args:
            cursor: 当前写事务的游标。
            grace_s: 预期结束时间之后的宽限秒数。

        Returns:
            None。补写结果进入事件表,由后续整理更新查询节点。
        """
        now = utcnow()
        cursor.execute(
            f"SELECT * FROM {self.node_table} WHERE product_id=%s AND status IN ('WAITING','PROCESSING') "
            "AND expected_end_at <= %s AND registered_at >= %s ORDER BY expected_end_at LIMIT 100",
            (self.product_id, now - timedelta(seconds=grace_s), retention_cutoff(now)),
        )
        due = [_decode(row, "detail_json") for row in cursor.fetchall()]
        statuses = self._task_statuses(cursor, due)
        # 先恢复子节点的任务结果,随后再尝试由派发 Span 汇总异步入口。
        for row in sorted(due, key=lambda node: node["node_type"] == "ROOT"):
            detail = row["detail_json"]
            if row["node_type"] == "ROOT" and detail.get("execution_mode") == "async" and self._finish_entry(
                cursor, row["trace_id"],
                lambda status, node=row: self._deadline_event(node, status, now, {"completeness_reason": "recovered"}),
            ):
                continue
            if self._has_terminal_event(cursor, row):
                continue
            proof = statuses.get(detail.get("source_ref")) if detail.get("source_kind") == "input_operation" else None
            # 有任务表回执时恢复业务终态,否则只确认观测超时。
            if proof:
                status = proof["status"]
                recorded_at = max(row["registered_at"], proof["finished_at"])
                event = self._deadline_event(row, status, recorded_at, {
                    "source_status": status, "completeness_reason": "recovered",
                    "result": {"business_effect": status},
                })
            else:
                event = self._deadline_event(
                    row, "MONITOR_EXPIRED", row["expected_end_at"] + timedelta(seconds=grace_s),
                    {"failure_category": "observability_timeout", "result": {"business_effect": "UNKNOWN"}},
                )
            self._append(cursor, [event])

    def _has_terminal_event(self, cursor, node):
        """检查节点已有的收尾事件。多轮阶段需要核对所有仍开放的轮次。

        Args:
            cursor: 当前事务的游标。
            node: 含唯一标识及阶段轮次明细的查询节点。

        Returns:
            已存在相应收尾事件时返回 True,否则返回 False。
        """
        is_stage = node["node_type"] == "STAGE"
        stage = node["node_key"] if is_stage else node["stage_key"]
        span = None if is_stage else node["node_key"]
        # PG 用 IS NOT DISTINCT FROM 替代 MySQL <=> (NULL-safe equality)。
        condition = (
            f" FROM {self.event_table} WHERE product_id=%s AND trace_id=%s AND node_type=%s "
            "AND stage_key IS NOT DISTINCT FROM %s AND span_id IS NOT DISTINCT FROM %s AND "
            "event_type IN ('SUCCEEDED','FAILED','SKIPPED','MONITOR_EXPIRED')"
        )
        # 业务结果确认与节点终态分别上报,缺少终态时仍由超期扫描收尾。
        identity = (self.product_id, node["trace_id"], node["node_type"], stage, span)
        stage_runs = node["detail_json"].get("stage_runs", {}) if is_stage else {}
        if not stage_runs:
            cursor.execute("SELECT event_id" + condition + " LIMIT 1", identity)
            return cursor.fetchone() is not None

        # 同一阶段的终态按 stage_run_id 逐轮核对。
        open_runs = {run_id for run_id, run in stage_runs.items() if "end" not in run}
        cursor.execute(
            "SELECT event_type, data_json->>'stage_run_id' AS run_id" + condition,
            identity,
        )
        terminal_events = cursor.fetchall()
        return any(event["event_type"] == "MONITOR_EXPIRED" for event in terminal_events) or (
            open_runs <= {event["run_id"] for event in terminal_events}
        )

    def _task_statuses(self, cursor, nodes):
        """feat 无 async_tasks 表,此方法返回空 dict。

        Args:
            cursor: 当前事务的游标。
            nodes: 候选节点序列,其中输入操作 Span 携带业务来源引用。

        Returns:
            空字典。feat 无异步任务表,所有超时节点走观测超时路径。
        """
        return {}

    def _deadline_event(self, node, status, at, data):
        """为超时扫描构造可幂等写入的事件,节点和状态共同决定事件 ID。

        Args:
            node: 需要恢复或标记超时的查询节点。
            status: 补写的终态或 MONITOR_EXPIRED。
            at: 事件发生的 UTC 时间。
            data: 补写事件的载荷。

        Returns:
            包含节点标识、稳定事件 ID 和补写载荷的事件字典。
        """
        identity = ":".join(node[key] for key in IDENTITY)
        # 为节点状态生成稳定事件 ID,重复扫描时按同一事件合并。
        return {
            "product_id": self.product_id,
            "event_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"trace-deadline:{status}:{identity}")),
            "request_id": node["request_id"], "trace_id": node["trace_id"], "node_type": node["node_type"],
            "stage_key": node["node_key"] if node["node_type"] == "STAGE" else node["stage_key"],
            "span_id": None if node["node_type"] == "STAGE" else node["node_key"],
            "parent_span_id": node["parent_span_id"], "source_key": None,
            "event_type": status, "occurred_at": at, "data_json": data,
        }
