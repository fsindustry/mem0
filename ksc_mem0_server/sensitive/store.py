"""Product-isolated sensitive SQL store(PostgreSQL 版)。

迁移自参考库 release-v2.3 ksc-mem0/mem0_server/sensitive/store.py,改造:
  - pymysql/PooledDB → psycopg3 ConnectionPool(with pool.connection() as conn)
  - SSCursor 流式游标 → psycopg3 named cursor(server-side,大结果避免全缓冲)
  - INSERT IGNORE → ON CONFLICT DO NOTHING
  - JSON_CONTAINS(JSON_EXTRACT(...)) → JSONB @> 操作符
  - TIMESTAMPADD/UTC_TIMESTAMP → now() - INTERVAL
  - DELETE ... LIMIT → ctid IN (subquery LIMIT)
  - pymysql.OperationalError 死锁(1205/1213) → psycopg.errors.DeadlockDetected 重试

每次更新参数化;错误在上层映射。表名固定(去 `_{pid}` 后缀,每 product 独立库)。
"""

import json
import logging
from contextlib import contextmanager

import psycopg

from ksc_mem0_server.runtime_settings import validate_product_id

from .errors import CommitUnknown, SensitiveError
from .rules import DEFINITION_MAP, DEFINITIONS, canonical, record_rule_ids, validate_rows
from .schema import COLUMNS, check_schema, schema_sql

logger = logging.getLogger(__name__)

JSON_FIELDS = ("policy_rules", "hit_spans", "hit_rules", "related_targets")


def fetch_all(cur):
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) if not isinstance(r, dict) else r for r in cur.fetchall()]


def decode_record(row):
    for key in JSON_FIELDS:
        value = row.get(key)
        row[key] = json.loads(value) if isinstance(value, (str, bytes)) else value
    return row


class SensitiveStore:
    def __init__(self, pool, product_id: str):
        validate_product_id(product_id)
        self.pool, self.product_id = pool, product_id
        self.rules = "mem0_sensitive_rules"
        self.records = "mem0_sensitive_records"

    @contextmanager
    def transaction(self, *, stream=False):
        """借池拿连接,事务内 yield cursor;成功 commit(提交异常映射 CommitUnknown)。

        stream=True 用 named cursor(server-side)避免大结果全缓冲,需在 commit 前消费完。
        """
        with self.pool.connection() as conn:
            try:
                if stream:
                    cur = conn.cursor(name=f"sensitive_stream_{id(conn)}")
                else:
                    cur = conn.cursor()
                try:
                    yield cur
                finally:
                    cur.close()
                try:
                    conn.commit()
                except Exception:
                    raise CommitUnknown() from None
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    def initialize(self):
        with self.transaction() as cur:
            for ddl in schema_sql(self.product_id):
                cur.execute(ddl)
        with self.transaction() as cur:
            check_schema(cur, (self.rules, self.records))
        # 死锁重试:整事务重试,不分单行,不修复部分规则集。
        for attempt in range(3):
            try:
                self._seed_rules()
                break
            except psycopg.errors.DeadlockDetected:
                if attempt == 2:
                    raise

    def _seed_rules(self):
        # 镜像拥有定义;SQL 拥有状态。仅在启动时同步,周期 reload / 规则管理请求不同步。
        synchronized = []
        with self.transaction() as cur:
            rows = self.load_rules(cur, lock=True)
            if not rows:
                for definition in DEFINITIONS:
                    item = {"product_id": self.product_id, **dict(definition)}
                    names = list(item)
                    cur.execute(
                        f"INSERT INTO {self.rules} ({','.join(names)}) "
                        f"VALUES ({','.join(['%s'] * len(names))}) "
                        f"ON CONFLICT (rule_id) DO NOTHING",
                        tuple(item.values()),
                    )
                rows = self.load_rules(cur, lock=True)
            else:
                immutable = {
                    rid: {k: v for k, v in definition.items() if k not in ("status", "retired")}
                    for rid, definition in DEFINITION_MAP.items()
                }
                # 写入前校验 prospective 完整策略:缺失/未知 active 规则与非法状态仍失败;
                # 定义刷新不得静默重置运维选择(status/retired 保留)。
                validate_rows([{**row, **immutable.get(row["rule_id"], {})} for row in rows])
                for row in rows:
                    definition = immutable.get(row["rule_id"])
                    if definition is None or all(row.get(k) == v for k, v in definition.items()):
                        continue
                    names = [k for k in definition if k != "rule_id"]
                    cur.execute(
                        f"UPDATE {self.rules} SET "
                        + ",".join(f"{k} = %s" for k in names)
                        + " WHERE rule_id = %s AND product_id = %s",
                        tuple(definition[k] for k in names) + (row["rule_id"], self.product_id),
                    )
                    synchronized.append(row["rule_id"])
                rows = self.load_rules(cur, lock=True)
            validate_rows(rows)
            for table, columns in zip((self.rules, self.records), COLUMNS):
                cur.execute(f"SELECT {','.join(columns)} FROM {table} LIMIT 0")
        if synchronized:
            logger.info(
                "Synchronized sensitive rule definitions at startup: product_id=%s rule_ids=%s",
                self.product_id,
                synchronized,
            )

    def load_rules(self, cursor=None, *, lock=False):
        if cursor is None:
            with self.transaction() as cur:
                return self.load_rules(cur)
        cursor.execute(
            f"SELECT * FROM {self.rules} WHERE product_id = %s ORDER BY rule_id"
            + (" FOR UPDATE" if lock else ""),
            (self.product_id,),
        )
        return fetch_all(cursor)

    @contextmanager
    def update_rules(self, updates):
        with self.transaction() as cur:
            rows = self.load_rules(cur, lock=True)
            validate_rows(rows)
            by_id = {r["rule_id"]: r for r in rows}
            for item in updates:
                rid, status = item["rule_id"], item["status"]
                existing = by_id.get(rid)
                if not existing or existing["retired"]:
                    raise SensitiveError("SENSITIVE_RULE_NOT_FOUND", 404)
                if status and not existing["executable"]:
                    raise SensitiveError("SENSITIVE_RULE_NOT_EXECUTABLE", 400)
                cur.execute(
                    f"UPDATE {self.rules} SET status = %s, updated_at = now() "
                    f"WHERE rule_id = %s AND product_id = %s",
                    (status, rid, self.product_id),
                )
                existing["status"] = status
            yield rows  # 调用方在 COMMIT 前构造完整候选。

    def insert_record(self, record):
        item = {"product_id": self.product_id, **record}
        for key in JSON_FIELDS:
            if item.get(key) is not None:
                item[key] = canonical(item[key])
        names = list(item)
        with self.transaction() as cur:
            cur.execute(
                f"INSERT INTO {self.records} ({','.join(names)}) VALUES ({','.join(['%s'] * len(names))})",
                tuple(item.values()),
            )

    def bind(self, cursor, record_id, **ids):
        if not ids or set(ids) - {"event_id", "operation_id", "task_id"}:
            raise ValueError("Invalid sensitive association")
        cursor.execute(
            f"UPDATE {self.records} SET " + ",".join(f"{k} = %s" for k in ids) + " WHERE record_id = %s AND product_id = %s",
            (*ids.values(), record_id, self.product_id),
        )
        if cursor.rowcount != 1:
            raise SensitiveError("SENSITIVE_RECORD_UNAVAILABLE")

    def get_record(self, record_id):
        with self.transaction() as cur:
            cur.execute(
                f"SELECT * FROM {self.records} WHERE record_id = %s AND product_id = %s",
                (record_id, self.product_id),
            )
            rows = fetch_all(cur)
            return decode_record(rows[0]) if rows else None

    def find_binding(self, field, identity):
        if field not in ("operation_id", "event_id"):
            raise ValueError("Invalid association field")
        with self.transaction() as cur:
            cur.execute(
                f"SELECT * FROM {self.records} WHERE {field} = %s AND product_id = %s "
                f"ORDER BY created_at DESC LIMIT 1",
                (identity, self.product_id),
            )
            rows = fetch_all(cur)
            return decode_record(rows[0]) if rows else None

    def observe(self, record_id, targets):
        # Normalize the incoming batch before taking the record lock. Existing
        # snapshots remain authoritative, including deliberately omitted ones.
        incoming = {}
        for target in targets:
            incoming.setdefault((target["memory_type"], target["memory_id"]), dict(target))
        with self.transaction() as cur:
            cur.execute(
                f"SELECT related_targets, association_status FROM {self.records} "
                "WHERE record_id = %s AND product_id = %s FOR UPDATE",
                (record_id, self.product_id),
            )
            rows = fetch_all(cur)
            if not rows:
                return
            prior = rows[0]["related_targets"]
            prior = json.loads(prior) if isinstance(prior, (str, bytes)) else prior or []
            keys = {(t["memory_type"], t["memory_id"]) for t in prior}
            additions = [target for key, target in incoming.items() if key not in keys]
            if not additions:
                # 无新增:仅当状态未对齐或 targets 缺失时补一次,避免冗余写。
                if rows[0]["association_status"] != "OBSERVED" or rows[0]["related_targets"] is None:
                    cur.execute(
                        f"UPDATE {self.records} SET related_targets = %s::jsonb, association_status = 'OBSERVED' "
                        f"WHERE record_id = %s AND product_id = %s",
                        (canonical(prior), record_id, self.product_id),
                    )
                return
            budget = sum(len((t.get("preview") or "").encode()) for t in prior)
            for target in additions:
                target = dict(target)
                size = len((target.get("preview") or "").encode())
                if budget + size > 64 * 1024:
                    target.update(preview=None, preview_status="unavailable", preview_truncated=False)
                else:
                    budget += size
                prior.append(target)
            encoded = canonical(prior)
            if len(encoded.encode()) > 4 * 1024 * 1024:
                return  # 可选关联必须保持有界。
            cur.execute(
                f"UPDATE {self.records} SET related_targets = %s::jsonb, association_status = 'OBSERVED' "
                f"WHERE record_id = %s AND product_id = %s",
                (encoded, record_id, self.product_id),
            )

    def list_records(self, *, page=1, page_size=50, start=None, end=None, statuses=(), sources=(), rules=()):
        where, args = ["product_id = %s"], [self.product_id]
        for field, values in (("status", statuses), ("source", sources)):
            if values:
                where.append(f"{field} IN ({','.join(['%s'] * len(values))})")
                args.extend(values)
        if start:
            where.append("created_at >= %s")
            args.append(start)
        if end:
            where.append("created_at < %s")
            args.append(end)
        if rules:
            # 展开父规则 ID 为子规则 ID(mem0_3 record_rule_ids),再 JSONB @> 包含查询。
            expanded = record_rule_ids(rules)
            where.append("(" + " OR ".join("hit_rules @> %s::jsonb" for _ in expanded) + ")")
            args.extend(json.dumps([{"rule_id": r}]) for r in expanded)
        clause = " AND ".join(where)
        with self.transaction(stream=True) as cur:
            cur.execute(f"SELECT COUNT(*) FROM {self.records} WHERE {clause}", tuple(args))
            total = cur.fetchone()[0]
            cur.execute(
                f"SELECT * FROM {self.records} WHERE {clause} "
                f"ORDER BY created_at DESC, record_id DESC LIMIT %s OFFSET %s",
                (*args, page_size, (page - 1) * page_size),
            )
            # 流式消费完整行,只保留列表所需展示数据(避免数百 MiB 缓冲在驱动)。
            from .sanitizer import truncate

            names = [column[0] for column in cur.description]
            result = []
            while True:
                value = cur.fetchone()
                if value is None:
                    break
                record = decode_record(dict(zip(names, value)))
                summary, spans, shortened = truncate(
                    record.get("sanitized_context") or "", record.get("hit_spans") or [], 1024
                )
                record["_context_truncated"] = shortened
                record["sanitized_context"] = summary if record.get("sanitized_context") is not None else None
                record["hit_spans"] = spans
                record["_target_count"] = len(record.get("related_targets") or [])
                record["related_targets"] = []
                record["policy_rules"] = None
                result.append(record)
            return total, result

    def cleanup(self):
        """删 30 天前的记录,限 1000 行/次(分摊成本)。pg 无 DELETE LIMIT,用 ctid 子查询。"""
        with self.transaction() as cur:
            cur.execute(
                f"DELETE FROM {self.records} WHERE ctid IN ("
                f"SELECT ctid FROM {self.records} "
                f"WHERE created_at < now() - INTERVAL '30 days' LIMIT 1000)"
            )
