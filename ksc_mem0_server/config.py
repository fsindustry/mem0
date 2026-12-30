"""服务配置:环境变量读取,集中管理连接、模型、鉴权与分库参数。

设计为"env 唯一来源"(P0);后续可叠加 config.yaml 补默认(参考 release-v2.2
ksc-mem0/mem0_server/config_loader.py 的"yaml 补默认、env 优先"模式)。
"""

import os
from dataclasses import dataclass, field

from .table_naming import normalize_table_suffix


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    """全局服务配置(单例,进程内只读)。"""

    # --- PostgreSQL 实例(承载应用库 + 所有 product 库) ---
    pg_host: str = field(default_factory=lambda: os.environ.get("POSTGRES_HOST", "localhost"))
    pg_port: int = field(default_factory=lambda: _env_int("POSTGRES_PORT", 5432))
    pg_user: str = field(default_factory=lambda: os.environ.get("POSTGRES_USER", "postgres"))
    pg_password: str = field(default_factory=lambda: os.environ.get("POSTGRES_PASSWORD", "postgres"))
    # 应用库(用户/鉴权/产品登记/配置)
    app_db_name: str = field(default_factory=lambda: os.environ.get("APP_DB_NAME", "mem0_app"))
    # product 库命名:前缀 + product_id(其中 '-' -> '_')
    product_db_prefix: str = field(default_factory=lambda: os.environ.get("PRODUCT_DB_PREFIX", "mem0_"))
    # 默认 maintenance 库(用于 CREATE DATABASE,PG 无 IF NOT EXISTS,需先连一个库)
    maintenance_db: str = field(default_factory=lambda: os.environ.get("MAINTENANCE_DB", "postgres"))

    # --- 连接池 ---
    pool_minconn: int = field(default_factory=lambda: _env_int("PG_POOL_MINCONN", 1))
    pool_maxconn: int = field(default_factory=lambda: _env_int("PG_POOL_MAXCONN", 5))

    # --- LLM / Embedder(mem0 provider 配置) ---
    openai_api_key: str | None = field(default_factory=lambda: os.environ.get("OPENAI_API_KEY"))
    llm_provider: str = field(default_factory=lambda: os.environ.get("MEM0_LLM_PROVIDER", "openai"))
    llm_model: str = field(default_factory=lambda: os.environ.get("MEM0_LLM_MODEL", "gpt-4.1-nano-2025-04-14"))
    llm_temperature: float = field(default_factory=lambda: float(os.environ.get("MEM0_LLM_TEMPERATURE", "0.2")))
    embedder_provider: str = field(default_factory=lambda: os.environ.get("MEM0_EMBEDDER_PROVIDER", "openai"))
    embedder_model: str = field(default_factory=lambda: os.environ.get("MEM0_EMBEDDER_MODEL", "text-embedding-3-small"))
    embedding_dims: int = field(default_factory=lambda: _env_int("EMBEDDING_DIMS", 1536))

    # --- 向量 collection 命名(每库内固定 6 张 pgvector 表) ---
    collection_facts: str = field(default_factory=lambda: os.environ.get("COLLECTION_FACTS", "mem0"))
    collection_profile: str = field(default_factory=lambda: os.environ.get("COLLECTION_PROFILE", "mem0_profile"))
    collection_summary: str = field(default_factory=lambda: os.environ.get("COLLECTION_SUMMARY", "mem0_summary"))
    collection_membox: str = field(default_factory=lambda: os.environ.get("COLLECTION_MEMBOX", "mem0_membox"))
    collection_memscene: str = field(default_factory=lambda: os.environ.get("COLLECTION_MEMSCENE", "mem0_memscene"))
    collection_shared: str = field(default_factory=lambda: os.environ.get("COLLECTION_SHARED", "mem0_shared"))

    # --- 鉴权 ---
    auth_disabled: bool = field(default_factory=lambda: _env_bool("AUTH_DISABLED", False))
    admin_api_key: str | None = field(default_factory=lambda: os.environ.get("ADMIN_API_KEY"))

    # --- 服务 ---
    host: str = field(default_factory=lambda: os.environ.get("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8000))

    # --- Dashboard / 静态前端 ---
    # 内置管理界面开关:开启且 static 目录存在时,FastAPI catch-all 托管前端 SPA。
    dashboard_enabled: bool = field(default_factory=lambda: _env_bool("DASHBOARD_ENABLED", True))
    # 前端构建产物目录(相对 ksc_mem0_server 包目录解析,默认 static/)。
    dashboard_static_dir: str = field(default_factory=lambda: os.environ.get("DASHBOARD_STATIC_DIR", "static"))

    # --- digests ---
    # digest 全局单 leader 租约开关:多实例部署开启,单实例/测试关闭(默认 False,回退无协调)。
    digests_leader_lease_enabled: bool = field(default_factory=lambda: _env_bool("DIGESTS_LEADER_LEASE_ENABLED", False))
    # 版本链裁剪保留天数(<=0 禁用)。VersionChainGC 按 owner 裁剪超期 COMPLETED 链项。
    digests_version_chain_retention_days: int = field(default_factory=lambda: _env_int("DIGESTS_VERSION_CHAIN_RETENTION_DAYS", 7))

    # --- extraction compensation scanner(全局单例) ---
    # 补偿扫描开关:关闭则 scanner 不做周期补偿(手动触发仍可)。
    extraction_compensation_enabled: bool = field(default_factory=lambda: _env_bool("EXTRACTION_COMPENSATION_ENABLED", True))
    # 扫描间隔(秒)。
    extraction_compensation_interval_seconds: int = field(default_factory=lambda: _env_int("EXTRACTION_COMPENSATION_INTERVAL_SECONDS", 30))
    # 单 product 单轮分页大小 + 单轮总处理上限(batch * 4)。
    extraction_compensation_batch_size: int = field(default_factory=lambda: _env_int("EXTRACTION_COMPENSATION_BATCH_SIZE", 50))
    # 最大重试次数,超过转 DEAD 死信。
    extraction_compensation_max_retry: int = field(default_factory=lambda: _env_int("EXTRACTION_COMPENSATION_MAX_RETRY", 5))
    # 扫描回看窗口(小时),仅扫近期 PENDING 防每轮重扫历史积压(<=0 不限)。
    extraction_compensation_lookback_hours: int = field(default_factory=lambda: _env_int("EXTRACTION_COMPENSATION_LOOKBACK_HOURS", 48))

    # --- token_metrics(token 用量计量) ---
    token_metrics_enabled: bool = field(default_factory=lambda: _env_bool("TOKEN_METRICS_ENABLED", True))
    token_metrics_queue_size: int = field(default_factory=lambda: _env_int("TOKEN_METRICS_QUEUE_SIZE", 10000))
    token_metrics_rollup_interval: float = field(default_factory=lambda: float(os.environ.get("TOKEN_METRICS_ROLLUP_INTERVAL", "15")))
    token_metrics_rollup_lookback: int = field(default_factory=lambda: _env_int("TOKEN_METRICS_ROLLUP_LOOKBACK", 300))

    # --- monitor 指标(token/access/storage 采集+查询) ---
    monitor_metrics_enabled: bool = field(default_factory=lambda: _env_bool("MONITOR_METRICS_ENABLED", True))
    monitor_metrics_interval: float = field(default_factory=lambda: float(os.environ.get("MONITOR_METRICS_INTERVAL", "600")))

    def pg_conninfo(self, dbname: str, *, sslmode: str | None = None) -> str:
        """构造 psycopg3 conninfo 字符串。"""
        conninfo = f"postgresql://{self.pg_user}:{self.pg_password}@{self.pg_host}:{self.pg_port}/{dbname}"
        if sslmode:
            conninfo += f"?sslmode={sslmode}"
        return conninfo

    def product_db_name(self, product_id: str) -> str:
        """product_id -> 库名:前缀 + product_id 中 '-' 转为 '_'。"""
        return f"{self.product_db_prefix}{normalize_table_suffix(product_id)}"


_settings: Settings | None = None


def get_settings() -> Settings:
    """全局 Settings 单例(惰性,便于测试 monkeypatch 环境变量后重建)。"""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """测试用:清空缓存,使下次 get_settings() 重新读取环境变量。"""
    global _settings
    _settings = None
