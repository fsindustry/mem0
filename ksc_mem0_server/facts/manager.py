"""FactsMemory:mem0 Memory + 两步抽取(episode -> eventlog 原子事实) + PostgreSQL 历史。

继承 _KscMemoryMixin(两步抽取私有 _do_* 方法)与 Memory。override 上游
_add_to_vector_store/get/delete/delete_all/reset 为两步行为:

  - _add_to_vector_store: not infer 或 atomic_fact 关 -> 上游单步;否则两步抽取
    (PipelineContext + ExtractionPipeline.run_sync),失败登记 failure_store.record。
  - get/delete/delete_all:跨 vector_store(episode) + atomic_store(fact) 解析/级联。
  - reset:reset 两表 + 重建 extraction_pool。
  - close:释放 history + extraction_pool。

per-product 注入(由 ProductRuntime._build_facts 传入):_db_name / _history_pool /
extraction_pool / failure_store / strategy_store。
"""

import logging

from mem0.configs.base import MemoryConfig
from mem0.memory.main import Memory

from ..extraction.memory import _KscMemoryMixin, _format_observation_date
from ..storage.pg_history import PostgreSQLHistoryManager

logger = logging.getLogger(__name__)


class FactsMemory(_KscMemoryMixin, Memory):
    """事实记忆:mem0 Memory + 两步抽取 + PostgreSQL 历史。"""

    def __init__(
        self,
        config: MemoryConfig,
        history_pool,
        *,
        db_name: str | None = None,
        extraction_pool=None,
        failure_store=None,
        strategy_store=None,
    ) -> None:
        super().__init__(config)
        # per-product 注入(上游 Memory.__init__ 已建 config/vector_store/llm/embedding_model/db/collection_name)
        self._db_name = db_name
        self._history_pool = history_pool
        self.extraction_pool = extraction_pool
        self.failure_store = failure_store
        self.strategy_store = strategy_store
        # 替换 SQLite 历史为 PostgreSQL 历史(连该 product 库的共享 pool)
        self.db = PostgreSQLHistoryManager(history_pool)
        self._ksc_init()  # 建 atomic_store / scope 校验

    def _add_to_vector_store(self, messages, metadata, filters, infer, prompt=None):
        """override 上游:atomic_fact 开 -> 两步抽取(infer 只控制 Episode 是否调 LLM);否则上游单步。

        observation_date 从 metadata['observation_timestamp'] 派生(上游 OSS add 不支持 timestamp 参数,
        需调用方经 metadata 注入)。对齐上游返回 list[{id,memory,event:'ADD'}]。
        """
        obs_ts = metadata.get("observation_timestamp") if metadata else None
        obs_date = _format_observation_date(obs_ts) if obs_ts else None
        if not self._atomic_fact_enabled:
            return Memory._add_to_vector_store(self, messages, metadata, filters, infer, prompt=prompt)
        return self._do_add_to_vector_store(messages, metadata, filters, infer, observation_date=obs_date, prompt=prompt)

    def get(self, memory_id):
        return self._do_get(memory_id)

    def _delete_memory(self, memory_id, existing_memory=None, memory_type=None):
        return self._do_delete_memory(memory_id, existing_memory, memory_type)

    def delete(self, memory_id):
        return self._do_delete(memory_id)

    def delete_all(self, *, user_id=None, agent_id=None, run_id=None, **kwargs):
        return self._do_delete_all(user_id=user_id, agent_id=agent_id, run_id=run_id, **kwargs)

    def reset(self) -> None:
        """reset 两表(episode + atomic)+ history + 重建 extraction_pool。"""
        self._do_reset()
        # _do_reset 关了 extraction_pool,重建 PG history(对齐原 reset 语义)
        self.db = PostgreSQLHistoryManager(self._history_pool)

    def close(self) -> None:
        """释放资源:history manager(no-op,不关共享 pool)+ extraction_pool。vector_store 由 mem0 自管。"""
        if hasattr(self, "db") and self.db is not None:
            self.db.close()
            self.db = None
        if getattr(self, "extraction_pool", None) is not None:
            try:
                self.extraction_pool.shutdown(wait=False)
            except Exception:
                logger.warning("Failed to shutdown extraction_pool", exc_info=True)
            self.extraction_pool = None
