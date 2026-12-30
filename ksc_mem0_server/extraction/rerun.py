"""ExtractionRerunner:从 extraction_failures 失败记录重建 PipelineContext,重跑 worker 落库丢失 facts。

迁移自参考库 extraction/rerun.py(release-v2.3),裁剪为 feat(PG+pgvector)同步路径。
移除:token_metrics(usage_scope/operation/operation_name)、entity linking(stage4)。

重跑流程:
  1. vector_store.get(episode_id) -> episode payload(含 data=text + scope 键)。
  2. embedding_model.embed(episode_text,"add") -> episode_embedding(与 Stage2 一致)。
  3. 重建 filters(failure_record 优先,回退 episode_payload) + metadata + observation_date。
  4. PipelineContext(failure_store=None,避免重跑失败递归入表)。
  5. 按 strategy_id 重跑:'__all__' 枚举当前启用策略;否则单 worker。

幂等:_run_worker -> _retrieve_existing_facts(按 strategy_id) -> _build_fact_records(hash 去重)
-> _persist_facts(只写新 records)。重跑已存在 facts 被 hash 跳过。

鸭子类型调 memory.* 方法,不 import api/app,无循环依赖。
"""

import logging
from typing import Any, Dict, Optional

from .pipeline import ExtractionPipeline, PipelineContext, WorkerSpec, _DEFAULT_STRATEGY_ID
from .prompts import build_custom_eventlog_prompt

logger = logging.getLogger(__name__)

ALL_STRATEGIES_ID = "__all__"


class ExtractionRerunner:
    """补偿重跑器:从失败记录重建 ctx 重跑 worker,落库丢失的 facts。

    构造注入 memory_provider(Callable[[], Memory],每轮现取,reload 后取新实例)。
    """

    def __init__(self, memory_provider) -> None:
        self._memory_provider = memory_provider

    def rerun(self, failure_record: Dict) -> Dict[str, Any]:
        """重跑单条失败记录。返回 {success,error,facts_persisted,[dependency]}。"""
        episode_id = failure_record.get("episode_id")
        strategy_id = failure_record.get("strategy_id")
        if not episode_id or not strategy_id:
            return {"success": False, "error": "missing episode_id/strategy_id", "facts_persisted": 0}

        try:
            memory = self._memory_provider()
        except Exception as e:
            logger.exception("[compensation] memory_provider failed")
            return {"success": False, "error": f"memory unavailable: {e}", "facts_persisted": 0}

        try:
            ep_mem = memory.vector_store.get(vector_id=episode_id)
        except Exception as e:
            logger.exception("[compensation] vector_store.get failed episode_id=%s", episode_id)
            return {"success": False, "error": f"vector_store.get failed: {e}", "facts_persisted": 0}
        if ep_mem is None:
            return {"success": False, "error": "episode not found", "facts_persisted": 0}

        episode_payload = getattr(ep_mem, "payload", None) or {}
        episode_text = episode_payload.get("data", "")
        if not episode_text:
            return {"success": False, "error": "episode text empty", "facts_persisted": 0}

        try:
            episode_embedding = memory.embedding_model.embed(episode_text, "add")
        except Exception as e:
            logger.exception("[compensation] embed failed episode_id=%s", episode_id)
            return {"success": False, "error": f"embed failed: {e}", "facts_persisted": 0, "dependency": "embedding"}

        user_id = failure_record.get("user_id") or episode_payload.get("user_id")
        agent_id = failure_record.get("agent_id") or episode_payload.get("agent_id")
        run_id = failure_record.get("run_id") or episode_payload.get("run_id")
        filters = {k: v for k, v in [("user_id", user_id), ("agent_id", agent_id), ("run_id", run_id)] if v}
        observation_date = failure_record.get("observation_date")

        metadata = {}
        if user_id:
            metadata["user_id"] = user_id
        if agent_id:
            metadata["agent_id"] = agent_id
        if run_id:
            metadata["run_id"] = run_id
        if episode_payload.get("observation_timestamp"):
            metadata["observation_timestamp"] = episode_payload["observation_timestamp"]

        is_agent_scoped = bool(agent_id) and not user_id
        custom_instr = getattr(memory.config, "custom_instructions", None)
        ctx = PipelineContext(
            messages=[],  # 重跑不跑 stage1
            metadata=metadata,
            filters=filters,
            observation_date=observation_date,
            custom_instr=custom_instr,
            episode_id=episode_id,
            episode_text=episode_text,
            episode_embedding=episode_embedding,
            is_agent_scoped=is_agent_scoped,
            failure_store=None,  # 避免重跑失败递归入表
        )

        pipeline = ExtractionPipeline(memory)

        # 新 Episode 内部保留了 record ID;旧/未过滤 Episode 跳过关联恢复(不扫描历史记录)。
        # 恢复 ContextVar 后,pipeline 内 _persist_episode/_persist_facts 的 observe_targets
        # 会把重跑产出的 episode/facts 关联到原脱敏记录。
        record_id = episode_payload.get("sensitive_record_id")
        if isinstance(record_id, str) and record_id:
            from ..sensitive.observer import restore_observation

            with restore_observation("record_id", record_id):
                if strategy_id == ALL_STRATEGIES_ID:
                    return self._rerun_all_strategies(pipeline, ctx)
                return self._rerun_single_strategy(pipeline, ctx, strategy_id)

        if strategy_id == ALL_STRATEGIES_ID:
            return self._rerun_all_strategies(pipeline, ctx)
        return self._rerun_single_strategy(pipeline, ctx, strategy_id)

    def _rerun_all_strategies(self, pipeline: ExtractionPipeline, ctx: PipelineContext) -> Dict:
        """strategy_id='__all__':枚举 default + 各启用策略,逐个 _run_worker(失败隔离)。"""
        try:
            specs = pipeline._build_worker_specs(ctx)
        except Exception as e:
            logger.exception("[compensation] _build_worker_specs failed")
            return {"success": False, "error": f"build specs failed: {e}", "facts_persisted": 0}

        total_facts = 0
        errors = []
        dependency = None
        for spec in specs:
            result = pipeline._run_worker(ctx, spec)
            if result.error is not None:
                errors.append(f"{spec.strategy_id}: {result.error}")
                dependency = dependency or result.dependency
            else:
                total_facts += len(result.records)

        if errors:
            return {"success": False, "error": "; ".join(errors), "facts_persisted": total_facts, "dependency": dependency}
        return {"success": True, "error": None, "facts_persisted": total_facts}

    def _rerun_single_strategy(self, pipeline: ExtractionPipeline, ctx: PipelineContext, strategy_id: str) -> Dict:
        """重跑单个 strategy_id worker。策略已禁用/删除 -> success=False。"""
        spec = self._build_spec_for_strategy(strategy_id, ctx.custom_instr)
        if spec is None:
            return {"success": False, "error": f"strategy not found/enabled: {strategy_id}", "facts_persisted": 0}
        result = pipeline._run_worker(ctx, spec)
        if result.error is not None:
            return {"success": False, "error": result.error, "facts_persisted": 0, "dependency": result.dependency}
        return {"success": True, "error": None, "facts_persisted": len(result.records)}

    def _build_spec_for_strategy(self, strategy_id: str, custom_instr: Optional[str]) -> Optional[WorkerSpec]:
        """为指定 strategy_id 构造 WorkerSpec。

        'default' -> 默认 worker;自定义 -> 从 strategy_store.get_enabled_fact_strategies() 查启用策略;
        策略已禁用/删除 -> None。
        """
        memory = self._memory_provider()
        if strategy_id == _DEFAULT_STRATEGY_ID:
            return WorkerSpec(
                strategy_id=_DEFAULT_STRATEGY_ID,
                system_prompt=None,
                custom_instr=custom_instr,
                is_default=True,
                strategy_name=_DEFAULT_STRATEGY_ID,
            )
        strategy_store = getattr(memory, "strategy_store", None)
        if strategy_store is None:
            logger.warning("[compensation] no strategy_store, cannot rerun custom strategy %s", strategy_id)
            return None
        for strategy in strategy_store.get_enabled_fact_strategies():
            if strategy.get("strategy_id") == strategy_id:
                # 写时打分只看策略字段,与产品级检索权重无关(00ea18ec)。
                fields = tuple(strategy.get("fields") or ())
                custom_system = build_custom_eventlog_prompt(strategy.get("prompt", ""), custom_instructions=custom_instr)
                if fields:
                    from ..relevance import render_relevance_prompt

                    section = render_relevance_prompt(fields)
                    if section:
                        custom_system += section
                return WorkerSpec(
                    strategy_id=strategy_id,
                    system_prompt=custom_system,
                    custom_instr=None,
                    is_default=False,
                    strategy_name=strategy.get("name", ""),
                    relevance_fields=fields,
                )
        logger.warning("[compensation] strategy %s not enabled/found, skip rerun", strategy_id)
        return None
