"""会话列表 REST API 路由(适配 feat per-product PG 架构)。

复用 input_operations 表作为会话源:每条持久化 ADD 对应一次会话,
operation_id 即会话 id。三个接口读会话列表、原始消息、关联记忆。

适配点:
  - _get_input_operations 改 runtime.input_operations(per-product,非全局 MEMORY_MANAGER)
  - auth 改 feat get_runtime Depends(非 v2.4 AuthContext)
  - get_memory_instance 改 runtime.facts
  - vector_store.list_paginated/count → pgvector list + 内存分页(低频管理操作可接受)
  - atomic_store.list → pgvector list
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import get_runtime
from ..runtime.product import ProductRuntime

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/sessions", tags=["Sessions"])

MAX_TIME_RANGE_DAYS = 30


def _parse_session_time_range(starttime: str | None, endtime: str | None):
    """校验会话时间范围:UTC ISO 8601,须成对提供,跨度 ≤ 30 天。"""
    if (starttime is None) != (endtime is None):
        raise HTTPException(status_code=422, detail="starttime and endtime must be provided together")
    if starttime is None:
        return None, None
    parsed = []
    for label, value in (("starttime", starttime), ("endtime", endtime)):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422, detail=f"invalid {label}, expect UTC ISO 8601") from None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        parsed.append(dt.astimezone(timezone.utc).replace(tzinfo=None))
    start, end = parsed
    if start > end:
        raise HTTPException(status_code=422, detail="starttime must not be later than endtime")
    if end - start > timedelta(days=MAX_TIME_RANGE_DAYS):
        raise HTTPException(status_code=400, detail=f"time range exceeds {MAX_TIME_RANGE_DAYS} days")
    return start, end


_MEMORY_INTERNAL_KEYS = {
    "data", "hash", "id", "text_lemmatized", "attributed_to", "sensitive_record_id",
    "user_id", "agent_id", "run_id", "actor_id", "role", "data_id", "episode_id", "memory_type",
}


def _format_session_memory_item(mem):
    """单条记忆(episode 或 fact)格式化为 MemoryItem。"""
    payload = mem.payload if hasattr(mem, "payload") else mem
    if not isinstance(payload, dict):
        payload = {}
    item = {
        "id": mem.id if hasattr(mem, "id") else payload.get("id", ""),
        "memory": payload.get("data", ""),
        "memory_type": payload.get("strategy_type", payload.get("memory_type", "")),
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
    }
    additional = {
        k: v for k, v in payload.items()
        if k not in _MEMORY_INTERNAL_KEYS and k not in ("created_at", "updated_at")
    }
    if additional:
        item["metadata"] = additional
    return {k: v for k, v in item.items() if v is not None}


def _collect_session_memories(memory, operation_id, *, page, page_size, update_target=None):
    """ADD 按来源分页,UPDATE 按目标主键取当前版本。pgvector list + 内存分页。"""
    if update_target:
        episode = memory.vector_store.get(vector_id=update_target)
        total = int(episode is not None)
        page_episodes = [episode] if episode is not None and page == 1 else []
    else:
        # pgvector 无 list_paginated/count,用 list 取该 data_id 全部 episode 后内存分页
        all_episodes = memory.vector_store.list(filters={"data_id": operation_id}, top_k=10000) or []
        total = len(all_episodes)
        offset = (page - 1) * page_size
        page_episodes = all_episodes[offset : offset + page_size]
    episode_ids = [ep.id for ep in page_episodes if hasattr(ep, "id") and ep.id]
    facts_by_episode = {ep_id: [] for ep_id in episode_ids}
    if episode_ids:
        # atomic_store 也是 PGVector,list 按 episode_id 过滤
        for ep_id in episode_ids:
            facts = memory.atomic_store.list(filters={"episode_id": ep_id}, top_k=10000) or []
            facts_by_episode[ep_id] = [_format_session_memory_item(f) for f in facts]
    results = []
    for ep in page_episodes:
        item = _format_session_memory_item(ep)
        ep_id = ep.id if hasattr(ep, "id") else None
        item["facts"] = facts_by_episode.get(ep_id, [])
        results.append(item)
    return total, results


@router.get("/", summary="List sessions")
def list_sessions(
    runtime: ProductRuntime = Depends(get_runtime),
    user_id: str | None = Query(None, description="精确匹配用户 ID"),
    run_id: str | None = Query(None, description="精确匹配 Run ID"),
    id: str | None = Query(None, description="精确匹配原 ADD 的 operation_id"),
    text: str | None = Query(None, description="原消息正文的字面子串"),
    starttime: str | None = Query(None, description="创建时间起点(含),UTC ISO 8601,须与 endtime 同时提供"),
    endtime: str | None = Query(None, description="创建时间终点(不含),UTC ISO 8601,须与 starttime 同时提供"),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
):
    """列出会话,按 created_at、id 倒序返回。"""
    logger.info(
        "[list_sessions] user_id=%r run_id=%r id=%r has_text=%s page=%d page_size=%d",
        user_id, run_id, id, bool(text), page, page_size,
    )
    operations = runtime.input_operations
    start, end = _parse_session_time_range(starttime, endtime)
    if text and not (user_id or run_id or id or start):
        raise HTTPException(status_code=400, detail="text filter requires user_id, run_id, id, or a time range")
    return operations.list_sessions(
        user_id=user_id, run_id=run_id, operation_id=id, text=text,
        start_time=start, end_time=end, page=page, page_size=page_size,
    )


@router.get("/{data_id}/messages/", summary="Get session messages")
def get_session_messages(
    data_id: str,
    runtime: ProductRuntime = Depends(get_runtime),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
):
    """分页读取原始消息。成功的 UPDATE 可通过目标 Episode 回查原 ADD,保持原数组顺序。"""
    logger.info("[get_session_messages] data_id=%r page=%d page_size=%d", data_id, page, page_size)
    operations = runtime.input_operations
    result = operations.get_session_messages(data_id, page=page, page_size=page_size)
    if result is None:
        raise HTTPException(status_code=404, detail="Session not found or not visible")
    return result


@router.get("/{data_id}/memories/", summary="Get session memories")
def get_session_memories(
    data_id: str,
    runtime: ProductRuntime = Depends(get_runtime),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
):
    """分页读取会话当前可见的关联记忆(Episode 的当前可见版本及归属 Fact)。"""
    logger.info("[get_session_memories] data_id=%r page=%d page_size=%d", data_id, page, page_size)
    operations = runtime.input_operations
    target = operations.get_session_target(data_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Session not found or not visible")
    status, update_target = target
    if status != "SUCCEEDED":
        raise HTTPException(status_code=409, detail="Session input has not succeeded")
    memory = runtime.facts
    total, results = _collect_session_memories(
        memory, data_id, page=page, page_size=page_size, update_target=update_target
    )
    offset = (page - 1) * page_size
    next_url = (
        f"/v1/sessions/{data_id}/memories/?page={page + 1}&page_size={page_size}"
        if offset + page_size < total
        else None
    )
    previous_url = f"/v1/sessions/{data_id}/memories/?page={page - 1}&page_size={page_size}" if page > 1 else None
    return {"count": total, "next": next_url, "previous": previous_url, "results": results}
