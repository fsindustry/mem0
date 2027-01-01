"""系统参数热修改端点:GET /v1/config 列出参数,PUT /v1/config/{key} 修改单个参数。

鉴权复用 get_runtime(Per-product ProductRuntime),参数隔离在 product 级别。
只读启动参数来自 Settings(全局单例,source="env",不可改);可热改参数来自
facts.config 当前值 + params_cache 持久化状态(source=api/database)。
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ..auth import get_runtime
from ..config import get_settings
from ..runtime.params import PARAM_BY_KEY, PARAM_SPECS, set_param

router = APIRouter(prefix="/v1/config", tags=["config"])


class ConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: object  # bool | float | str,服务端按 spec.type 强制转换


# 只读 Settings 分组定义(展示用): (group, [(attr, label, type), ...])
_READONLY_GROUPS = [
    ("postgres", [
        ("pg_host", "PostgreSQL 主机", "str"),
        ("pg_port", "PostgreSQL 端口", "int"),
        ("pg_user", "PostgreSQL 用户", "str"),
        ("app_db_name", "应用库名", "str"),
        ("product_db_prefix", "Product 库前缀", "str"),
        ("maintenance_db", "维护库", "str"),
        ("pool_minconn", "连接池最小连接", "int"),
        ("pool_maxconn", "连接池最大连接", "int"),
    ]),
    ("llm", [
        ("llm_provider", "LLM provider", "str"),
        ("llm_model", "LLM 模型", "str"),
        ("llm_temperature", "LLM temperature", "float"),
        ("embedder_provider", "Embedder provider", "str"),
        ("embedder_model", "Embedder 模型", "str"),
        ("embedding_dims", "Embedding 维度", "int"),
    ]),
    ("collections", [
        ("collection_facts", "事实记忆 collection", "str"),
        ("collection_profile", "画像 collection", "str"),
        ("collection_summary", "摘要 collection", "str"),
        ("collection_membox", "MemBox collection", "str"),
        ("collection_memscene", "MemScene collection", "str"),
        ("collection_shared", "共享记忆 collection", "str"),
    ]),
    ("service", [
        ("host", "监听地址", "str"),
        ("port", "监听端口", "int"),
        ("dashboard_enabled", "Dashboard 开关", "bool"),
        ("auth_disabled", "鉴权禁用(开发)", "bool"),
    ]),
]


def _readonly_param(name, label, type_, group):
    s = get_settings()
    return {
        "key": name,
        "label": label,
        "value": getattr(s, name, None),
        "type": type_,
        "readonly": True,
        "source": "env",
        "group": group,
        "description": "",
        "overridden": False,
        "default": getattr(s, name, None),
    }


def _mutable_param(spec, runtime):
    """构造可热改参数的展示 dict,读 facts.config 当前值 + 是否被 override。"""
    current = getattr(runtime.facts.config, spec.key, spec.default)
    overridden = False
    revision = None
    source = "config"
    try:
        entry = runtime.params_cache.get(spec.key)
        overridden = entry.value != spec.default
        revision = entry.revision
        source = entry.source
    except Exception:
        pass
    return {
        "key": spec.key,
        "label": spec.label,
        "value": current,
        "type": spec.type,
        "readonly": False,
        "source": source,
        "group": spec.group,
        "description": spec.description,
        "overridden": overridden,
        "revision": revision,
        "default": spec.default,
    }


def _build_config_view(runtime) -> dict:
    """组装分组结构:只读组 + 可热改组。"""
    groups = []
    # 只读组
    for group_name, fields in _READONLY_GROUPS:
        items = [_readonly_param(name, label, type_, group_name) for name, label, type_ in fields]
        groups.append({"name": group_name, "readonly": True, "params": items})
    # 可热改组:按 spec.group 聚合
    mutable_by_group: dict[str, list] = {}
    for spec in PARAM_SPECS:
        mutable_by_group.setdefault(spec.group, []).append(_mutable_param(spec, runtime))
    for group_name, params in mutable_by_group.items():
        groups.append({"name": group_name, "readonly": False, "params": params})
    return {"product_id": runtime.product_id, "groups": groups}


@router.get("", summary="List all system parameters")
async def list_config(runtime=Depends(get_runtime)):
    """列出当前 product 的所有系统参数,分组展示(只读启动参数 + 可热改参数)。"""
    return await asyncio.to_thread(_build_config_view, runtime)


@router.put("/{key}", summary="Update a hot-modifiable parameter")
async def update_config(key: str, body: ConfigUpdateRequest, runtime=Depends(get_runtime)):
    """修改单个可热改参数:即时 setattr 生效 + 持久化到 mem0_config 表(跨 worker 热重载)。"""
    if key not in PARAM_BY_KEY:
        raise HTTPException(status_code=404, detail=f"未知参数: {key}")

    def _apply():
        try:
            return set_param(runtime.facts.config, runtime.params_cache, key, body.value)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"未知参数: {key}")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception:
            raise HTTPException(status_code=503, detail="Configuration service unavailable")

    return await asyncio.to_thread(_apply)
