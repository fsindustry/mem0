"""高维向量(≥2000)DiskANN 端到端验证。

pgvector 的 HNSW/ivfflat 索引限制 2000 维;高维模型(如 qwen3-embedding-8b 4096 维)
必须用 DiskANN(vectorscale 扩展)。本测试验证:
  1. 高维向量表能成功创建(不报 2000 维限制错误);
  2. 向量表上建的是 DiskANN 索引而非 HNSW;
  3. 高维向量的 insert + 相似度检索正常工作;
  4. 低维(≤2000)仍用 HNSW(回归保护)。

依赖:测试 PG 需装 vectorscale 扩展(docker-compose pgvector/pgvector:pg16 已含)。
"""

import pytest
import psycopg
from psycopg import sql

from ksc_mem0_server.vectors.index_util import ensure_vector_index, _HNSW_DIM_LIMIT


@pytest.fixture
def clean_product_db(pg_settings):
    """提供一个独立 product 库,测试后清理。"""
    import uuid

    dbname = f"mem0_test_hd_{uuid.uuid4().hex[:8]}"
    s = pg_settings
    conninfo = f"postgresql://{s.pg_user}:{s.pg_password}@{s.pg_host}:{s.pg_port}/{dbname}"
    # 建库
    with psycopg.connect(
        f"postgresql://{s.pg_user}:{s.pg_password}@{s.pg_host}:{s.pg_port}/{s.maintenance_db}",
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    # 建扩展
    with psycopg.connect(conninfo, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
            cur.execute("CREATE EXTENSION IF NOT EXISTS vectorscale")
    yield dbname, conninfo
    # 清理
    with psycopg.connect(
        f"postgresql://{s.pg_user}:{s.pg_password}@{s.pg_host}:{s.pg_port}/{s.maintenance_db}",
        autocommit=True,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))


def _index_type(cur, table: str) -> str:
    """查询表上向量索引的实际类型(hnsw/diskann/ivfflat)。"""
    cur.execute(
        """
        SELECT am.amname FROM pg_class c
        JOIN pg_index i ON i.indexrelid = c.oid
        JOIN pg_am am ON am.oid = c.relam
        JOIN pg_class t ON t.oid = i.indrelid
        WHERE t.relname = %s AND c.relname LIKE '%%_emb_idx' OR c.relname LIKE '%%_diskann_idx'
        """,
        (table,),
    )
    rows = cur.fetchall()
    return rows[0][0] if rows else "none"


def test_high_dim_diskann_index_created(clean_product_db):
    """高维(4096)向量表建 DiskANN 索引,不报 2000 维限制。"""
    dbname, conninfo = clean_product_db
    with psycopg.connect(conninfo) as conn:
        with conn.cursor() as cur:
            # 建表
            cur.execute(
                sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, embedding vector({}), metadata jsonb)").format(
                    sql.Identifier("mem0_test"), sql.Literal(4096)
                )
            )
            # 建索引(应走 DiskANN 分支)
            ensure_vector_index(cur, "mem0_test", "embedding", 4096)
            conn.commit()
            # 验证索引类型是 diskann
            cur.execute(
                """
                SELECT am.amname FROM pg_class c
                JOIN pg_am am ON am.oid = c.relam
                WHERE c.relname = 'mem0_test_emb_idx'
                """
            )
            row = cur.fetchone()
            assert row is not None, "索引未创建"
            assert row[0] == "diskann", f"高维应建 diskann,实际 {row[0]}"


def test_low_dim_hnsw_index_regression(clean_product_db):
    """低维(1024)仍用 HNSW(回归保护)。"""
    dbname, conninfo = clean_product_db
    with psycopg.connect(conninfo) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, embedding vector({}), metadata jsonb)").format(
                    sql.Identifier("mem0_low"), sql.Literal(1024)
                )
            )
            ensure_vector_index(cur, "mem0_low", "embedding", 1024)
            conn.commit()
            cur.execute(
                "SELECT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam WHERE c.relname = 'mem0_low_emb_idx'"
            )
            row = cur.fetchone()
            assert row is not None, "索引未创建"
            assert row[0] == "hnsw", f"低维应建 hnsw,实际 {row[0]}"


def test_high_dim_insert_and_search(clean_product_db):
    """高维向量 insert + L2 相似度检索正常工作。"""
    dbname, conninfo = clean_product_db
    with psycopg.connect(conninfo) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("CREATE TABLE {} (id text PRIMARY KEY, embedding vector({}), metadata jsonb)").format(
                    sql.Identifier("mem0_search"), sql.Literal(4096)
                )
            )
            ensure_vector_index(cur, "mem0_search", "embedding", 4096)
            conn.commit()
            # 插入 3 条向量(简单模式:第 1 维区分)
            import json

            for i in range(3):
                vec = [float(i)] + [0.0] * 4095
                cur.execute(
                    sql.SQL("INSERT INTO {} (id, embedding, metadata) VALUES (%s, %s, %s)").format(
                        sql.Identifier("mem0_search")
                    ),
                    (f"v{i}", str(vec), json.dumps({"idx": i})),
                )
            conn.commit()
            # 查询最相似(与 v0 接近)
            query_vec = [0.5] + [0.0] * 4095
            cur.execute(
                sql.SQL("SELECT id FROM {} ORDER BY embedding <-> %s LIMIT 1").format(
                    sql.Identifier("mem0_search")
                ),
                (str(query_vec),),
            )
            row = cur.fetchone()
            assert row is not None, "查询无结果"
            assert row[0] == "v0", f"最相似应为 v0,实际 {row[0]}"


def test_dim_limit_constant():
    """HNSW 维度限制常量正确。"""
    assert _HNSW_DIM_LIMIT == 2000
