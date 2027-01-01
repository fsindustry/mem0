"""ProductRuntime:单个 product 的运行时,持有该 product 库的连接池与各子系统。

P0 仅持有 facts(FactsMemory);P1+ 追加 profile/summary/digests/shared_space/strategy/
tasks/extraction 子系统,均复用 self.pool(共享连接池)。

按 product_id 分库的落地:每个 ProductRuntime 连自己的 PG 库(mem0_{pid_normalized}),
FactsMemory 的 vector_store 由 mem0 用 MemoryConfig 创建(pgvector 指向该库)。
"""

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from mem0.configs.base import MemoryConfig

from ..config import get_settings
from ..digests import (
    DigestLeaseStore,
    DigestsFeedbackStore,
    DigestsPublisher,
    DigestsSettingsStore,
    DigestOverallHandler,
    MemBoxSealHandler,
    MemBoxStore,
    MemSceneGC,
    MemSceneStore,
    VersionChainGC,
    ensure_digests_schema,
    register_membox_handler,
    register_overall_handler,
)
from ..extraction import ExtractionFailureStore
from ..facts import FactsMemory
from ..shared_space import (
    InFlightGate,
    MemberCatalogStore,
    SharedSpaceExtractHandler,
    SharedSpacePublisher,
    SharedSpaceRegistrar,
    SharedSpaceStore,
    SharedVectorStore,
    ensure_shared_space_schema,
    make_trigger,
    register_shared_space_handler,
)
from ..profile import (
    ProfileEnqueueGate,
    ProfilePendingBuffer,
    ProfilePublisher,
    ProfileReviewer,
    ProfileRuntime,
    ProfileStore,
    ProfileStrategyStore,
    ProfileTaskStore,
    ensure_profile_schema,
    register_profile_handler,
)
from ..storage import create_pool
from ..strategy import StrategyStore
from ..summary import (
    SummaryPublisher,
    SummaryReviewer,
    SummaryRuntime,
    SummaryStrategyStore,
    SummaryTaskStore,
    SummaryVectorStore,
    ensure_summary_schema,
    register_summary_handler,
)
from .schema import init_product_schema

logger = logging.getLogger(__name__)


def _get_global_queue():
    from ..tasks.queue import GLOBAL_TASK_QUEUE

    return GLOBAL_TASK_QUEUE


class ProductRuntime:
    """单 product 运行时:连接池 + 事实记忆(+ 后续子系统)。"""

    def __init__(self, product_id: str, config_overrides: dict | None = None) -> None:
        s = get_settings()
        self.product_id = product_id
        self.db_name = s.product_db_name(product_id)
        self._config_overrides = config_overrides or {}

        # 该 product 库的共享连接池(history + P1+ 各 store 共用;pgvector 由 mem0 自建)
        self.pool = create_pool(
            s.pg_conninfo(self.db_name), min_size=s.pool_minconn, max_size=s.pool_maxconn
        )
        init_product_schema(self.pool)

        self.strategy_store = StrategyStore(self.pool, product_id)
        self.extraction_failure_store = ExtractionFailureStore(self.pool, product_id)
        ensure_profile_schema(self.pool)
        self.profile_store = ProfileStore(self.pool, dims=s.embedding_dims)
        self.profile_task_store = ProfileTaskStore(self.pool, product_id, strategy_store=self.strategy_store)
        self.profile_strategy_store = ProfileStrategyStore(
            self.pool, product_id, self.strategy_store, self.profile_task_store
        )
        self.facts = self._build_facts()
        # 系统参数热修改 cache:建表 + 种默认 + apply overrides + 启动后台 reload
        self._init_params_cache()
        self._build_profile_runtime()
        self._build_summary_runtime()
        self._build_digests_runtime()
        self._build_shared_space_runtime()
        self.sensitive = self._build_sensitive()
        self.token_metrics_store = None
        self.token_metrics_writer = None
        self.token_metrics_rollup = None
        self._build_token_metrics()
        self.monitor_metrics_store = None
        self.monitor_token_collector = None
        self.monitor_storage_collector = None
        self.access_metrics_buffer = None
        self._build_monitor()
        # input_operations:持久化原始 add 请求供会话回溯(feat 同步 add,无 durable dispatch)
        from ..input_operations import InputOperations

        self.input_operations = InputOperations(
            self.pool, product_id, memory_provider=lambda: self.facts
        )
        # trace:per-product TraceRuntime(默认禁用 TRACE_ENABLED=false,单 product 部署时启用)。
        # 多 product 下全局 _runtime 单例限制:仅首个 product 启动 trace runtime,其余跳过避免覆盖。
        from ..trace.runtime import start_trace_runtime, stop_trace_runtime

        self._trace_runtime = start_trace_runtime(self.pool, product_id) if os.getenv("TRACE_ENABLED", "false").lower() in ("true", "1", "yes", "on") else None
        self._stop_trace_runtime = stop_trace_runtime
        logger.info("ProductRuntime ready: %s -> db %s", product_id, self.db_name)

    def _build_sensitive(self):
        """per-product SensitiveRuntime(替代 mem0_3 全局 _RUNTIME 单例)。

        每个 product 独立持有自己的 SensitiveRuntime(连自己的 pool、product_id),避免
        全局单例被后安装 product 覆盖导致跨 product 串库。默认关闭(SENSITIVE_FILTER_ENABLED),
        关闭时 prepare_fields 原样返回 fields 零副作用。
        """
        import os

        from ..sensitive import SensitiveRuntime, SensitiveStore

        enabled = os.environ.get("SENSITIVE_FILTER_ENABLED", "false").lower()
        if enabled not in ("true", "false"):
            raise ValueError("Invalid sensitive filter switch")
        secret = os.environ.get("SENSITIVE_HMAC_KEY")
        env_input_max = int(os.environ.get("SENSITIVE_INPUT_MAX_BYTES", "0")) or None
        sensitive_kwargs = dict(
            enabled=enabled == "true",
            interval=float(os.environ.get("SENSITIVE_RULE_RELOAD_INTERVAL", "30")),
            config_interval=float(os.environ.get("CONFIG_RELOAD_INTERVAL", "30")),
            hmac_key=secret.encode() if secret else None,
            hmac_version=os.environ.get("SENSITIVE_HMAC_KEY_VERSION", "v1"),
        )
        if env_input_max:
            sensitive_kwargs["input_max_bytes"] = env_input_max
        runtime = SensitiveRuntime(SensitiveStore(self.pool, self.product_id), **sensitive_kwargs)
        runtime.initialize()
        return runtime

    def _build_token_metrics(self) -> None:
        """per-product token_metrics:store + writer + rollup(后台线程)。

        hooks.install() 在 app.py lifespan 全局调一次(进程级 set_usage_recorder);
        recorder 通过 contextvars product_id 路由到对应 product 的 writer。
        TOKEN_METRICS_ENABLED=false 时不初始化(零开销)。
        """
        import os

        from ..token_metrics.store import TokenMetricsStore
        from ..token_metrics.writer import TokenMetricsWriter
        from ..token_metrics.rollup import TokenMetricsRollupBuilder

        if os.environ.get("TOKEN_METRICS_ENABLED", "true").lower() not in ("1", "true", "yes", "on"):
            return
        s = get_settings()
        self.token_metrics_store = TokenMetricsStore(self.pool, self.product_id)
        self.token_metrics_writer = TokenMetricsWriter(
            self.token_metrics_store,
            queue_size=s.token_metrics_queue_size,
        )
        self.token_metrics_rollup = TokenMetricsRollupBuilder(
            self.token_metrics_store,
            interval_seconds=s.token_metrics_rollup_interval,
            lookback_seconds=s.token_metrics_rollup_lookback,
        )
        self.token_metrics_writer.start()
        self.token_metrics_rollup.start()

    def _build_monitor(self) -> None:
        """per-product monitor:monitor_metrics store + token/storage collectors + access buffer。

        MONITOR_METRICS_ENABLED=false 时不初始化。collectors 由 ProductRuntime 直接管理
        start/stop(不接 watchdog,对齐 token_metrics writer/rollup 模式)。
        """
        import os

        from ..monitor.access import AccessMetricsBuffer
        from ..monitor.collectors import StorageMetricsCollector, TokenMetricsCollector
        from ..monitor.store import MonitorMetricsStore

        if os.environ.get("MONITOR_METRICS_ENABLED", "true").lower() not in ("1", "true", "yes", "on"):
            return
        s = get_settings()
        self.monitor_metrics_store = MonitorMetricsStore(self.pool, self.product_id)
        # access buffer(内存分桶 + Timer flush 落盘)
        self.access_metrics_buffer = AccessMetricsBuffer()
        self.access_metrics_buffer.set_store(lambda: self.monitor_metrics_store)
        # token collector(查 token_usage 明细表聚合)
        if self.token_metrics_store is not None:
            self.monitor_token_collector = TokenMetricsCollector(
                self.monitor_metrics_store, self.token_metrics_store, interval_seconds=s.monitor_metrics_interval,
            )
            self.monitor_token_collector.start()
        # storage collector(查 pgvector 表大小)
        self.monitor_storage_collector = StorageMetricsCollector(
            self.monitor_metrics_store, self.pool, interval_seconds=s.monitor_metrics_interval,
        )
        self.monitor_storage_collector.start()

    def _build_shared_space_runtime(self) -> None:
        ensure_shared_space_schema(self.pool)
        s = get_settings()
        self.shared_space_store = SharedSpaceStore(self.pool, self.product_id)
        self.shared_vector_store = SharedVectorStore(self.pool, dims=s.embedding_dims)
        self.member_catalog_store = MemberCatalogStore(self.pool)
        self.shared_space_gate = InFlightGate()
        self.shared_space_trigger = make_trigger(_get_global_queue, self.shared_space_gate, self.shared_space_store, self.product_id)
        self.shared_space_registrar = SharedSpaceRegistrar(
            self.shared_space_store, lambda: self.facts, self.shared_space_trigger
        )
        self.shared_space_extract_handler = SharedSpaceExtractHandler(
            llm=self.facts.llm,
            embedding_model=self.facts.embedding_model,
            store=self.shared_space_store,
            vector_store=self.shared_vector_store,
            gate=self.shared_space_gate,
        )
        register_shared_space_handler(self.shared_space_extract_handler)
        self.shared_space_publisher = SharedSpacePublisher(self.shared_space_store, self.shared_space_trigger)

    def _build_digests_runtime(self) -> None:
        ensure_digests_schema(self.pool)
        s = get_settings()
        self.membox_store = MemBoxStore(self.pool, dims=s.embedding_dims)
        self.memscene_store = MemSceneStore(self.pool, dims=s.embedding_dims)
        self.digests_settings_store = DigestsSettingsStore(self.pool, self.product_id)
        self.digests_feedback_store = DigestsFeedbackStore(self.pool, self.product_id)
        from ..digests import MemBoxPendingQueue

        self.membox_pending_queue = MemBoxPendingQueue()
        self.membox_seal_handler = MemBoxSealHandler(
            llm=self.facts.llm,
            embedding_model=self.facts.embedding_model,
            membox_store=self.membox_store,
            pending_queue=self.membox_pending_queue,
        )
        register_membox_handler(
            self.facts.llm, self.facts.embedding_model, self.membox_store, self.membox_pending_queue
        )
        self.digests_overall_handler = DigestOverallHandler(
            llm=self.facts.llm,
            embedding_model=self.facts.embedding_model,
            membox_store=self.membox_store,
            memscene_store=self.memscene_store,
            settings_store=self.digests_settings_store,
            pending_queue=self.membox_pending_queue,
        )
        register_overall_handler(self.digests_overall_handler)
        # 全局单 leader 租约:多实例部署开启(默认关闭,单实例/测试 None 直跑无协调)。
        # 开启时建租约表 + 启心跳线程抢主,daemon/gc/version_chain_gc 的 run_forever 与 /aggregate
        # 端点据此 is_leader 串行,非 leader 跳过/503。
        if s.digests_leader_lease_enabled:
            self.digests_lease = DigestLeaseStore(self.pool, enabled=True)
            self.digests_lease.start_heartbeat()
        else:
            self.digests_lease = None
        self.digests_publisher = DigestsPublisher(
            self.membox_pending_queue, self.product_id, lease=self.digests_lease
        )
        self.memscene_gc = MemSceneGC(
            self.membox_store, self.memscene_store, settings_store=self.digests_settings_store, lease=self.digests_lease
        )
        self.version_chain_gc = VersionChainGC(
            self.digests_settings_store,
            self.memscene_store,
            retention_days=s.digests_version_chain_retention_days,
            lease=self.digests_lease,
        )

    def _build_summary_runtime(self) -> None:
        ensure_summary_schema(self.pool)
        self.summary_store = SummaryVectorStore(self.pool, dims=get_settings().embedding_dims)
        self.summary_strategy_store = SummaryStrategyStore(self.pool, self.product_id, self.strategy_store)
        self.summary_task_store = SummaryTaskStore(self.pool, self.product_id)
        reviewer = SummaryReviewer(
            llm=self.facts.llm,
            embedding_model=self.facts.embedding_model,
            summary_store=self.summary_store,
            strategy_store=self.summary_strategy_store,
        )
        self.summary_runtime = SummaryRuntime(
            self.summary_task_store, self.summary_store, self.summary_strategy_store, reviewer
        )
        self.summary_publisher = SummaryPublisher(
            self.summary_task_store, _get_global_queue(), self.product_id,
            enabled_check=lambda: getattr(self.facts.config, "summary_enabled", True),
        )
        register_summary_handler(self.summary_runtime)

    def _build_profile_runtime(self) -> None:
        """实例化画像生成闭环 + 注册 handler。LLM/embedder 复用 facts 的 mem0 实例。"""
        reviewer = ProfileReviewer(
            llm=self.facts.llm,
            embedding_model=self.facts.embedding_model,
            profile_store=self.profile_store,
            strategy_store=self.profile_strategy_store,
            config=self.facts.config,
        )
        self.profile_runtime = ProfileRuntime(
            self.profile_task_store, self.profile_store, self.strategy_store, reviewer
        )
        # 注入 policies() 默认策略解析依赖(读 config.profile_default_strategy + 复用
        # ProfileStrategyStore.get_default_strategy_prompt,与 review 默认分支同源)。
        self.profile_task_store.memory_provider = lambda: self.facts
        self.profile_task_store.profile_strategy_store = self.profile_strategy_store
        self.profile_gate = ProfileEnqueueGate()
        self.profile_buffer = ProfilePendingBuffer()
        self.profile_publisher = ProfilePublisher(
            self.profile_task_store, self.profile_gate, _get_global_queue(), self.product_id,
            enabled_check=lambda: getattr(self.facts.config, "profile_enabled", True),
        )
        register_profile_handler(self.profile_runtime, self.profile_gate, self.profile_buffer)

    def trigger_summary(self, user_id: str, run_id: str, inputs: list) -> str:
        """触发摘要生成:登记就绪事件。"""
        return self.summary_runtime.trigger(user_id, run_id, inputs)

    def trigger_profile(self, user_id: str, strategy_id: str, inputs: list) -> str:
        """事实记忆 add 后触发画像:登记就绪事件 + 标记 buffer(供 publisher 入队)。"""
        self.profile_buffer.mark_new(user_id)
        return self.profile_runtime.trigger(user_id, strategy_id, inputs)

    def get_fact_prompt(self) -> Optional[str]:
        """事实记忆 add 的 custom_instructions:global 策略合并 prompt(惰性刷新)。

        每次 add 前惰性 check_and_reload(轻量 SELECT revision),取 global 策略
        合并 prompt 注入 mem0 add 的 custom_instructions 插槽;无 global 策略返回 None。
        """
        self.strategy_store.check_and_reload()
        merged = self.strategy_store.get_merged_prompt()
        return merged or None

    def _build_facts(self) -> FactsMemory:
        s = get_settings()
        cfg = {
            "version": "v1.1",
            "vector_store": {
                "provider": "pgvector",
                "config": {
                    "host": s.pg_host,
                    "port": s.pg_port,
                    "dbname": self.db_name,
                    "user": s.pg_user,
                    "password": s.pg_password,
                    "collection_name": s.collection_facts,
                    "embedding_model_dims": s.embedding_dims,
                },
            },
            "llm": {
                "provider": s.llm_provider,
                "config": {"api_key": s.openai_api_key, "temperature": s.llm_temperature, "model": s.llm_model},
            },
            "embedder": {
                "provider": s.embedder_provider,
                "config": {"api_key": s.openai_api_key, "model": s.embedder_model},
            },
            # mem0 super().__init__ 会建一个 SQLiteManager;设 :memory: 使其落在内存,
            # 随即被 FactsMemory 替换为 PostgreSQLHistoryManager,不留无用文件。
            "history_db_path": ":memory:",
            # 两步抽取配置(从环境变量经 MemoryConfig 读取,显式注入以便测试覆盖)
            "atomic_fact": os.environ.get("ATOMIC_FACT", "true").lower() in ("1", "true", "yes", "on"),
            "search_scope": os.environ.get("SEARCH_SCOPE", "episode"),
            "extraction_retries": int(os.environ.get("EXTRACTION_RETRIES", "2")),
            "store_raw_input": os.environ.get("STORE_RAW_INPUT", "true").lower() in ("1", "true", "yes", "on"),
            "extraction_max_workers": int(os.environ.get("EXTRACTION_MAX_WORKERS", "4")),
        }
        custom_instructions = self._config_overrides.get("custom_instructions")
        if custom_instructions:
            cfg["custom_instructions"] = custom_instructions
        config = MemoryConfig(**cfg)
        extraction_pool = ThreadPoolExecutor(
            max_workers=config.extraction_max_workers, thread_name_prefix=f"extract-{self.product_id}"
        )
        return FactsMemory(
            config,
            self.pool,
            db_name=self.db_name,
            extraction_pool=extraction_pool,
            failure_store=self.extraction_failure_store,
            strategy_store=self.strategy_store,
        )

    def _init_params_cache(self) -> None:
        """初始化系统参数热修改 cache:建表 + 种默认 + apply overrides + 启动后台 reload。

        必须在 _build_facts 之后调用(setattr 到 facts.config)。与 sensitive settings
        共用 mem0_config 表但 key 集合不重叠,互不干扰。
        """
        from .params import PARAM_DEFAULTS, apply_overrides
        from ..runtime_settings import ProductConfigCache, ProductConfigStore

        store = ProductConfigStore(self.pool, self.product_id)
        self.params_cache = ProductConfigCache(
            store, PARAM_DEFAULTS, interval=30, on_change=self._on_params_changed
        )
        self.params_cache.initialize()
        # 后台 30s reload:其他 worker PUT 后本进程自动同步(on_change 回调 setattr)
        self.params_cache.start()
        # 从持久化 override 恢复到 facts.config(重启不丢)
        apply_overrides(self.facts.config, self.params_cache)

    def _on_params_changed(self, changed: dict) -> None:
        """cache reload 检测到远端变更时,setattr 到 facts.config 同步本进程。"""
        from .params import PARAM_BY_KEY

        for key, entry in changed.items():
            if PARAM_BY_KEY.get(key) is not None:
                try:
                    setattr(self.facts.config, key, entry.value)
                except Exception:
                    logger.warning("params reload setattr failed: %s=%r", key, entry.value)

    def close(self) -> None:
        try:
            if self.monitor_token_collector is not None:
                self.monitor_token_collector.stop()
                self.monitor_token_collector.join(2)
        except Exception:
            logger.exception("monitor token collector stop failed: %s", self.product_id)
        try:
            if self.monitor_storage_collector is not None:
                self.monitor_storage_collector.stop()
                self.monitor_storage_collector.join(2)
        except Exception:
            logger.exception("monitor storage collector stop failed: %s", self.product_id)
        try:
            if self.access_metrics_buffer is not None:
                self.access_metrics_buffer.stop()
        except Exception:
            logger.exception("access metrics buffer stop failed: %s", self.product_id)
        try:
            if self.token_metrics_writer is not None:
                self.token_metrics_writer.stop()
                self.token_metrics_writer.join(2)
        except Exception:
            logger.exception("token_metrics writer stop failed: %s", self.product_id)
        try:
            if self.token_metrics_rollup is not None:
                self.token_metrics_rollup.stop()
                self.token_metrics_rollup.join(2)
        except Exception:
            logger.exception("token_metrics rollup stop failed: %s", self.product_id)
        try:
            if self.digests_lease is not None:
                self.digests_lease.stop_heartbeat()
                self.digests_lease.release()
        except Exception:
            logger.exception("Digest lease release failed: %s", self.product_id)
        try:
            if self._trace_runtime is not None:
                self._stop_trace_runtime()
        except Exception:
            logger.exception("Trace runtime stop failed: %s", self.product_id)
        for rt_name, rt in (("profile", getattr(self, "profile_runtime", None)),
                            ("summary", getattr(self, "summary_runtime", None))):
            try:
                if rt is not None and getattr(rt, "lease_renewer", None) is not None:
                    rt.lease_renewer.join(2)
            except Exception:
                logger.exception("%s lease renewer stop failed: %s", rt_name, self.product_id)
        try:
            if getattr(self, "params_cache", None) is not None:
                self.params_cache.stop()
                self.params_cache.join(2)
        except Exception:
            logger.exception("params_cache stop failed: %s", self.product_id)
        try:
            if self.facts:
                self.facts.close()
        finally:
            self.pool.close()
            logger.info("ProductRuntime closed: %s", self.product_id)
