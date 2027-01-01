"""系统参数热修改:白名单定义 + 启动 override 恢复 + 运行时 setattr 热生效。

白名单参数均为 MemoryConfig 顶层标量字段(bool/float/str),运行时各读取点用
getattr 实时读 facts.config,setattr 后下次读取即生效(无 Pydantic 校验副作用,
MemoryConfig 未开 validate_assignment/frozen)。

ProductConfigCache 复用:ProductRuntime 持有独立的 self.params_cache(defaults=
白名单默认值),与 sensitive 的 settings cache 独立(后者 defaults 只有
SENSITIVE_FILTER_ENABLED)。两者共用 mem0_config 表但 key 集合不重叠。
"""

from dataclasses import dataclass
from typing import Any, Callable

from ..runtime_settings import ProductConfigCache


@dataclass(frozen=True)
class ParamSpec:
    """单个可热改参数的规格。"""

    key: str
    label: str
    group: str
    type: str  # "bool" | "float" | "str"
    default: Any
    description: str
    validator: Callable[[Any], Any] | None = None


# --- 校验器 ---


def _validate_semantic_weight(v):
    f = float(v)
    if f < 0.5 or f > 1.0:
        raise ValueError("语义权重必须 >= 0.5 且 <= 1.0")
    return f


def _validate_weight01(v):
    f = float(v)
    if not (0.0 <= f <= 1.0):
        raise ValueError("权重必须在 0~1 之间")
    return f


def _validate_nonneg(v):
    f = float(v)
    if f < 0.0:
        raise ValueError("值必须 >= 0")
    return f


def _validate_positive(v):
    f = float(v)
    if f <= 0.0:
        raise ValueError("值必须 > 0")
    return f


def _validate_overfetch(v):
    f = float(v)
    if not (1.0 <= f <= 10.0):
        raise ValueError("overfetch_max 必须在 1~10 之间")
    return f


def _validate_choice(choices):
    def _v(value):
        if value not in choices:
            raise ValueError(f"值必须为 {list(choices)} 之一")
        return value

    return _v


# --- 白名单:可热改参数(顺序即展示顺序) ---

PARAM_SPECS: list[ParamSpec] = [
    # retrieval 组
    ParamSpec(
        "retrieval_blend_enabled", "检索重排总开关", "retrieval", "bool", True,
        "三因子加权重排总开关,关闭则纯语义排序",
    ),
    ParamSpec(
        "retrieval_semantic_weight", "语义权重", "retrieval", "float", 1.0,
        "三因子中的语义权重,必须 >= 0.5", validator=_validate_semantic_weight,
    ),
    ParamSpec(
        "retrieval_time_weight", "时间衰减权重", "retrieval", "float", 0.0,
        "三因子中的时间衰减权重(0~1)", validator=_validate_weight01,
    ),
    ParamSpec(
        "retrieval_relevance_weight", "相关性权重", "retrieval", "float", 0.0,
        "三因子中的用户自定义相关性权重(0~1)", validator=_validate_weight01,
    ),
    ParamSpec(
        "retrieval_time_half_life_days", "指数半衰期(天)", "retrieval", "float", 7.0,
        "指数衰减半衰期(天),仅 curve=exponential 时生效", validator=_validate_positive,
    ),
    ParamSpec(
        "retrieval_time_anchor", "时间锚点", "retrieval", "str", "updated",
        "时间因子锚点", validator=_validate_choice(("updated", "created", "accessed")),
    ),
    ParamSpec(
        "retrieval_decay_curve", "衰减曲线类型", "retrieval", "str", "exponential",
        "时间衰减曲线类型", validator=_validate_choice(("exponential", "power")),
    ),
    ParamSpec(
        "retrieval_decay_power_alpha", "幂律指数 alpha", "retrieval", "float", 0.3,
        "幂律曲线指数 alpha", validator=_validate_nonneg,
    ),
    ParamSpec(
        "retrieval_decay_power_t0", "幂律时间尺度 t0(天)", "retrieval", "float", 30.0,
        "幂律曲线时间尺度 t0(天)", validator=_validate_positive,
    ),
    ParamSpec(
        "retrieval_decay_floor", "衰减下限", "retrieval", "float", 0.1,
        "衰减分数下限(0~1)", validator=_validate_weight01,
    ),
    ParamSpec(
        "retrieval_missing_time_score", "缺时间戳分数", "retrieval", "float", 0.5,
        "记忆缺少时间戳时的时间因子分数(0~1)", validator=_validate_weight01,
    ),
    ParamSpec(
        "retrieval_protect_days", "保护期天数", "retrieval", "float", 0.0,
        "写入后该天数内时间因子恒为 1,0 不启用", validator=_validate_nonneg,
    ),
    ParamSpec(
        "retrieval_expire_days", "过期天数", "retrieval", "float", 0.0,
        "超过该天数默认不再召回,0 不启用", validator=_validate_nonneg,
    ),
    ParamSpec(
        "retrieval_expired_score", "过期项分数", "retrieval", "float", 0.0,
        "过期记忆的时间因子分数(0~1)", validator=_validate_weight01,
    ),
    ParamSpec(
        "retrieval_overfetch_max", "候选放大倍数", "retrieval", "float", 3.0,
        "重排前候选放大倍数(1~10)", validator=_validate_overfetch,
    ),
    ParamSpec(
        "rrf_keyword_weight", "BM25 关键字权重", "retrieval", "float", 0.0,
        "BM25 keyword weight(当前版本未生效,预留)", validator=_validate_nonneg,
    ),
    # profile 组
    ParamSpec(
        "profile_enabled", "画像生成开关", "profile", "bool", True,
        "启用画像生成调度(publisher 扫描+入队)",
    ),
    ParamSpec(
        "profile_default_strategy", "画像默认策略 id", "profile", "str", "",
        "默认策略 id(空=禁用,用内置提示词)",
    ),
    # summary 组
    ParamSpec(
        "summary_enabled", "摘要生成开关", "summary", "bool", True,
        "启用摘要生成调度(publisher 扫描+入队)",
    ),
]

# key -> ParamSpec 快查
PARAM_BY_KEY: dict[str, ParamSpec] = {s.key: s for s in PARAM_SPECS}

# ProductConfigCache.defaults: {key: default_value}
PARAM_DEFAULTS: dict[str, Any] = {s.key: s.default for s in PARAM_SPECS}


def _coerce(spec: ParamSpec, raw: Any) -> Any:
    """把原始值按 spec.type 强制转换 + 校验,非法抛 ValueError。"""
    if spec.type == "bool":
        if isinstance(raw, bool):
            v = raw
        elif isinstance(raw, (int, float)) and raw in (0, 1):
            v = bool(raw)
        elif isinstance(raw, str) and raw.lower() in ("true", "1", "yes", "on"):
            v = True
        elif isinstance(raw, str) and raw.lower() in ("false", "0", "no", "off"):
            v = False
        else:
            raise ValueError("bool 参数需 true/false")
    elif spec.type == "float":
        try:
            v = float(raw)
        except (TypeError, ValueError):
            raise ValueError("float 参数需要数值")
    elif spec.type == "str":
        v = str(raw)
    else:
        raise ValueError(f"未知参数类型 {spec.type}")
    if spec.validator is not None:
        v = spec.validator(v)
    return v


def apply_overrides(config, cache: ProductConfigCache) -> None:
    """启动时从 cache 读取已持久化 override,setattr 到 MemoryConfig。

    在 ProductRuntime._build_facts() 之后调用,确保 config 对象已存在。
    cache 中的值已经过 validate_value 校验(类型匹配 default),此处不再重复类型校验。
    """
    for spec in PARAM_SPECS:
        try:
            entry = cache.get(spec.key)
        except Exception:
            continue
        if entry.value != spec.default:
            try:
                setattr(config, spec.key, entry.value)
            except Exception:
                logger.warning("apply_overrides setattr failed: %s", spec.key, exc_info=True)


def set_param(config, cache: ProductConfigCache, key: str, raw_value: Any) -> dict:
    """热修改单个参数:setattr 即时生效 + cache.update 持久化。

    返回响应 dict。抛 KeyError(key 不在白名单)/ ValueError(校验失败)。
    """
    spec = PARAM_BY_KEY.get(key)
    if spec is None:
        raise KeyError(f"未知参数: {key}")
    value = _coerce(spec, raw_value)
    # 1. 持久化(跨 worker 热重载 + 重启恢复)
    entry, refreshed = cache.update(key, value)
    # 2. 即时生效(setattr 到 facts.config,ranking/profile/summary 下次读取即用新值)
    setattr(config, key, value)
    return {
        "key": key,
        "value": value,
        "revision": entry.revision,
        "source": entry.source,
        "cache_refreshed": refreshed,
    }


# 模块级 logger(避免顶部 import 循环,放此处)
import logging  # noqa: E402

logger = logging.getLogger(__name__)
