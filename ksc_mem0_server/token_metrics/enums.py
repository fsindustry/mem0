"""Token 计量的受控枚举。

`usage_tag` 与 `operation_name` 只允许由服务端代码通过这里的枚举设置，
不接受任何来自请求参数的值，客户端无法注入或覆盖。详见《设计方案》3.3。

`operation_name` 与 `usage_tag` 的归属关系在 `TAG_BY_OPERATION` 中固定，
采集层据此推导标签，避免同一节点在不同调用路径下被归到不同业务过程。
"""

from enum import Enum


class UsageTag(str, Enum):
    """业务过程标签（6 类，冻结）。"""

    MEMORY_GENERATION = "memory_generation"
    MEMORY_RETRIEVAL = "memory_retrieval"
    SESSION_SUMMARY = "session_summary"
    USER_PROFILE = "user_profile"
    MEMORY_SUMMARY = "memory_summary"
    SHARED_MEMORY = "shared_memory"


class OperationName(str, Enum):
    """业务节点标签。

    顺序与《设计方案》3.3.2 一致；`CANDIDATE_RERANK` 为预留值——当前 KscMemory
    覆写了上游 search，fact 检索路径内没有 rerank，待未来接入后再启用。
    """

    # 生成记忆
    EPISODE_EXTRACT = "episode_extract"
    EVENTLOG_EXTRACT = "eventlog_extract"
    EVENTLOG_REEXTRACT = "eventlog_reextract"
    EVENTLOG_COMPENSATION = "eventlog_compensation"
    EPISODE_EMBED = "episode_embed"
    FACT_EMBED = "fact_embed"
    ENTITY_EMBED = "entity_embed"
    PROCEDURAL_EXTRACT = "procedural_extract"

    # 检索记忆
    QUERY_EMBED = "query_embed"
    SCENE_RERANK = "scene_rerank"
    CANDIDATE_RERANK = "candidate_rerank"

    # 会话概要
    SESSION_SUMMARY_GENERATE = "session_summary_generate"
    SUMMARY_EMBED = "summary_embed"

    # 用户画像
    PROFILE_EXTRACT = "profile_extract"
    PROFILE_COMPARE = "profile_compare"
    PROFILE_EMBED = "profile_embed"

    # 记忆概要
    MEMBOX_SEGMENT = "membox_segment"
    MEMBOX_PEXTRACT = "membox_pextract"
    MEMBOX_MERGE_PICK = "membox_merge_pick"
    SCENE_ASSIGN = "scene_assign"
    SCENE_ROLLING_MERGE = "scene_rolling_merge"
    SCENE_OVERALL_MERGE = "scene_overall_merge"
    DIGEST_MERGE = "digest_merge"
    MEMBOX_EMBED = "membox_embed"
    SCENE_EMBED = "scene_embed"

    # 共享记忆
    SHARED_EXTRACT = "shared_extract"
    SHARED_INDEX_EMBED = "shared_index_embed"
    SHARED_QUERY_EMBED = "shared_query_embed"


class CallKind(str, Enum):
    """模型调用类型。"""

    CHAT = "chat"
    EMBEDDING = "embedding"
    RERANK = "rerank"


class TokenSource(str, Enum):
    """用量来源，用于区分真实的 0 与"拿不到"。

    - actual：接口返回了真实 usage；
    - estimated：由总量与命中量推算，或按输入估算；
    - missing：接口未返回该字段或调用失败。
    """

    ACTUAL = "actual"
    ESTIMATED = "estimated"
    MISSING = "missing"


UNSET_TAG = "unset"
UNSET_OPERATION = "unset"

# 节点 → 业务过程。采集层优先用显式设置的 usage_tag，缺省时按节点推导。
TAG_BY_OPERATION: dict[str, UsageTag] = {
    OperationName.EPISODE_EXTRACT.value: UsageTag.MEMORY_GENERATION,
    OperationName.EVENTLOG_EXTRACT.value: UsageTag.MEMORY_GENERATION,
    OperationName.EVENTLOG_REEXTRACT.value: UsageTag.MEMORY_GENERATION,
    OperationName.EVENTLOG_COMPENSATION.value: UsageTag.MEMORY_GENERATION,
    OperationName.EPISODE_EMBED.value: UsageTag.MEMORY_GENERATION,
    OperationName.FACT_EMBED.value: UsageTag.MEMORY_GENERATION,
    OperationName.ENTITY_EMBED.value: UsageTag.MEMORY_GENERATION,
    OperationName.PROCEDURAL_EXTRACT.value: UsageTag.MEMORY_GENERATION,
    OperationName.QUERY_EMBED.value: UsageTag.MEMORY_RETRIEVAL,
    OperationName.SCENE_RERANK.value: UsageTag.MEMORY_RETRIEVAL,
    OperationName.CANDIDATE_RERANK.value: UsageTag.MEMORY_RETRIEVAL,
    OperationName.SESSION_SUMMARY_GENERATE.value: UsageTag.SESSION_SUMMARY,
    OperationName.SUMMARY_EMBED.value: UsageTag.SESSION_SUMMARY,
    OperationName.PROFILE_EXTRACT.value: UsageTag.USER_PROFILE,
    OperationName.PROFILE_COMPARE.value: UsageTag.USER_PROFILE,
    OperationName.PROFILE_EMBED.value: UsageTag.USER_PROFILE,
    OperationName.MEMBOX_SEGMENT.value: UsageTag.MEMORY_SUMMARY,
    OperationName.MEMBOX_PEXTRACT.value: UsageTag.MEMORY_SUMMARY,
    OperationName.MEMBOX_MERGE_PICK.value: UsageTag.MEMORY_SUMMARY,
    OperationName.SCENE_ASSIGN.value: UsageTag.MEMORY_SUMMARY,
    OperationName.SCENE_ROLLING_MERGE.value: UsageTag.MEMORY_SUMMARY,
    OperationName.SCENE_OVERALL_MERGE.value: UsageTag.MEMORY_SUMMARY,
    OperationName.DIGEST_MERGE.value: UsageTag.MEMORY_SUMMARY,
    OperationName.MEMBOX_EMBED.value: UsageTag.MEMORY_SUMMARY,
    OperationName.SCENE_EMBED.value: UsageTag.MEMORY_SUMMARY,
    OperationName.SHARED_EXTRACT.value: UsageTag.SHARED_MEMORY,
    OperationName.SHARED_INDEX_EMBED.value: UsageTag.SHARED_MEMORY,
    OperationName.SHARED_QUERY_EMBED.value: UsageTag.SHARED_MEMORY,
}

# 固定返回顺序，查询接口据此补零，避免前后端排序不一致。
TAG_ORDER: tuple[UsageTag, ...] = (
    UsageTag.MEMORY_GENERATION,
    UsageTag.MEMORY_RETRIEVAL,
    UsageTag.SESSION_SUMMARY,
    UsageTag.USER_PROFILE,
    UsageTag.MEMORY_SUMMARY,
    UsageTag.SHARED_MEMORY,
)
