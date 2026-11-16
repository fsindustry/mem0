"""Sensitive schema:rule 表 + record 表(PostgreSQL 版)。

迁移自参考库 release-v2.3 ksc-mem0/mem0_server/sensitive/schema.py,改造:
  - MySQL → PostgreSQL(反引号去、TINYINT→SMALLINT、JSON→JSONB、MEDIUMTEXT→TEXT、
    DATETIME(6)→TIMESTAMP(3)、INT→INTEGER、ON UPDATE 移除由应用层维护 updated_at)
  - 按 product_id 分库:表名固定(去 `_{pid}` 后缀),每 product 独立库
  - check_schema 简化:不再逐列类型/索引校验(对齐 feat ensure_table 惯例,靠建表幂等保证存在)

仅创建;不兼容的存量表应在迁移脚本里处理,启动时不做 ALTER(避免锁)。
"""

import re

from ksc_mem0_server.runtime_settings import validate_product_id

_RULES_TABLE = "mem0_sensitive_rules"
_RECORDS_TABLE = "mem0_sensitive_records"

RULES_DDL = f"""
CREATE TABLE IF NOT EXISTS {_RULES_TABLE} (
    rule_id           VARCHAR(32) PRIMARY KEY,
    product_id        VARCHAR(64) NOT NULL,
    parent_id         VARCHAR(32),
    name              VARCHAR(128) NOT NULL,
    kind              VARCHAR(8) NOT NULL,
    coverage          VARCHAR(8) NOT NULL,
    executable        SMALLINT NOT NULL,
    group_level       VARCHAR(16) NOT NULL,
    pattern           TEXT,
    fullmatch_pattern TEXT,
    field_pattern     TEXT,
    scanner           VARCHAR(32) NOT NULL,
    validator         VARCHAR(32) NOT NULL,
    renderer          VARCHAR(32) NOT NULL,
    replace_strategy  VARCHAR(16) NOT NULL,
    replacement       VARCHAR(255) NOT NULL,
    description       TEXT NOT NULL,
    status            SMALLINT NOT NULL DEFAULT 1,
    retired           SMALLINT NOT NULL DEFAULT 0,
    sort_order        INTEGER NOT NULL,
    definition_version VARCHAR(64) NOT NULL,
    created_at        TIMESTAMP(3) WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    updated_at        TIMESTAMP(3) WITHOUT TIME ZONE NOT NULL DEFAULT now()
)
"""

RECORDS_DDL = f"""
CREATE TABLE IF NOT EXISTS {_RECORDS_TABLE} (
    record_id          VARCHAR(36) PRIMARY KEY,
    request_id         VARCHAR(36) NOT NULL,
    product_id         VARCHAR(64) NOT NULL,
    source             VARCHAR(16) NOT NULL,
    scope_user_id      VARCHAR(255),
    scope_agent_id     VARCHAR(255),
    scope_run_id       VARCHAR(255),
    runtime_id         VARCHAR(36),
    config_revision    BIGINT,
    rules_revision     CHAR(64),
    policy_version     CHAR(64),
    ruleset_version    VARCHAR(64),
    policy_rules       JSONB,
    event_id           VARCHAR(36),
    operation_id       VARCHAR(36),
    task_id            VARCHAR(36),
    scope_space_id     VARCHAR(64),
    sanitized_context  TEXT,
    hit_spans          JSONB,
    hit_rules          JSONB,
    total_hits         INTEGER NOT NULL DEFAULT 0,
    status             VARCHAR(16) NOT NULL,
    error_code         VARCHAR(64),
    error              VARCHAR(255),
    related_targets    JSONB,
    association_status VARCHAR(16) NOT NULL DEFAULT 'UNKNOWN',
    latency_ms         INTEGER,
    created_at         TIMESTAMP(3) WITHOUT TIME ZONE NOT NULL DEFAULT now()
)
"""

RULES_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_sensitive_rules_status "
    f"ON {_RULES_TABLE} (retired, status, sort_order)",
]
RECORDS_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_sensitive_records_created "
    f"ON {_RECORDS_TABLE} (created_at, record_id)",
    "CREATE INDEX IF NOT EXISTS idx_sensitive_records_source_status "
    f"ON {_RECORDS_TABLE} (source, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_sensitive_records_event "
    f"ON {_RECORDS_TABLE} (event_id)",
    "CREATE INDEX IF NOT EXISTS idx_sensitive_records_operation "
    f"ON {_RECORDS_TABLE} (operation_id)",
    "CREATE INDEX IF NOT EXISTS idx_sensitive_records_task "
    f"ON {_RECORDS_TABLE} (task_id)",
]

# 与 mem0_3 COLUMNS 对齐,供 store 的 LIMIT 0 列存在性探测(保证 select * 列序可读)。
RULES_COLUMNS = (
    "rule_id",
    "product_id",
    "parent_id",
    "name",
    "kind",
    "coverage",
    "executable",
    "group_level",
    "pattern",
    "fullmatch_pattern",
    "field_pattern",
    "scanner",
    "validator",
    "renderer",
    "replace_strategy",
    "replacement",
    "description",
    "status",
    "retired",
    "sort_order",
    "definition_version",
    "created_at",
    "updated_at",
)
RECORDS_COLUMNS = (
    "record_id",
    "request_id",
    "product_id",
    "source",
    "scope_user_id",
    "scope_agent_id",
    "scope_run_id",
    "runtime_id",
    "config_revision",
    "rules_revision",
    "policy_version",
    "ruleset_version",
    "policy_rules",
    "event_id",
    "operation_id",
    "task_id",
    "scope_space_id",
    "sanitized_context",
    "hit_spans",
    "hit_rules",
    "total_hits",
    "status",
    "error_code",
    "error",
    "related_targets",
    "association_status",
    "latency_ms",
    "created_at",
)
COLUMNS = (RULES_COLUMNS, RECORDS_COLUMNS)

TABLES = (_RULES_TABLE, _RECORDS_TABLE)


def schema_sql(product_id: str) -> tuple[str, ...]:
    """返回建表 + 建索引 DDL 序列(供 store.initialize 顺序执行)。"""
    validate_product_id(product_id)
    return (RULES_DDL, *RULES_INDEXES, RECORDS_DDL, *RECORDS_INDEXES)


def check_schema(cur, tables) -> None:
    """启动时轻量校验:仅确认表存在且关键列齐全(不验证类型,对齐 feat 惯例)。

    pg 版不做 MySQL 那套逐列类型/索引序校验——存量库升级由 alembic 负责,
    启动期不做 ALTER(避免锁)。缺列在此处只记日志不修(避免与 ensure_table 重复)。
    """
    for table, expected_cols in zip(tables, COLUMNS):
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s",
            (table,),
        )
        existing = {r[0] for r in cur.fetchall()}
        missing = [c for c in expected_cols if c not in existing]
        if missing:
            raise ValueError(f"Sensitive schema columns missing in {table}: {missing}")


# 保留正则工具供向后兼容(mem0_3 DDL 解析在 pg 版不再使用,但保留以免 import 断裂)。
_DDL_COLUMN_RE = re.compile(r"^    ([a-z_]+) ([A-Z]+)", re.MULTILINE)
