"""两步抽取管线:episode(同步) -> eventlog 原子事实(同步 fanout)。

迁移自参考库 mem0_ext/pipeline.py(release-v2.3, MySQL+Milvus),裁剪为 feat(PG+pgvector)
单库同步路径。移除:异步常驻池(EventLogExtractScheduler,B5 推迟)、scope-serial 路由、
entity linking(stage4)、计量层(token_metrics/sensitive/Prometheus)、durable task admission
(_prepare_fact_tasks,fact_tasks 留空 dict)、update 重抽(run_eventlog_only)。

数据流:
  run_sync -> stage1 prepare -> stage2 extract episode(LLM + embed + 写 vector_store + history)
           -> stage3 fanout(N+1 worker:1 default + N 启用 fact 策略;每 worker:检索已有 atomic
             -> LLM 抽取 -> embed -> hash 去重 -> 写 atomic_store + history;失败登记 failure_store.record)
           -> build final return(episode + facts,对齐上游 Memory.add 返回 [{id,memory,event:"ADD"}])

pipeline 不 import memory 模块(避免循环);memory 对象经 duck typing 注入方法。
"""

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .prompts import build_custom_eventlog_prompt

logger = logging.getLogger(__name__)

_DEFAULT_STRATEGY_ID = "default"


@dataclass
class WorkerSpec:
    """单个 fanout worker 的配置。"""

    strategy_id: str
    system_prompt: Optional[str]  # None -> 默认 worker 走 EVENTLOG_EXTRACTION_PROMPT;非 None -> 自定义策略 system prompt
    custom_instr: Optional[str]  # 默认 worker 传 global 指令(走 user_prompt 插槽);自定义 worker 传 None(global 已入 system_prompt)
    is_default: bool = False
    strategy_name: str = ""  # 落盘追溯,仅写 metadata,不参与查询过滤
    relevance_fields: tuple = ()  # StrategyField 元组,写时 AI 打分用(weight<=0 或无 fields 时为空)


@dataclass
class WorkerResult:
    """单个 worker 的产出。"""

    strategy_id: str
    records: list = field(default_factory=list)  # _build_fact_records 产物 [(memory_id, text, embedding, payload), ...]
    returned: list = field(default_factory=list)  # [{id, memory, event:"ADD"}, ...] 供最终汇总
    empty_extraction: bool = False  # 仅默认 worker 置 True(_extract_eventlog 返 [])
    error: Optional[str] = None  # 失败隔离标记
    dependency: Optional[str] = None  # llm / embedding 外部依赖失败时


@dataclass
class PipelineContext:
    """pipeline 各 stage 间传递的上下文。"""

    # 输入
    messages: list
    metadata: dict
    filters: dict
    observation_date: Optional[str]
    custom_instr: Optional[str]
    timing: Any = None
    # False 仅跳过 Episode 的 LLM 提取(原文直存),仍运行持久化及后续 Fact 流程。
    infer: bool = True

    # Stage 1 产出
    parsed_messages: Any = None
    session_scope: Any = None
    is_agent_scoped: bool = False

    # Stage 2 产出
    episode_id: Optional[str] = None
    episode_text: str = ""
    episode_embedding: Any = None

    # Stage 3 产出
    worker_results: list = field(default_factory=list)

    # 早返回(无 episode)
    r2_return_value: Optional[list] = None

    # 失败登记
    failure_store: Any = None


class ExtractionPipeline:
    """同步两步抽取管线。memory 对象经 duck typing 提供各阶段所需方法。"""

    MAX_WORKERS = 4

    def __init__(self, memory) -> None:
        self.memory = memory

    def run_sync(self, ctx: PipelineContext, wait_for_completion: bool = True) -> list:
        """同步 add 主入口:stage1 -> stage2 -> (无 episode 早返回) -> stage3 -> build return。"""
        self._stage1_prepare(ctx)
        self._stage2_extract_episode(ctx)
        if ctx.r2_return_value is not None:
            return ctx.r2_return_value  # 无 episode 早返回 []
        self._stage3_fanout(ctx)
        return self._build_final_return(ctx)

    # --- Stage 1: prepare ---
    def _stage1_prepare(self, ctx: PipelineContext) -> None:
        from mem0.memory.utils import parse_messages
        from mem0.memory.main import _build_session_scope

        ctx.session_scope = _build_session_scope(ctx.filters)
        ctx.parsed_messages = parse_messages(ctx.messages)
        ctx.is_agent_scoped = bool(ctx.filters.get("agent_id")) and not ctx.filters.get("user_id")
        if ctx.timing:
            ctx.timing.checkpoint("context_gathering")

    # --- Stage 2: extract episode ---
    def _stage2_extract_episode(self, ctx: PipelineContext) -> None:
        memory = self.memory
        if not ctx.infer:
            # infer=false:原文直存为 Episode,不调 LLM 压缩,不复制历史/摘要。
            messages = [
                m for m in ctx.messages
                if isinstance(m, dict) and isinstance(m.get("role"), str) and m["role"] != "system"
                and isinstance(m.get("content"), str) and m["content"].strip()
            ]
            if not messages:
                ctx.r2_return_value = []
                return
            if len(messages) == 1:
                episode_content = messages[0]["content"]
                ctx.metadata = {**ctx.metadata, "role": messages[0]["role"]}
                if messages[0].get("name"):
                    ctx.metadata["actor_id"] = messages[0]["name"]
            else:
                import json

                episode_content = json.dumps(
                    [{k: m[k] for k in ("role", "content", "name") if k in m} for m in messages],
                    ensure_ascii=False,
                )
            episode_data = [{"text": episode_content}]
        else:
            last_messages = memory.db.get_last_messages(ctx.session_scope, limit=10)
            episode_data = memory._extract_episode(
                ctx.parsed_messages,
                last_messages,
                ctx.is_agent_scoped,
                ctx.custom_instr,
                ctx.observation_date,
                session_summary="",  # summary_reader 推迟
            )
        if not episode_data:
            ctx.r2_return_value = []  # 无 episode 早返回
            return
        episode_content = episode_data[0].get("text", "") if isinstance(episode_data, list) and episode_data else ""
        max_retries = max(0, int(getattr(memory.config, "extraction_retries", 2)))
        episode_embedding = _run_with_retries(
            "Episode embedding generation", max_retries, memory.embedding_model.embed, episode_content, "add"
        )
        if ctx.timing:
            ctx.timing.checkpoint("episode_embedding")
        episode_id, episode_text = memory._persist_episode(
            episode_data,
            ctx.metadata,
            episode_embedding,
            raw_input=ctx.parsed_messages if getattr(memory.config, "store_raw_input", False) else None,
            infer=ctx.infer,
        )
        ctx.episode_id = episode_id
        ctx.episode_text = episode_text
        ctx.episode_embedding = episode_embedding
        if ctx.timing:
            ctx.timing.checkpoint("episode_persistence")

    # --- Stage 3: fanout ---
    def _build_worker_specs(self, ctx: PipelineContext) -> list:
        """N+1 个 worker:1 默认 + N 启用 fact 策略。"""
        specs = [
            WorkerSpec(
                strategy_id=_DEFAULT_STRATEGY_ID,
                system_prompt=None,  # None -> _extract_eventlog 内部走 EVENTLOG_EXTRACTION_PROMPT
                custom_instr=ctx.custom_instr,  # 默认 worker:global 走 user_prompt 插槽
                is_default=True,
                strategy_name=_DEFAULT_STRATEGY_ID,
            )
        ]
        strategy_store = getattr(self.memory, "strategy_store", None)
        if strategy_store is None:
            return specs
        # relevance 字段打分契约:retrieval_relevance_weight>0 才注入(<=0 整链路禁用相关性打分)
        relevance_weight = float(getattr(self.memory.config, "retrieval_relevance_weight", 0.0) or 0.0)
        for strategy in strategy_store.get_enabled_fact_strategies():  # [{strategy_id, prompt, name, fields}]
            fields = strategy.get("fields") or ()
            custom_system = build_custom_eventlog_prompt(strategy.get("prompt", ""), custom_instructions=ctx.custom_instr)
            # relevance 字段打分契约拼入 system prompt 末尾(weight>0 且策略定义了 fields)
            relevance_fields = ()
            if relevance_weight > 0 and fields:
                from ..relevance import render_relevance_prompt

                relevance_prompt = render_relevance_prompt(fields)
                if relevance_prompt:
                    custom_system = (custom_system or "") + relevance_prompt
                    relevance_fields = tuple(fields)
            specs.append(
                WorkerSpec(
                    strategy_id=strategy["strategy_id"],
                    system_prompt=custom_system,  # 自定义 worker:global 经 system_prompt 补充段注入
                    custom_instr=None,  # 自定义 worker 传 None,避免 global 重复
                    is_default=False,
                    strategy_name=strategy.get("name", ""),
                    relevance_fields=relevance_fields,
                )
            )
        return specs

    def _stage3_fanout(self, ctx: PipelineContext) -> None:
        specs = self._build_worker_specs(ctx)
        default_spec = next(s for s in specs if s.is_default)
        custom_specs = [s for s in specs if not s.is_default]

        # 无自定义策略:主线程同步跑默认 worker(零开销,不建池)
        if not custom_specs:
            ctx.worker_results = [self._run_worker(ctx, default_spec)]
            return

        # 有自定义策略:N+1 worker 全部进线程池并发
        all_specs = [default_spec] + custom_specs
        executor = getattr(self.memory, "extraction_pool", None)
        owns_executor = False
        if executor is None:
            executor = ThreadPoolExecutor(max_workers=self.MAX_WORKERS)  # 裸 SDK fallback
            owns_executor = True
        future_to_spec = {}
        results_by_strategy: dict = {}
        try:
            for spec in all_specs:
                future_to_spec[executor.submit(self._run_worker, ctx, spec)] = spec
            done, _not_done = wait(future_to_spec.keys(), return_when="ALL_COMPLETED")
            for future in done:
                spec = future_to_spec[future]
                try:
                    results_by_strategy[spec.strategy_id] = future.result()
                except Exception as e:
                    # 兜 _run_worker try 块外异常,防单 worker 崩溃冒泡中断整个 fan-out
                    results_by_strategy[spec.strategy_id] = WorkerResult(strategy_id=spec.strategy_id, error=str(e))
                    _record_failure(ctx.failure_store, ctx, spec.strategy_id, "worker", "WORKER", str(e))
        finally:
            if owns_executor:
                executor.shutdown(wait=False)

        # 默认 worker 结果置首,保持返回顺序稳定
        ctx.worker_results = [results_by_strategy[s.strategy_id] for s in all_specs]
        if ctx.timing:
            total_facts = sum(len(r.returned) for r in ctx.worker_results)
            ctx.timing.checkpoint("eventlog_fanout", fact_count=total_facts)

    def _run_worker(self, ctx: PipelineContext, spec: WorkerSpec) -> WorkerResult:
        """fact_tasks 留空 dict(durable task admission 推迟)-> task_id 恒 None -> settlement 跳过。"""
        return self._run_worker_impl(ctx, spec)

    def _run_worker_impl(self, ctx: PipelineContext, spec: WorkerSpec) -> WorkerResult:
        memory = self.memory
        try:
            # ① 检索已有 facts
            existing_results, existing_memories = memory._retrieve_existing_facts(
                ctx.episode_text, ctx.filters, strategy_id=spec.strategy_id, query_embedding=ctx.episode_embedding
            )
            # ② 抽取(system_prompt=None=默认 worker -> 内部用 EVENTLOG_EXTRACTION_PROMPT)
            extracted = memory._extract_eventlog(
                ctx.episode_text,
                ctx.episode_id,
                existing_memories,
                ctx.is_agent_scoped,
                spec.custom_instr,
                ctx.observation_date,
                system_prompt=spec.system_prompt,
            )
        except Exception as e:
            _record_failure(ctx.failure_store, ctx, spec.strategy_id, "extract", "LLM", str(e))
            return WorkerResult(strategy_id=spec.strategy_id, error=str(e))

        # ③ 抽取无有效终态
        if extracted is None:
            error = "EventLog extraction returned no result"
            _record_failure(ctx.failure_store, ctx, spec.strategy_id, "extract", "LLM", error)
            return WorkerResult(strategy_id=spec.strategy_id, error=error, dependency="llm")

        # ④ 默认 worker 抽取返 [] -> empty_extraction(影响 _build_final_return 返回空)
        if spec.is_default and not extracted:
            return WorkerResult(strategy_id=spec.strategy_id, empty_extraction=True)

        # 自定义 worker 抽取返 [] -> 普通空结果
        if not extracted:
            return WorkerResult(strategy_id=spec.strategy_id)

        # ⑤ embed -> build records -> persist
        try:
            embed_map = memory._batch_embed_texts(extracted)
            records = memory._build_fact_records(
                extracted,
                ctx.metadata,
                existing_results,
                embed_map,
                ctx.episode_id,
                strategy_id=spec.strategy_id,
                strategy_name=spec.strategy_name,
                relevance_fields=spec.relevance_fields,
            )
            if records:
                memory._persist_facts(records, ctx.episode_id)
        except Exception as e:
            _record_failure(ctx.failure_store, ctx, spec.strategy_id, "persist", "PERSIST", str(e))
            return WorkerResult(strategy_id=spec.strategy_id, error=str(e))

        # ⑥ 组装返回项(对齐上游 Memory.add 返回格式)
        returned = [{"id": r[0], "memory": r[1], "event": "ADD"} for r in records]
        return WorkerResult(strategy_id=spec.strategy_id, records=records, returned=returned)

    def _build_final_return(self, ctx: PipelineContext) -> list:
        """默认 worker 结果决定:只返 episode / 返空 / episode + facts 汇总。"""
        default_result = next((r for r in ctx.worker_results if r.strategy_id == _DEFAULT_STRATEGY_ID), None)
        # 仅全部策略均成功且无产出时返回空。否则必须保留 Episode ID、
        # 自定义策略产出及错误,供调用方读取并让补偿对账找到源 Episode。
        if default_result is not None and default_result.empty_extraction and all(
            wr.error is None and not wr.returned for wr in ctx.worker_results
        ):
            return []
        # 正常汇总:episode + 各 worker facts
        returned_memories = [{"id": ctx.episode_id, "memory": ctx.episode_text, "event": "ADD"}]
        for wr in ctx.worker_results:
            returned_memories.extend(wr.returned)
        # 失败显式上报:worker 级失败追加 EXTRACT_ERROR 项,区别于合法空结果
        for wr in ctx.worker_results:
            if wr.error:
                returned_memories.append({"event": "EXTRACT_ERROR", "strategy_id": wr.strategy_id, "error": wr.error})
        return returned_memories


def _record_failure(failure_store, ctx, strategy_id, stage, error_type, error_msg) -> Optional[str]:
    """将提取失败写入补偿表,不影响主流程。自身 try/except 兜底。"""
    if failure_store is None:
        return None
    try:
        filters = getattr(ctx, "filters", None) or {}
        return failure_store.record(
            episode_id=getattr(ctx, "episode_id", None),
            strategy_id=strategy_id,
            stage=stage,
            error_type=error_type,
            error_msg=str(error_msg)[:2000],
            user_id=filters.get("user_id"),
            agent_id=filters.get("agent_id"),
            run_id=filters.get("run_id"),
            observation_date=getattr(ctx, "observation_date", None),
        )
    except Exception:
        logger.exception("[pipeline] failed to record extraction failure (ignored)")
        return None


def _run_with_retries(operation_name: str, max_retries: int, func: Callable, *args, **kwargs):
    """带重试调用(episode embedding 用)。最后一次失败抛出。"""
    last_exc = None
    for attempt in range(max(1, max_retries + 1)):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_exc = e
            logger.warning("[pipeline] %s attempt %d failed: %s", operation_name, attempt + 1, e)
    raise last_exc
