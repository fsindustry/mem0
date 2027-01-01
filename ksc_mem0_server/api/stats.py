"""统计概览端点:按 user_id 聚合三类记忆(fact/profile/summary)计数与时间区间。

迁移自 mem0_3 api/main.py _build_stats_overview,适配 PG pgvector:
- mem0_3 用 Milvus get_all_stats;feat 用 SQL 聚合(metadata->>'user_id' GROUP BY)
- StatsCache async 合并并发刷新(纯 Python,直接复制)
- per-product:Depends(get_runtime),查 runtime.pool 的 pgvector 表
"""

from datetime import datetime, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Depends

from ..auth import get_runtime as require_product_auth
from ..extensions.stats_cache import StatsCache
from ..runtime.product import ProductRuntime

router = APIRouter(prefix="/v1/stats", tags=["stats"])

_stats_cache = StatsCache(ttl_seconds=60)


def _pgvector_user_stats(pool, table: str) -> List[Dict[str, Any]]:
    """查 pgvector 表按 user_id 聚合:count + min/max created_at。"""
    from psycopg import sql

    query = sql.SQL(
        "SELECT payload->>'user_id' AS uid, count(*) AS cnt, "
        "min(payload->>'created_at') AS first_at, max(payload->>'updated_at') AS last_at "
        "FROM {table} WHERE payload->>'user_id' IS NOT NULL AND payload->>'user_id' != '' "
        "GROUP BY payload->>'user_id'"
    ).format(table=sql.Identifier(table))
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query)
            rows = cur.fetchall()
    return [
        {"user_id": r[0], "memory_count": int(r[1]), "first_memory_at": r[2], "last_memory_at": r[3]}
        for r in rows
        if r[0]
    ]


def _all_user_stats(pool) -> Dict[str, List[Dict[str, Any]]]:
    """单连接 UNION ALL 一次查 fact/profile/summary 三张表,消除 3 次连接借还 + 快照不一致。

    空库(facts collection 未建)时跳过不存在的表,返回空结果而非报错。
    """
    from psycopg import sql

    def _branch(src, table, json_col):
        return sql.SQL(
            "SELECT {src} AS src, {col}->>'user_id' AS uid, count(*) AS cnt, "
            "min({col}->>'created_at') AS first_at, max({col}->>'updated_at') AS last_at "
            "FROM {table} WHERE {col}->>'user_id' IS NOT NULL AND {col}->>'user_id' != '' "
            "GROUP BY {col}->>'user_id'"
        ).format(src=sql.Literal(src), col=sql.Identifier(json_col), table=sql.Identifier(table))

    from ..config import get_settings

    s = get_settings()
    # 仅查实际存在的 collection 表(facts collection 在首次 add 时才建)。
    # fact 表(mem0)的 JSONB 列名是 payload;profile/summary 表的 JSONB 列名是 metadata。
    candidates = [
        ("fact", s.collection_facts, "payload"),
        ("profile", s.collection_profile, "metadata"),
        ("summary", s.collection_summary, "metadata"),
    ]
    result = {"fact": [], "profile": [], "summary": []}
    with pool.connection() as conn:
        with conn.cursor() as cur:
            existing = []
            for src, table, json_col in candidates:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is not None:
                    existing.append(_branch(src, table, json_col))
            if not existing:
                return result
            query = sql.SQL(" UNION ALL ").join(existing)
            cur.execute(query)
            rows = cur.fetchall()
    for r in rows:
        src, uid, cnt, first_at, last_at = r
        if uid:
            result[src].append({
                "user_id": uid, "memory_count": int(cnt),
                "first_memory_at": first_at, "last_memory_at": last_at,
            })
    return result


def _build_stats_overview(runtime: ProductRuntime) -> dict:
    """在线程池内完成同步查询、合并。返回 dict(FastAPI 序列化)。"""
    try:
        all_stats = _all_user_stats(runtime.pool)
        fact_stats = all_stats["fact"]
        profile_stats = all_stats["profile"]
        summary_stats = all_stats["summary"]

        merged: Dict[str, Dict[str, Any]] = {}

        def _merge(store_stats, count_key):
            for item in store_stats:
                uid = item["user_id"]
                entry = merged.get(uid)
                if entry is None:
                    entry = {
                        "user_id": uid,
                        "fact_memory_count": 0,
                        "profile_memory_count": 0,
                        "summary_memory_count": 0,
                        "first_memory_at": item.get("first_memory_at"),
                        "last_memory_at": item.get("last_memory_at"),
                    }
                    merged[uid] = entry
                entry[count_key] = item["memory_count"]
                for field, val in (("first_memory_at", item.get("first_memory_at")),
                                   ("last_memory_at", item.get("last_memory_at"))):
                    if val:
                        if entry[field] is None or (field == "first_memory_at" and val < entry[field]) or (
                            field == "last_memory_at" and val > entry[field]
                        ):
                            entry[field] = val

        _merge(fact_stats, "fact_memory_count")
        _merge(profile_stats, "profile_memory_count")
        _merge(summary_stats, "summary_memory_count")

        users = [
            {
                "user_id": e["user_id"],
                "memory_count": e["fact_memory_count"] + e["profile_memory_count"] + e["summary_memory_count"],
                "fact_memory_count": e["fact_memory_count"],
                "profile_memory_count": e["profile_memory_count"],
                "summary_memory_count": e["summary_memory_count"],
                "first_memory_at": e["first_memory_at"],
                "last_memory_at": e["last_memory_at"],
            }
            for e in merged.values()
        ]
        users.sort(key=lambda u: u["memory_count"], reverse=True)
        return {
            "total_users": len(users),
            "total_memories": sum(u["memory_count"] for u in users),
            "users": users,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


@router.get("", summary="Get statistics overview")
async def stats_overview(runtime: ProductRuntime = Depends(require_product_auth)):
    """按 user_id 聚合三类记忆计数与时间区间,StatsCache 60s TTL 合并并发刷新。"""
    return await _stats_cache.get_or_refresh(lambda: _build_stats_overview(runtime))
