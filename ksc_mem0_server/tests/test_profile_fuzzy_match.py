"""B4 profile 模糊匹配:fuzzy=true 按 user_id 子串匹配多用户,version_triples 精确取回当前版本。

迁移自 mem0_3 test_match_api 算法部分,适配 feat PG(per-product pool + pgvector)。
"""

import uuid

from ksc_mem0_server.profile import (
    ProfileStore,
    ProfileStrategyStore,
    ProfileTaskStore,
    ensure_profile_schema,
)


def _vec(dim=1536):
    return [0.1] * dim


def _seed_user(task_store, user_id, strategy_id, version):
    """在 profile_state 建记录(find_user_ids 数据源),设 version。"""
    with task_store.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO profile_state (strategy_id, user_id, version, deleted) "
                "VALUES (%s, %s, %s, 0) "
                "ON CONFLICT (strategy_id, user_id) DO UPDATE SET version = EXCLUDED.version, deleted = 0",
                (strategy_id, user_id, version),
            )
        conn.commit()


def test_find_user_ids_like_match(product_pool):
    """find_user_ids:LIKE '%q%' 模糊匹配 user_id,排除软删。"""
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    _seed_user(ts, "interviewer:alice", "default", 1)
    _seed_user(ts, "interviewer:bob", "default", 2)
    _seed_user(ts, "candidate:carol", "default", 1)

    total, triples = ts.find_user_ids("interviewer", limit=20, offset=0)
    assert total == 2
    users = {t[0] for t in triples}
    assert users == {"interviewer:alice", "interviewer:bob"}
    # triples 含 version
    assert ("interviewer:alice", "default", 1) in triples


def test_find_user_ids_excludes_deleted(product_pool):
    """软删行(deleted=1)不出现在 find_user_ids。"""
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    _seed_user(ts, "alive-user", "default", 1)
    with ts.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO profile_state (strategy_id, user_id, version, deleted) "
                "VALUES (%s, %s, %s, 1) ON CONFLICT (strategy_id, user_id) DO UPDATE SET deleted = 1",
                ("default", "deleted-user", 1),
            )
        conn.commit()
    total, triples = ts.find_user_ids("user", limit=20, offset=0)
    users = {t[0] for t in triples}
    assert "deleted-user" not in users
    assert "alive-user" in users


def test_find_user_ids_pagination(product_pool):
    """分页:limit/offset 按user_id 排序。"""
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    for i in range(5):
        _seed_user(ts, f"page-user-{i:02d}", "default", 1)
    total, page1 = ts.find_user_ids("page-user", limit=2, offset=0)
    assert total == 5
    assert len(page1) == 2
    assert page1[0][0] == "page-user-00"
    _, page2 = ts.find_user_ids("page-user", limit=2, offset=2)
    assert page2[0][0] == "page-user-02"


def test_strategy_store_find_user_ids_delegates_task_store(product_pool):
    """ProfileStrategyStore.find_user_ids 委托 task_store。"""
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    st = ProfileStrategyStore(product_pool, "p1", task_store=ts)
    _seed_user(ts, "delegate-user", "default", 3)
    total, triples = st.find_user_ids("delegate", limit=20, offset=0)
    assert total == 1
    assert triples[0] == ("delegate-user", "default", 3)


def test_profile_store_list_version_triples(product_pool):
    """ProfileStore.list + version_triples:精确命中各 user 各策略当前版本,排除历史版本。"""
    store = ProfileStore(product_pool, dims=1536)
    # user1 策略 default:v1(历史) + v2(当前)
    store.upsert(
        [str(uuid.uuid4()), str(uuid.uuid4())],
        [_vec(), _vec()],
        [
            {"user_id": "u1", "strategy_id": "default", "version": 1, "data": "旧画像"},
            {"user_id": "u1", "strategy_id": "default", "version": 2, "data": "新画像"},
        ],
    )
    # version_triples 只取 v2
    items = store.list(
        filters={"user_id": {"in": ["u1"]}},
        limit=100,
        version_triples=[("u1", "default", 2)],
    )
    assert len(items) == 1
    assert items[0]["payload"]["data"] == "新画像"
    assert items[0]["payload"]["version"] == 2


def test_profile_store_list_in_filter(product_pool):
    """_build_filter 支持 {key: {"in": [...]}} → metadata->>key = ANY(%s)。"""
    store = ProfileStore(product_pool, dims=1536)
    store.upsert(
        [str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())],
        [_vec(), _vec(), _vec()],
        [
            {"user_id": "in-a", "strategy_id": "default", "version": 1},
            {"user_id": "in-b", "strategy_id": "default", "version": 1},
            {"user_id": "in-c", "strategy_id": "default", "version": 1},
        ],
    )
    items = store.list(filters={"user_id": {"in": ["in-a", "in-c"]}}, limit=100)
    users = {i["payload"]["user_id"] for i in items}
    assert users == {"in-a", "in-c"}


def test_profile_store_list_in_empty_is_false(product_pool):
    """{key: {"in": []}} → 永假(FALSE),返回空。"""
    store = ProfileStore(product_pool, dims=1536)
    store.upsert(
        [str(uuid.uuid4())], [_vec()], [{"user_id": "solo", "strategy_id": "default", "version": 1}]
    )
    items = store.list(filters={"user_id": {"in": []}}, limit=100)
    assert items == []
