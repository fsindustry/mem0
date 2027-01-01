"""摘要记忆路由:检索摘要 + 手动触发摘要生成。"""

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from ..auth import get_runtime
from ..runtime.product import ProductRuntime

router = APIRouter(prefix="/v1/summary", tags=["summary"])


class SummarySearchRequest(BaseModel):
    query: str
    user_id: str
    run_id: Optional[str] = None
    top_k: int = 10


class SummaryTriggerRequest(BaseModel):
    user_id: str
    run_id: str
    inputs: list[dict[str, Any]]


@router.post("/search", summary="Search summary memories")
def search_summary(req: SummarySearchRequest, runtime: ProductRuntime = Depends(get_runtime)):
    vector = runtime.facts.embedding_model.embed(req.query, "add")
    filters: dict[str, Any] = {"user_id": req.user_id}
    if req.run_id:
        filters["run_id"] = req.run_id
    results = runtime.summary_store.search(vector, filters=filters, limit=req.top_k)
    return {"results": [{"id": r["id"], "memory": r["payload"].get("data", ""), "section": r["payload"].get("section", ""), "score": r["score"], "metadata": r["payload"]} for r in results]}


@router.get("", summary="List summary memories")
def list_summary(
    runtime: ProductRuntime = Depends(get_runtime),
    user_id: str = Query(...),
    run_id: Optional[str] = Query(None),
    top_k: int = Query(100),
):
    filters: dict[str, Any] = {"user_id": user_id}
    if run_id:
        filters["run_id"] = run_id
    items = runtime.summary_store.list(filters=filters, limit=top_k)
    return {"results": [{"id": i["id"], "memory": i["payload"].get("data", ""), "section": i["payload"].get("section", ""), "metadata": i["payload"]} for i in items]}


@router.get("/sessions", summary="List distinct (user_id, run_id) sessions that have summary memories")
def list_summary_sessions(runtime: ProductRuntime = Depends(get_runtime)):
    """枚举有摘要记忆的 distinct (user_id, run_id) 会话(按 session 粒度列表展示用)。"""
    from psycopg import sql

    store = runtime.summary_store
    with store.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "SELECT metadata->>'user_id' AS uid, metadata->>'run_id' AS rid, "
                    "count(*) AS cnt, max(metadata->>'updated_at') AS last_at "
                    "FROM {tbl} WHERE metadata->>'user_id' IS NOT NULL AND metadata->>'user_id' != '' "
                    "AND metadata->>'run_id' IS NOT NULL AND metadata->>'run_id' != '' "
                    "GROUP BY metadata->>'user_id', metadata->>'run_id' ORDER BY last_at DESC"
                ).format(tbl=sql.Identifier(store.collection))
            )
            rows = cur.fetchall()
    return {
        "results": [
            {"user_id": r[0], "run_id": r[1], "summary_count": int(r[2]), "last_updated_at": r[3]}
            for r in rows
            if r[0] and r[1]
        ]
    }


@router.post("/trigger", summary="Manually trigger summary generation")
def trigger_summary(req: SummaryTriggerRequest, runtime: ProductRuntime = Depends(get_runtime)):
    event_id = runtime.trigger_summary(req.user_id, req.run_id, req.inputs)
    return {"event_id": event_id}
