"""共享表名归一化工具。

迁移自 mem0_3 table_naming.py(仅 normalize_table_suffix,剥离 MySQL rename_legacy_table)。
feat 分库不分表:每个 product 独立 PG 库(mem0_{suffix}),库内表名固定无后缀,
但部分按 product 分表的 store(monitor_metrics/token_usage/trace/extraction_failures)
仍需 product_id → 合法表名后缀的归一化(连字符→下划线)。
"""


def normalize_table_suffix(product_id: str) -> str:
    """product_id → 合法 SQL 标识符后缀(连字符→下划线,空值→default)。"""
    return (product_id or "default").replace("-", "_")
