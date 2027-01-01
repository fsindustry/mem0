"""画像记忆路由:检索画像 + 手动触发画像生成。"""

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from ..auth import get_runtime
from ..runtime.product import ProductRuntime

router = APIRouter(prefix="/v1/profile", tags=["profile"])


class ProfileSearchRequest(BaseModel):
    query: str
    user_id: str
    strategy_id: Optional[str] = None
    top_k: int = 10


class ProfileTriggerRequest(BaseModel):
    user_id: str
    strategy_id: str = "default"
    inputs: list[dict[str, Any]]


@router.post("/search", summary="Search profile memories")
def search_profile(req: ProfileSearchRequest, runtime: ProductRuntime = Depends(get_runtime)):
    vector = runtime.facts.embedding_model.embed(req.query, "add")
    filters: dict[str, Any] = {"user_id": req.user_id}
    if req.strategy_id:
        filters["strategy_id"] = req.strategy_id
    results = runtime.profile_store.search(vector, filters=filters, limit=req.top_k)
    return {"results": [{"id": r["id"], "memory": r["payload"].get("data", ""), "score": r["score"], "metadata": r["payload"]} for r in results]}


@router.get("", summary="List profile memories")
def list_profile(
    runtime: ProductRuntime = Depends(get_runtime),
    user_id: str = Query(..., description="用户 ID;fuzzy=false 精确匹配,fuzzy=true 时 contains 子串匹配"),
    strategy_id: Optional[str] = Query(None, description="限定画像策略 ID;缺省返回所有策略最新版本画像"),
    category: Optional[str] = Query(None),
    top_k: int = Query(100),
    fuzzy: bool = Query(False, description="true=按 user_id 子串模糊匹配多用户并聚合"),
    page: int = Query(1, ge=1, le=65535, description="页码(仅 fuzzy=true 生效)"),
    page_size: int = Query(20, ge=1, le=200, description="每页 user 数(仅 fuzzy=true 生效)"),
    summary_only: bool = Query(False, description="fuzzy=true 时,true=仅返回匹配 user_id 列表(不查画像)"),
    brief: bool = Query(False, description="fuzzy=true 时,true=简化每条画像为 {id,memory,category,updated_at}"),
):
    if fuzzy:
        return _list_profile_fuzzy(runtime, user_id, strategy_id, category, page, page_size, summary_only, brief)
    filters: dict[str, Any] = {"user_id": user_id}
    if strategy_id:
        filters["strategy_id"] = strategy_id
    if category:
        filters["category"] = category
    items = runtime.profile_store.list(filters=filters, limit=top_k)
    return {"results": [{"id": i["id"], "memory": i["payload"].get("data", ""), "metadata": i["payload"]} for i in items]}


def _list_profile_fuzzy(runtime, user_id, strategy_id, category, page, page_size, summary_only, brief):
    """fuzzy=true:user_id contains 模糊匹配多用户,按 (user_id, strategy_id) 聚合返回。"""
    offset = (page - 1) * page_size
    matched = runtime.profile_strategy_store.find_user_ids(
        user_id, page_size, offset, strategy_id=strategy_id,
    )
    if matched is None:
        raise HTTPException(status_code=503, detail="profile user_id enumeration failed")
    total, triples = matched  # [(user_id, strategy_id, version), ...]
    pairs = [(uid, sid) for uid, sid, _ver in triples]
    results = [{"user_id": uid, "strategy_id": sid} for uid, sid in pairs]
    if summary_only or not pairs:
        return {"total": total, "page": page, "page_size": page_size, "results": results}

    # pgvector JSONB OR 子句一次性精确命中本页各 user 各策略当前版本条目
    user_ids = list({uid for uid, _ in pairs})
    store_filters: dict[str, Any] = {"user_id": {"in": user_ids}}
    if category:
        store_filters["category"] = category
    items = runtime.profile_store.list(filters=store_filters, limit=1000, version_triples=triples)
    if brief:
        memories = [
            {
                "user_id": i["payload"].get("user_id"),
                "strategy_id": i["payload"].get("strategy_id"),
                "id": i["id"],
                "memory": i["payload"].get("data", ""),
                "category": i["payload"].get("category"),
                "updated_at": i["payload"].get("updated_at"),
            }
            for i in items
        ]
    else:
        memories = [
            {
                "user_id": i["payload"].get("user_id"),
                "strategy_id": i["payload"].get("strategy_id"),
                "id": i["id"],
                "memory": i["payload"].get("data", ""),
                "metadata": i["payload"],
            }
            for i in items
        ]
    return {"total": total, "page": page, "page_size": page_size, "results": results, "memories": memories}


@router.get("/users", summary="List distinct user_ids that have profile memories")
def list_profile_users(runtime: ProductRuntime = Depends(get_runtime)):
    """枚举有画像记忆的 distinct user_id(按 user_id 粒度列表展示用)。"""
    from psycopg import sql

    store = runtime.profile_store
    with store.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "SELECT metadata->>'user_id' AS uid, count(*) AS cnt, "
                    "max(metadata->>'updated_at') AS last_at "
                    "FROM {tbl} WHERE metadata->>'user_id' IS NOT NULL AND metadata->>'user_id' != '' "
                    "GROUP BY metadata->>'user_id' ORDER BY last_at DESC"
                ).format(tbl=sql.Identifier(store.collection))
            )
            rows = cur.fetchall()
    return {
        "results": [
            {"user_id": r[0], "profile_count": int(r[1]), "last_updated_at": r[2]}
            for r in rows
            if r[0]
        ]
    }


@router.post("/trigger", summary="Manually trigger profile generation")
def trigger_profile(req: ProfileTriggerRequest, runtime: ProductRuntime = Depends(get_runtime)):
    event_id = runtime.trigger_profile(req.user_id, req.strategy_id, req.inputs)
    return {"event_id": event_id}
