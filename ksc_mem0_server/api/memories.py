"""事实记忆路由:对齐 mem0 Memory 公共 API(add/search/get/get_all/update/delete/delete_all/history)。

注意 v2.2.1 语义:
  - add / delete_all 的 user_id/agent_id/run_id 是顶层参数;
  - search / get_all 用 filters dict 承载 user_id/agent_id/run_id + 元数据过滤,用 top_k(非 limit)。
API 层接受顶层 user_id/agent_id/run_id(对调用方友好),内部组装为 filters。
"""

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from ..auth import get_runtime
from ..runtime.product import ProductRuntime

router = APIRouter(tags=["memories"])


class MessageIn(BaseModel):
    role: str
    content: str
    name: Optional[str] = None


class AddRequest(BaseModel):
    messages: list[MessageIn] | str
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    run_id: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None
    infer: bool = True
    memory_type: Optional[str] = None
    prompt: Optional[str] = None
    # 单次提取指令别名(对齐 V3 custom_instructions 契约),未传沿用全局策略。
    custom_instructions: Optional[str] = None


class SearchRequest(BaseModel):
    query: str
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    run_id: Optional[str] = None
    top_k: int = 20
    filters: Optional[dict[str, Any]] = None


class UpdateRequest(BaseModel):
    data: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None


def _scope_filters(
    user_id: Optional[str],
    agent_id: Optional[str],
    run_id: Optional[str],
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """把顶层 user_id/agent_id/run_id 合并进 filters dict(mem0 v2.2.1 语义)。"""
    filters: dict[str, Any] = {}
    if user_id is not None:
        filters["user_id"] = user_id
    if agent_id is not None:
        filters["agent_id"] = agent_id
    if run_id is not None:
        filters["run_id"] = run_id
    if extra:
        filters.update(extra)
    return filters


def _messages_payload(messages: list[MessageIn] | str) -> list[dict[str, Any]] | str:
    if isinstance(messages, str):
        return messages
    return [m.model_dump(exclude_none=True) for m in messages]


@router.post("/memories", summary="Add memories")
def add_memories(req: AddRequest, runtime: ProductRuntime = Depends(get_runtime)):
    messages = _messages_payload(req.messages)
    # sanitizer 对 "messages" key 逐条取 content 脱敏;字符串归一化为单条 message
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    fields = {"messages": messages}
    if req.metadata:
        fields["metadata"] = req.metadata
    scope = {"user_id": req.user_id, "agent_id": req.agent_id, "run_id": req.run_id}
    prepared = runtime.sensitive.prepare_fields(fields, source="v1", scope=scope)
    result = runtime.facts.add(
        prepared.fields["messages"],
        user_id=req.user_id,
        agent_id=req.agent_id,
        run_id=req.run_id,
        metadata=prepared.fields.get("metadata"),
        infer=req.infer,
        memory_type=req.memory_type,
        prompt=req.prompt or req.custom_instructions or runtime.get_fact_prompt(),
    )
    # 审计关联:把产出的 episode/fact ID 关联到脱敏记录(sync 路径覆盖全部产出)
    if prepared.observer is not None:
        kind = "episode" if getattr(runtime.facts, "_atomic_fact_enabled", False) and req.infer else "raw"
        prepared.observer.result(result, kind)
    # 持久化原始(脱敏后)请求供会话回溯(sessions API)
    try:
        runtime.input_operations.admit(
            "add",
            [],
            {"messages": prepared.fields["messages"], "metadata": prepared.fields.get("metadata")},
            user_id=req.user_id,
            run_id=req.run_id,
            agent_id=req.agent_id,
        )
    except Exception:
        pass  # 会话回溯是 best-effort,不影响 add 主流程
    return result


@router.post("/search", summary="Search memories")
def search_memories(req: SearchRequest, runtime: ProductRuntime = Depends(get_runtime)):
    from .request import prepare_search_query

    query = prepare_search_query(req.query)
    filters = _scope_filters(req.user_id, req.agent_id, req.run_id, req.filters)
    return runtime.facts.search(query, top_k=req.top_k, filters=filters)


@router.get("/memories", summary="List memories")
def list_memories(
    runtime: ProductRuntime = Depends(get_runtime),
    user_id: Optional[str] = Query(None),
    agent_id: Optional[str] = Query(None),
    run_id: Optional[str] = Query(None),
    top_k: int = Query(20),
    page: Optional[int] = Query(None, ge=1, description="1-based page number; enables DRF pagination when set"),
    page_size: Optional[int] = Query(None, ge=1, le=10000, description="Page size for paginated listing"),
    start_time: Optional[str] = Query(None, description="开始时间(ISO,精确到秒),按 created_at 字符串范围筛选"),
    end_time: Optional[str] = Query(None, description="结束时间(ISO,精确到秒),按 created_at 字符串范围筛选"),
):
    filters = _scope_filters(user_id, agent_id, run_id)
    # 时间范围:created_at 是 ISO 字符串,字典序与时间序一致,用字符串范围操作符。
    if start_time or end_time:
        rng: dict = {}
        if start_time:
            rng["gte_str"] = start_time
        if end_time:
            rng["lte_str"] = end_time
        filters["created_at"] = rng
    # 分页模式:按 created_at 倒序分页(DRF 风格 count/next/previous/results)。
    # 对齐 v2.4 356a80ec:仅直接限定单个 user_id 等值时走倒序分页。
    if page is not None or page_size is not None:
        return _list_memories_paginated(runtime, filters, page or 1, page_size or top_k)
    return runtime.facts.get_all(top_k=top_k, filters=filters)


def _list_memories_paginated(runtime: ProductRuntime, filters: dict, page: int, page_size: int) -> dict:
    """单用户 Episode 按 created_at、id 倒序分页(DRF 风格)。"""
    from urllib.parse import urlencode

    store = runtime.facts.vector_store
    offset = (page - 1) * page_size
    # 单用户等值查询或带时间范围筛选时按 created_at 倒序(episode 列表 newest-first);否则不强制排序。
    single_user = isinstance(filters.get("user_id"), str) and filters["user_id"].strip() not in ("", "*")
    has_time_range = isinstance(filters.get("created_at"), dict)
    order_by = "created_at" if (single_user or has_time_range) else None
    raw = store.list(filters=filters, top_k=page_size, offset=offset, order_by=order_by)
    rows = raw[0] if raw and isinstance(raw[0], list) else (raw or [])
    total = store.count(filters=filters)

    promoted = ("user_id", "agent_id", "run_id", "actor_id", "role", "attributed_to", "expiration_date")
    strategy_fields = ("strategy_id", "strategy_type", "strategy_name")
    core = {"data", "hash", "created_at", "updated_at", "id", "text_lemmatized", "attributed_to", *promoted, *strategy_fields}
    results = []
    for mem in rows:
        payload = mem.payload or {}
        item = {
            "id": str(mem.id),
            "memory": payload.get("data", ""),
            "hash": payload.get("hash"),
            "created_at": payload.get("created_at"),
            "updated_at": payload.get("updated_at"),
        }
        for key in promoted:
            if key in payload:
                item[key] = payload[key]
        # 策略字段提升为顶层(列表展示用),未命中则补默认值。
        for key in strategy_fields:
            item[key] = payload.get(key, "")
        additional = {k: v for k, v in payload.items() if k not in core}
        if additional:
            item["metadata"] = additional
        results.append(item)

    last_page = max(1, (total + page_size - 1) // page_size)
    base = "/memories?"
    next_url = base + urlencode({"page": page + 1, "page_size": page_size}) if page < last_page else None
    previous_url = base + urlencode({"page": page - 1, "page_size": page_size}) if page > 1 else None
    return {"count": total, "next": next_url, "previous": previous_url, "results": results}


@router.get("/memories/{memory_id}", summary="Get a memory")
def get_memory(memory_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    existing, mtype = _resolve_memory(runtime, memory_id)
    if existing is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Memory not found")
    # 标注记忆类型(fact/profile/summary),供前端详情页区分展示。
    if isinstance(existing, dict):
        existing = {**existing, "memory_type": mtype}
        # profile/summary store.get 返回 {id, payload};规范化出 memory 字段对齐 fact 结构。
        if mtype in ("profile", "summary") and "payload" in existing and "memory" not in existing:
            payload = existing.get("payload") or {}
            existing["memory"] = payload.get("data") or payload.get("text") or ""
            for k in ("user_id", "agent_id", "run_id", "created_at", "updated_at", "strategy_id", "strategy_type", "strategy_name", "category", "section"):
                if k in payload and k not in existing:
                    existing[k] = payload[k]
            existing["metadata"] = payload
    return existing


@router.put("/memories/{memory_id}", summary="Update a memory")
def update_memory(memory_id: str, req: UpdateRequest, runtime: ProductRuntime = Depends(get_runtime)):
    # 跨 fact/profile/summary 查找:fact 走 SDK update;profile/summary 走原 upsert(重 embed)。
    existing, mtype = _resolve_memory(runtime, memory_id)
    if existing is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Memory not found")

    fields = {k: v for k, v in {"text": req.data, "metadata": req.metadata}.items() if v is not None}
    if fields:
        prepared = runtime.sensitive.prepare_fields(fields, source="update")
    else:
        prepared = None

    if mtype in ("profile", "summary"):
        return _update_profile_summary(runtime, memory_id, existing, mtype, req, prepared)

    return runtime.facts.update(
        memory_id,
        data=prepared.fields.get("text") if prepared else req.data,
        metadata=prepared.fields.get("metadata") if prepared else req.metadata,
    )


def _resolve_memory(runtime: ProductRuntime, memory_id: str):
    """跨 fact(episode+atomic)/profile/summary 按 id 查找,返回 (existing, mtype) 或 (None, None)。

    fact 复用 facts.get(内部跨 episode+atomic);profile/summary 各查各自 store。
    fact 表 id 为 uuid,profile/summary id 为 varchar;非 uuid 的 id 查 fact 会触发
    PG 类型转换错误,此处容错跳过,继续查 profile/summary。
    """
    try:
        fact_mem = runtime.facts.get(memory_id)
    except Exception:
        fact_mem = None
    if fact_mem is not None:
        return fact_mem, "fact"
    for store_attr, mtype in (("profile_store", "profile"), ("summary_store", "summary")):
        store = getattr(runtime, store_attr, None)
        if store is None:
            continue
        item = store.get(memory_id)
        if item is not None:
            return item, mtype
    return None, None


def _update_profile_summary(runtime: ProductRuntime, memory_id, existing, mtype, req, prepared):
    """profile/summary 原地 upsert(重 embed),不走 COW 重发布。

    feat 的 publish 不做整 snapshot 替换(旧条目残留),单条原 upsert 不破坏其他条目。
    """
    from datetime import datetime, timezone

    payload = dict(existing.get("payload") or existing or {})
    new_text = prepared.fields.get("text") if prepared else req.data
    if new_text is not None:
        payload["data"] = new_text
        payload["text"] = new_text
    if prepared and prepared.fields.get("metadata"):
        payload.update(prepared.fields["metadata"])
    elif req.metadata:
        payload.update(req.metadata)
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()

    store = runtime.profile_store if mtype == "profile" else runtime.summary_store
    vector = runtime.facts.embedding_model.embed(payload["data"], "update")
    store.upsert([memory_id], [vector], [payload])
    return {"message": f"{mtype} memory updated", "id": memory_id}


@router.delete("/memories/{memory_id}", summary="Delete a memory")
def delete_memory(memory_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    # 跨 fact/profile/summary 删除:fact 走 SDK delete;profile/summary 走 store.delete。
    existing, mtype = _resolve_memory(runtime, memory_id)
    if existing is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Memory not found")
    if mtype in ("profile", "summary"):
        store = runtime.profile_store if mtype == "profile" else runtime.summary_store
        store.delete([memory_id])
        return {"message": f"{mtype} memory deleted", "id": memory_id}
    return runtime.facts.delete(memory_id)


@router.delete("/memories", summary="Delete all memories in scope")
def delete_all_memories(
    runtime: ProductRuntime = Depends(get_runtime),
    user_id: Optional[str] = Query(None),
    agent_id: Optional[str] = Query(None),
    run_id: Optional[str] = Query(None),
):
    return runtime.facts.delete_all(user_id=user_id, agent_id=agent_id, run_id=run_id)


@router.get("/memories/{memory_id}/history", summary="Memory change history")
def memory_history(memory_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    return {"results": runtime.facts.history(memory_id)}
