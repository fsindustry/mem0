"""Public Trace operation and stage catalogue."""

from copy import deepcopy


# stage_key 对应采集事件中的阶段标识，ordinal 对应详情页的阶段顺序。
OPERATIONS = {
    "add": {
        "operation": "add",
        "name": "写入记忆",
        "max_stages": 4,
        "stages": [
            {"stage_key": "add.accept", "name": "校验写入请求", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "add.episode", "name": "写入主记忆", "ordinal": 2, "max_span_templates": 5},
            {
                "stage_key": "add.facts",
                "name": "抽取和保存事实记忆",
                "ordinal": 3,
                "max_span_templates": 5,
                "span_templates": [
                    "add.fact_batch",
                    "add.fact_decide",
                    "model.chat",
                    "model.embedding",
                    "shared.register_sources",
                ],
            },
            {"stage_key": "add.settle", "name": "确认写入结果", "ordinal": 4, "max_span_templates": 5},
        ],
    },
    "search": {
        "operation": "search",
        "name": "检索记忆",
        "max_stages": 5,
        "stages": [
            {"stage_key": "search.prepare", "name": "查询准备", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "search.recall", "name": "召回", "ordinal": 2, "max_span_templates": 5},
            {"stage_key": "search.rank", "name": "融合及重排", "ordinal": 3, "max_span_templates": 5},
            {"stage_key": "search.respond", "name": "返回结果", "ordinal": 4, "max_span_templates": 5},
        ],
    },
    "summary": {
        "operation": "summary",
        "name": "会话摘要",
        "max_stages": 5,
        "stages": [
            {"stage_key": "summary.prepare", "name": "准备摘要素材", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "summary.generate", "name": "生成摘要", "ordinal": 2, "max_span_templates": 5},
            {"stage_key": "summary.publish", "name": "保存摘要", "ordinal": 3, "max_span_templates": 5},
        ],
    },
    "profile": {
        "operation": "profile",
        "name": "身份画像",
        "max_stages": 5,
        "stages": [
            {"stage_key": "profile.prepare", "name": "素材准备", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "profile.extract", "name": "画像提取", "ordinal": 2, "max_span_templates": 5},
            {"stage_key": "profile.publish", "name": "画像保存", "ordinal": 3, "max_span_templates": 5},
        ],
    },
    "shared": {
        "operation": "shared",
        "name": "共享记忆",
        "max_stages": 5,
        "stages": [
            {
                "stage_key": "shared.prepare",
                "name": "领取待处理事实",
                "ordinal": 1,
                "max_span_templates": 5,
                "span_templates": ["shared.load_candidates", "shared.load_space", "shared.claim_batch"],
            },
            {"stage_key": "shared.extract", "name": "共享记忆抽取", "ordinal": 2, "max_span_templates": 5},
            {
                "stage_key": "shared.publish",
                "name": "保存共享记忆并标记来源已处理",
                "ordinal": 3,
                "max_span_templates": 5,
            },
        ],
    },
    "digest": {
        "operation": "digest",
        "name": "记忆摘要",
        "max_stages": 5,
        "stages": [
            {"stage_key": "digest.prepare", "name": "读取素材与话题分段", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "digest.compose", "name": "生成 MemBox 与场景", "ordinal": 2, "max_span_templates": 5},
            {"stage_key": "digest.publish", "name": "保存场景结果", "ordinal": 3, "max_span_templates": 5},
        ],
    },
    "update": {
        "operation": "update",
        "name": "更新记忆",
        "max_stages": 5,
        "stages": [
            {"stage_key": "update.prepare", "name": "校验目标", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "update.apply", "name": "保存更新", "ordinal": 2, "max_span_templates": 5},
            {
                "stage_key": "update.settle",
                "name": "重建关联记忆",
                "ordinal": 3,
                "max_span_templates": 5,
                "span_templates": [
                    "update.rebuild_dependencies",
                    "model.chat",
                    "model.embedding",
                    "shared.register_sources",
                ],
            },
        ],
    },
    "delete": {
        "operation": "delete",
        "name": "删除记忆",
        "max_stages": 5,
        "stages": [
            {"stage_key": "delete.prepare", "name": "校验目标", "ordinal": 1, "max_span_templates": 5},
            {"stage_key": "delete.execute", "name": "执行删除", "ordinal": 2, "max_span_templates": 5},
            {"stage_key": "delete.settle", "name": "确认删除结果", "ordinal": 3, "max_span_templates": 5},
        ],
    },
}

# 查询 API 公布筛选能力和扩展字段，客户端据此配置列表和节点详情。
CAPABILITIES = {
    "statuses": ["PROCESSING", "SUCCEEDED", "FAILED"],
    "span_types": ["internal", "model", "embedding", "retrieval", "storage", "async_task"],
    "capabilities": {
        "filters": {
            "traces": [
                "time_start",
                "time_end",
                "exact_id",
                "trace_id",
                "request_id",
                "operation",
                "status",
                "only_errors",
            ],
            "spans": [
                "time_start",
                "time_end",
                "exact_id",
                "trace_id",
                "request_id",
                "operation",
                "status",
                "only_errors",
                "span_type",
                "span_status",
            ],
        },
        "sort_keys": {
            "traces": ["start_at", "duration_ms", "total_tokens"],
            "spans": ["start_at", "duration_ms", "total_tokens"],
        },
        "token_sort_source": "actual",
        "filterable_span_types": ["internal", "model", "embedding", "retrieval", "storage", "async_task"],
        "span_attribute_fields": [
            {
                "span_type": "model",
                "fields": [
                    {"key": "model_kind", "type": "string", "nullable": False},
                    {"key": "model_role", "type": "string", "nullable": True},
                    {"key": "call_id", "type": "string", "nullable": True},
                    {"key": "invocation_id", "type": "string", "nullable": False},
                    {"key": "attempt_no", "type": "integer", "nullable": True},
                    {"key": "model", "type": "string", "nullable": True},
                ],
            },
            {
                "span_type": "embedding",
                "fields": [
                    {"key": "model_role", "type": "string", "nullable": True},
                    {"key": "model", "type": "string", "nullable": True},
                    {"key": "input_count", "type": "integer", "nullable": True},
                    {"key": "vector_dimension", "type": "integer", "nullable": True},
                    {"key": "batch_size", "type": "integer", "nullable": True},
                    {"key": "call_id", "type": "string", "nullable": True},
                    {"key": "invocation_id", "type": "string", "nullable": False},
                    {"key": "attempt_no", "type": "integer", "nullable": True},
                ],
            },
        ],
    },
    "span_statuses": ["WAITING", "PROCESSING", "SUCCEEDED", "FAILED", "SKIPPED"],
    "stage_statuses": ["WAITING", "PROCESSING", "SUCCEEDED", "FAILED", "SKIPPED", "UNKNOWN"],
    "span_scopes": ["OPERATION", "ATTEMPT"],
}


STAGE_DESCRIPTIONS = {
    "add.accept": "校验写入请求及作用范围。",
    "add.episode": "生成主记忆表示并写入主记忆。",
    "add.facts": "从主记忆提取事实，决定并保存要变更的事实记忆。",
    "add.settle": "确认写入结果及源输入处理状态。",
    "search.prepare": "解析检索范围并生成查询向量。",
    "search.recall": "按实际启用的检索通道获取候选记忆。",
    "search.rank": "融合适用的候选结果并排序。",
    "search.respond": "生成并发送检索响应。",
    "summary.prepare": "受理请求并准备本次摘要的输入。",
    "summary.generate": "根据已领取的素材生成会话摘要。",
    "summary.publish": "保存生成结果并确认输入已处理。",
    "profile.prepare": "受理请求并准备本次画像评估的素材。",
    "profile.extract": "提取画像特征并与既有画像比较。",
    "profile.publish": "保存经校验的画像结果。",
    "shared.prepare": "领取共享空间待处理的事实并读取有效素材。",
    "shared.extract": "从事实素材提取共享记忆并解析处理动作。",
    "shared.publish": "执行共享记忆变更并确认来源处理状态。",
    "digest.prepare": "读取素材并准备话题或版本生成所需的上下文。",
    "digest.compose": "生成 MemBox 或合并场景内容。",
    "digest.publish": "写入场景内容；本次需要发布时，将总览记录加入版本历史。",
    "update.prepare": "查找并校验要修改的记忆。",
    "update.apply": "更新内容、向量及适用的存储记录。",
    "update.settle": "按更新后的内容处理关联事实及实体。",
    "delete.prepare": "查找并校验要删除的记忆。",
    "delete.execute": "删除适用的记录和索引，并写入删除历史。",
    "delete.settle": "确认删除及清理结果。",
}

SPAN_NAMES = {
    "update.save_shared": "保存共享记忆更新",
    "update.save_scene": "保存场景更新",
    "update.refresh_scene_state": "更新场景关联状态",
    "delete.refresh_scene_state": "更新场景删除状态",
    "digest.check_material": "检查场景生成素材",
    "add.link_entities": "关联事实实体",
    "add.confirm_fact_job": "确认事实处理结果",
    "add.confirm_retry": "确认补偿执行结果",
    "add.confirm_result": "确认写入结果",
    "search.resolve_target": "确认查询目标",
    "store.list": "读取记忆列表",
    "delete.confirm_result": "确认删除结果",
    "delete.resolve_scope": "校验删除范围",
    "delete.delete_scope": "按范围删除记忆",
    "shared.load_candidates": "读取候选事实",
    "shared.load_space": "读取共享空间策略",
    "add.admit": "校验新增请求",
    "add.fact_batch": "处理事实批次",
    "add.fact_decide": "判断事实变更",
    "add.input_receipt": "记录输入处理结果",
    "add.source_write": "保存主记忆和源输入",
    "delete.resolve_targets": "查找删除目标",
    "execution.accept": "登记后台执行",
    "model.chat": "调用对话模型",
    "model.embedding": "调用向量化模型",
    "model.rerank": "调用重排模型",
    "profile.compare_entries": "提取并比对画像条目",
    "profile.persist_entries": "保存画像条目",
    "digest.save_record": "写入场景内容",
    "digest.commit_version": "确认场景版本发布",
    "digest.load_sources": "读取场景素材",
    "digest.merge_outputs": "合并场景内容",
    "digest.seal_box": "保存生成的 MemBox",
    "search.fuse": "融合并排序候选",
    "search.keyword_recall": "按关键词检索",
    "search.resolve_scope": "解析检索范围",
    "search.serialize_send": "发送检索结果",
    "search.vector_recall": "按向量检索",
    "shared.claim_batch": "读取本批次待处理事实",
    "shared.commit_batch": "确认共享批次完成",
    "shared.parse_actions": "解析模型给出的共享变更",
    "shared.register_sources": "登记共享记忆事实来源",
    "shared.write_actions": "执行共享记忆变更",
    "storage.milvus_delete": "删除 Milvus 向量记录",
    "storage.milvus_write": "更新 Milvus 向量记录",
    "storage.mysql_delete": "删除 MySQL 源记录",
    "storage.mysql_write": "写入 MySQL 操作历史",
    "store.commit": "提交存储变更",
    "store.fetch": "从存储读取记忆",
    "summary.build_entries": "生成摘要条目",
    "summary.claim_inputs": "领取摘要素材",
    "summary.commit_cursor": "确认摘要处理进度",
    "summary.persist_entries": "保存摘要条目",
    "update.rebuild_dependencies": "重建关联事实记忆",
    "update.resolve_target": "查找修改目标",
}


def catalogue():
    """生成可返回给客户端的操作和筛选能力目录。

    Returns:
        包含操作、阶段说明和筛选配置的独立副本。
    """
    payload = deepcopy({"operations": list(OPERATIONS.values()), **CAPABILITIES})
    for operation in payload["operations"]:
        for stage in operation["stages"]:
            stage["description"] = STAGE_DESCRIPTIONS[stage["stage_key"]]
    return payload


def selected_values(value):
    """将列表筛选的单值或数组统一为去重后的序列。"""
    if isinstance(value, str):
        return (value,)
    return tuple(dict.fromkeys(value or ()))


def stages_for(operation):
    """获取单个业务操作定义的阶段列表。

    Args:
        operation: 业务操作标识，例如 add 或 search。

    Returns:
        阶段配置列表，未知操作对应空序列。
    """
    return OPERATIONS.get(operation, {}).get("stages", ())
