"""策略管理路由:三类型 CRUD + 类型字典。"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_runtime
from ..runtime.product import ProductRuntime
from ..strategy import get_strategy_types
from ..strategy.store import STATUS_ACTIVE, STATUS_DISABLED

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/strategies", tags=["strategies"])


class StrategyCreateRequest(BaseModel):
    name: str
    strategy_type: str
    prompt: str
    fields: Optional[list] = None


class StrategyUpdateRequest(BaseModel):
    name: Optional[str] = None
    prompt: Optional[str] = None
    fields: Optional[list] = None


@router.get("/types", summary="List strategy types")
def list_strategy_types():
    return {"results": get_strategy_types()}


@router.post("", summary="Create a strategy")
def create_strategy(req: StrategyCreateRequest, runtime: ProductRuntime = Depends(get_runtime)):
    if req.strategy_type not in ("profile", "fact", "summary", "global"):
        raise HTTPException(status_code=400, detail="Invalid strategy_type")
    # 策略名称/prompt 写入前脱敏(防用户在 prompt 中输入敏感信息)
    from ..sensitive.ingress import filter_model

    req, _ = filter_model(req, ["name", "prompt"], source="strategy_create", scope={}, runtime=runtime)
    return runtime.strategy_store.create_strategy(req.name, req.strategy_type, req.prompt, fields=req.fields)


@router.get("", summary="List strategies")
def list_strategies(
    runtime: ProductRuntime = Depends(get_runtime),
    strategy_type: Optional[str] = None,
    include_deleted: bool = False,
):
    return {"results": runtime.strategy_store.list_strategies(strategy_type=strategy_type, include_deleted=include_deleted)}


@router.get("/{strategy_id}", summary="Get a strategy")
def get_strategy(strategy_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    s = runtime.strategy_store.get_strategy(strategy_id)
    if s is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    return s


@router.put("/{strategy_id}", summary="Update a strategy")
def update_strategy(strategy_id: str, req: StrategyUpdateRequest, runtime: ProductRuntime = Depends(get_runtime)):
    if runtime.strategy_store.get_strategy(strategy_id) is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    # 策略名称/prompt 修改前脱敏
    from ..sensitive.ingress import filter_model

    req, _ = filter_model(req, ["name", "prompt"], source="strategy_update", scope={}, runtime=runtime)
    runtime.strategy_store.update_strategy(strategy_id, name=req.name, prompt=req.prompt, fields=req.fields)
    return runtime.strategy_store.get_strategy(strategy_id)


@router.delete("/{strategy_id}", summary="Delete a strategy (soft)")
def delete_strategy(
    strategy_id: str,
    delete_memories: bool = False,
    runtime: ProductRuntime = Depends(get_runtime),
):
    """删除策略(软删,不可复活)。

    delete_memories=true 时级联清理该 strategy_id 关联的记忆:
      - profile: 清 profile_store 该 strategy_id 记忆 + profile_state 行
      - summary: 清 summary_store 该 strategy_id 记忆
      - fact: 依赖两步抽取的 atomic_store(strategy_id 标签),feat 单步 add 暂无,
        标 TODO 待两步抽取迁移后补
    级联前 begin_delete 已置 status=-1 作 durable fence(review 再 claim 时
    list_active_* 已过滤该策略,不会处理在途)。
    """
    strategy = runtime.strategy_store.get_strategy(strategy_id)
    if strategy is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    strategy_type = strategy["strategy_type"]

    if delete_memories:
        _cascade_delete_memories(runtime, strategy_id, strategy_type)

    runtime.strategy_store.delete_strategy(strategy_id)
    return {"message": "deleted", "id": strategy_id}


def _cascade_delete_memories(runtime: ProductRuntime, strategy_id: str, strategy_type: str) -> dict:
    """级联删除某 strategy_id 关联记忆(同步,按 strategy_type 路由)。

    profile/summary 策略相对独立:删 profile 只清 profile,不碰 summary,反之亦然。
    fact 分支依赖 atomic_store(feat 单步 add 暂无),跳过标 TODO。
    """
    result: dict = {}
    if strategy_type == "profile":
        runtime.profile_store.delete_by_strategy(strategy_id)
        # 清 profile_state 该 strategy_id 行(避免复用读到旧 version/游标)
        delete_state = getattr(runtime.profile_strategy_store, "delete_strategy_state", None)
        if callable(delete_state):
            delete_state(strategy_id)
        result["profile_memories_deleted"] = None
    elif strategy_type == "summary":
        runtime.summary_store.delete_by_strategy(strategy_id)
        result["summary_memories_deleted"] = None
    else:
        # fact/global: 依赖两步抽取的 atomic_store(strategy_id 标签)
        logger.info("[cascade] fact strategy %s cascade skipped (atomic_store pending two-step extraction)", strategy_id)
        result["fact_cascade"] = "pending two-step extraction migration"
    return result


@router.post("/{strategy_id}/enable", summary="Enable a strategy")
def enable_strategy(strategy_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    if runtime.strategy_store.get_strategy(strategy_id) is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    runtime.strategy_store.set_strategy_status(strategy_id, STATUS_ACTIVE)
    return runtime.strategy_store.get_strategy(strategy_id)


@router.post("/{strategy_id}/disable", summary="Disable a strategy")
def disable_strategy(strategy_id: str, runtime: ProductRuntime = Depends(get_runtime)):
    if runtime.strategy_store.get_strategy(strategy_id) is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    runtime.strategy_store.set_strategy_status(strategy_id, STATUS_DISABLED)
    return runtime.strategy_store.get_strategy(strategy_id)
