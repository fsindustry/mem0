"""向量索引创建工具：统一处理 HNSW(≤2000 维) 与 DiskANN(>2000 维) 的选择。"""

import logging

import psycopg
from psycopg import sql

logger = logging.getLogger(__name__)
_HNSW_DIM_LIMIT = 2000


def ensure_vector_index(cur, table: str, column: str, dims: int, index_suffix: str = "emb_idx") -> None:
    index_name = f"{table}_{index_suffix}"
    if dims >= _HNSW_DIM_LIMIT:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vectorscale'")
        if cur.fetchone():
            cur.execute(
                sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} USING diskann ({})").format(
                    sql.Identifier(index_name), sql.Identifier(table), sql.Identifier(column)
                )
            )
        else:
            logger.warning("vectorscale not installed; %s(%s) dims=%d no ANN index", table, column, dims)
    else:
        cur.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} USING hnsw ({} vector_l2_ops)").format(
                sql.Identifier(index_name), sql.Identifier(table), sql.Identifier(column)
            )
        )
