"""pgvector list/count 倒序分页测试(真实 PG)。

迁移自 v2.4 test_episode_list_order.py 的核心语义(356a80ec),为 feat pgvector 重写:
v2.4 用 milvus 堆排序跨批;feat pgvector 用 SQL ORDER BY created_at DESC + LIMIT/OFFSET,
天然支持,无需堆排序/回查。覆盖:单用户倒序、跨页、count、offset 越界、无序态。
"""

import uuid

import pytest

from mem0.vector_stores.pgvector import PGVector


@pytest.fixture
def store(product_pool):
    collection = f"mem0_test_list_{uuid.uuid4().hex[:8]}"
    # 用 product_pool 的连接池(指向测试 PG 5433 + 临时库),collection_pool 覆盖连接参数
    s = PGVector(
        dbname="x",
        collection_name=collection,
        embedding_model_dims=4,
        user="postgres",
        password="postgres",
        host="localhost",
        port=5433,
        diskann=False,
        hnsw=False,
        connection_pool=product_pool,
    )
    s.create_col()
    yield s
    try:
        s.delete_col()
    except Exception:
        pass


def _payload(mid, created_at, user_id="u1"):
    return {"id": mid, "data": mid, "created_at": created_at, "user_id": user_id}


def test_list_orders_single_user_by_created_at_desc(store):
    """单用户按 created_at 倒序,同时刻按 id DESC tie-break。"""
    ids = [str(uuid.uuid4()) for _ in range(4)]
    store.insert(
        vectors=[[0.1, 0.2, 0.3, 0.4]] * 4,
        payloads=[
            _payload(ids[0], "2026-01-01T09:00:00+08:00"),
            _payload(ids[1], "2026-01-01T01:00:00Z"),
            _payload(ids[2], "2026-01-01T01:00:00Z"),  # 同时刻,与 ids[1] tie
            _payload(ids[3], "2026-01-01T02:00:00Z"),
        ],
        ids=ids,
    )
    rows = store.list(filters={"user_id": "u1"}, top_k=10, offset=0, order_by="created_at")
    items = rows[0]
    # 全局倒序:09:00(+08=01:00Z) → 02:00Z → 01:00Z 两个(tie 按 id DESC)
    assert items[0].id == ids[0]
    assert items[1].id == ids[3]
    # 同时刻两个按 id DESC
    assert {items[2].id, items[3].id} == {ids[1], ids[2]}
    assert items[2].id > items[3].id


def test_list_paginates_with_offset_and_count(store):
    """分页:offset 跳过,count 给总数,跨页连续。"""
    ids = sorted([str(uuid.uuid4()) for _ in range(5)], reverse=True)
    store.insert(
        vectors=[[0.1, 0.2, 0.3, 0.4]] * 5,
        payloads=[_payload(mid, f"2026-01-0{i+1}T00:00:00Z") for i, mid in enumerate(ids)],
        ids=ids,
    )
    total = store.count(filters={"user_id": "u1"})
    assert total == 5
    page1 = store.list(filters={"user_id": "u1"}, top_k=2, offset=0, order_by="created_at")[0]
    page2 = store.list(filters={"user_id": "u1"}, top_k=2, offset=2, order_by="created_at")[0]
    assert [m.id for m in page1] == [ids[4], ids[3]]
    assert [m.id for m in page2] == [ids[2], ids[1]]


def test_list_offset_past_end_returns_empty(store):
    """offset 越界返回空,不报错。"""
    ids = [str(uuid.uuid4())]
    store.insert(vectors=[[0.1, 0.2, 0.3, 0.4]], payloads=[_payload(ids[0], "2026-01-01T00:00:00Z")], ids=ids)
    rows = store.list(filters={"user_id": "u1"}, top_k=5, offset=1, order_by="created_at")[0]
    assert rows == []


def test_list_without_order_by_preserves_natural_order_param(store):
    """order_by=None 时不加 ORDER BY(调用方不强制排序)。"""
    ids = [str(uuid.uuid4()) for _ in range(2)]
    store.insert(
        vectors=[[0.1, 0.2, 0.3, 0.4]] * 2,
        payloads=[_payload(ids[0], "2026-01-01T00:00:00Z"), _payload(ids[1], "2026-01-02T00:00:00Z")],
        ids=ids,
    )
    rows = store.list(filters={"user_id": "u1"}, top_k=10, offset=0, order_by=None)[0]
    assert {m.id for m in rows} == set(ids)


def test_count_respects_filters(store):
    ids = [str(uuid.uuid4()) for _ in range(3)]
    store.insert(
        vectors=[[0.1, 0.2, 0.3, 0.4]] * 3,
        payloads=[_payload(ids[0], "2026-01-01T00:00:00Z", "u1"), _payload(ids[1], "2026-01-02T00:00:00Z", "u2"),
                  _payload(ids[2], "2026-01-03T00:00:00Z", "u1")],
        ids=ids,
    )
    assert store.count(filters={"user_id": "u1"}) == 2
    assert store.count(filters={"user_id": "u2"}) == 1
    assert store.count() == 3
