"""ProfileStore:画像向量存储(pgvector,自建 mem0_profile 表)。

迁移自参考库 profile/store.py(Milvus → pgvector),去 collection 后缀。
画像条目 metadata:user_id/agent_id/run_id, data, created_at/updated_at,
mention_count, category(identity/agent_habit/preference), strategy_name/id, version, snapshot_id。

P1b-2 提供基础 upsert/search/get/delete/list/count;版本过滤子句(P1b-3 闭环用)
与 category 强校验在 P1b-3 完善。
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from psycopg import sql
from psycopg.types.json import Json

logger = logging.getLogger(__name__)

PROFILE_CATEGORIES = ("identity", "agent_habit", "preference")


class ProfileStore:
    def __init__(self, pool, collection_name: str = "mem0_profile", dims: int = 1536) -> None:
        self.pool = pool
        self.collection = collection_name
        self.dims = dims
        self._create_col()

    def _create_col(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cur.execute(
                    sql.SQL(
                        "CREATE TABLE IF NOT EXISTS {} (id VARCHAR(64) PRIMARY KEY, embedding vector({}), metadata JSONB)"
                    ).format(sql.Identifier(self.collection), sql.Literal(self.dims))
                )
                cur.execute(
                    sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} USING hnsw (embedding vector_l2_ops)").format(
                        sql.Identifier(f"{self.collection}_emb_idx"), sql.Identifier(self.collection)
                    )
                )
            conn.commit()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def upsert(self, ids: List[str], vectors: List[List[float]], payloads: List[Dict[str, Any]]) -> None:
        if not ids:
            return
        rows = [(i, v, Json(self._normalize_payload(p))) for i, v, p in zip(ids, vectors, payloads)]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                self._upsert_in_tx(cur, rows)
            conn.commit()

    def _upsert_in_tx(self, cur, rows) -> None:
        """在调用方事务的 cursor 上批量 upsert(供 _publish 单事务原子提交)。"""
        if not rows:
            return
        stmt = sql.SQL(
            "INSERT INTO {} (id, embedding, metadata) VALUES (%s, %s::vector, %s) "
            "ON CONFLICT (id) DO UPDATE SET embedding = EXCLUDED.embedding, metadata = EXCLUDED.metadata"
        ).format(sql.Identifier(self.collection))
        cur.executemany(stmt, rows)

    def _normalize_payload(self, p: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(p)
        p.setdefault("created_at", self._now_iso())
        p.setdefault("updated_at", self._now_iso())
        p.setdefault("mention_count", 1)
        p.setdefault("version", 1)
        return p

    def _build_filter(self, filters: Optional[Dict[str, Any]]) -> Tuple[sql.Composed, list]:
        if not filters:
            return sql.SQL(""), []
        clauses: list[sql.Composed] = []
        params: list = []
        for key, value in filters.items():
            if isinstance(value, dict) and "in" in value:
                # {key: {"in": [v1, v2]}} → metadata->>key = ANY(%s)
                in_values = [str(v) for v in value["in"]]
                if not in_values:
                    # IN () 空集:永假
                    clauses.append(sql.SQL("FALSE"))
                    continue
                clauses.append(sql.SQL("metadata->>%s = ANY(%s)"))
                params.extend([key, in_values])
            else:
                clauses.append(sql.SQL("metadata->>%s = %s"))
                params.extend([key, str(value)])
        where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses)
        return where, params

    def search(
        self, vector: List[float], filters: Optional[Dict[str, Any]] = None, limit: int = 10
    ) -> List[Dict[str, Any]]:
        where, params = self._build_filter(filters)
        query = sql.SQL("SELECT id, metadata, embedding <-> %s::vector AS dist FROM {} {} ORDER BY dist LIMIT %s").format(
            sql.Identifier(self.collection), where
        )
        full_params = [vector] + params + [limit]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(query, full_params)
                rows = cur.fetchall()
        return [{"id": r[0], "payload": r[1], "score": float(r[2])} for r in rows]

    def get(self, profile_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("SELECT id, metadata FROM {} WHERE id = %s").format(sql.Identifier(self.collection)),
                    (profile_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return {"id": row[0], "payload": row[1]}

    def delete(self, ids: List[str]) -> None:
        if not ids:
            return
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("DELETE FROM {} WHERE id = ANY(%s)").format(sql.Identifier(self.collection)),
                    (list(ids),),
                )
            conn.commit()

    def delete_by_filters(self, filters: Dict[str, Any]) -> None:
        where, params = self._build_filter(filters)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DELETE FROM {} {}").format(sql.Identifier(self.collection), where), params)
            conn.commit()

    def delete_by_strategy(self, strategy_id: str) -> None:
        self.delete_by_filters({"strategy_id": strategy_id})

    def list(
        self,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 100,
        version_triples: Optional[List[Tuple[str, str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """列出画像(metadata 过滤,非向量检索)。

        version_triples: [(user_id, strategy_id, version), ...] 供 fuzzy 一次性精确取回
            本页各 user 各策略当前版本条目(pgvector JSONB OR 子句,等价 mem0_3 Milvus
            build_user_strategy_version_clause)。非 None 时与 filters 的 WHERE AND 组合。
        """
        where, params = self._build_filter(filters)
        if version_triples:
            triple_clauses = []
            for uid, sid, ver in version_triples:
                triple_clauses.append(
                    sql.SQL("(metadata->>%s = %s AND metadata->>%s = %s AND (metadata->>%s)::int = %s)")
                )
                params.extend(["user_id", uid, "strategy_id", sid, "version", ver])
            triple_where = sql.SQL("(") + sql.SQL(" OR ").join(triple_clauses) + sql.SQL(")")
            if where == sql.SQL(""):
                where = sql.SQL(" WHERE ") + triple_where
            else:
                where = where + sql.SQL(" AND ") + triple_where
        query = sql.SQL("SELECT id, metadata FROM {} {} ORDER BY (metadata->>'updated_at') DESC LIMIT %s").format(
            sql.Identifier(self.collection), where
        )
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params + [limit])
                rows = cur.fetchall()
        return [{"id": r[0], "payload": r[1]} for r in rows]

    def count(self, filters: Optional[Dict[str, Any]] = None) -> int:
        where, params = self._build_filter(filters)
        query = sql.SQL("SELECT COUNT(*) FROM {} {}").format(sql.Identifier(self.collection), where)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
        return row[0] if row else 0
