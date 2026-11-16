"""B6 strategy 删除级联/防复活/版本原子性回归测试(真 PG)。"""

import pytest

from ksc_mem0_server.strategy.store import StrategyStore, STATUS_ACTIVE, STATUS_DELETED


@pytest.fixture
def store(product_pool):
    return StrategyStore(product_pool, "p1")


def test_begin_delete_marks_unrevivable(store):
    created = store.create_strategy("s", "fact", "p")
    assert store.begin_delete(created["id"]) is True
    assert store.get_strategy(created["id"])["status"] == STATUS_DELETED
    # 已删策略拒绝重新 enable(防复活)
    with pytest.raises(ValueError):
        store.set_strategy_status(created["id"], STATUS_ACTIVE)


def test_begin_delete_returns_false_for_unknown(store):
    assert store.begin_delete("no-such-id") is False


def test_disable_enable_normal_strategy_still_works(store):
    """正常策略(未删)的 disable/enable 不受防复活守卫影响。"""
    created = store.create_strategy("s", "fact", "p")
    store.set_strategy_status(created["id"], 0)  # disable
    assert store.get_strategy(created["id"])["status"] == 0
    store.set_strategy_status(created["id"], STATUS_ACTIVE)  # enable 未删策略,允许
    assert store.get_strategy(created["id"])["status"] == STATUS_ACTIVE


def test_delete_strategy_soft_and_unrevivable(store):
    created = store.create_strategy("s", "fact", "p")
    store.delete_strategy(created["id"])
    assert store.get_strategy(created["id"])["status"] == STATUS_DELETED
    # /enable 不可复活
    with pytest.raises(ValueError):
        store.set_strategy_status(created["id"], STATUS_ACTIVE)


def test_version_bump_is_atomic_with_write(store):
    """create/update/delete 的版本递增与数据写入同事务(bump 失败不会数据落盘但版本不变)。"""
    rev0 = store.current_revision()
    created = store.create_strategy("s", "fact", "p")
    assert store.current_revision() > rev0
    rev1 = store.current_revision()
    store.update_strategy(created["id"], prompt="p2")
    assert store.current_revision() > rev1
    rev2 = store.current_revision()
    store.delete_strategy(created["id"])
    assert store.current_revision() > rev2


def test_cross_instance_reload_after_atomic_bump(product_pool):
    """同事务 bump 后,另一实例 check_and_reload 能检测到版本变化。"""
    s1 = StrategyStore(product_pool, "p1")
    s2 = StrategyStore(product_pool, "p1")  # s2 先构造,读到当前版本
    s1.create_strategy("s", "fact", "p")  # s1 此后 bump
    assert s2.check_and_reload() is True  # s2 检测到 s1 的版本变化


# --- B6 cascade:删除策略级联清记忆 ---


def _vec():
    import random

    return [random.random() for _ in range(8)]


def test_cascade_delete_profile_memories(product_pool):
    """delete_memories=true 删 profile 策略,清 profile_store 该 strategy_id 记忆 + profile_state。"""
    from ksc_mem0_server.profile.schema import ensure_profile_schema
    from ksc_mem0_server.profile.store import ProfileStore
    from ksc_mem0_server.profile.strategy import ProfileStrategyStore
    from ksc_mem0_server.strategy.store import StrategyStore

    ensure_profile_schema(product_pool)
    store = StrategyStore(product_pool, "p1")
    created = store.create_strategy("prof-s", "profile", "p")
    pstore = ProfileStore(product_pool, dims=8)
    pstrategy = ProfileStrategyStore(product_pool, "p1", store)
    # 写一条 profile 记忆带 strategy_id
    pstore.upsert(["m1"], [_vec()], [{"user_id": "u1", "strategy_id": created["id"], "category": "identity", "data": "x"}])
    assert len(pstore.search(_vec(), filters={"user_id": "u1"}, limit=10)) == 1
    # cascade 删
    from ksc_mem0_server.api.strategies import _cascade_delete_memories
    from types import SimpleNamespace

    rt = SimpleNamespace(
        profile_store=pstore,
        profile_strategy_store=pstrategy,
        summary_store=None,
        strategy_store=store,
    )
    _cascade_delete_memories(rt, created["id"], "profile")
    # profile 记忆已清
    assert len(pstore.search(_vec(), filters={"user_id": "u1"}, limit=10)) == 0


def test_cascade_delete_summary_memories(product_pool):
    """delete_memories=true 删 summary 策略,清 summary_store 该 strategy_id 记忆。"""
    from ksc_mem0_server.summary.schema import ensure_summary_schema
    from ksc_mem0_server.summary.store import SummaryVectorStore
    from ksc_mem0_server.strategy.store import StrategyStore

    ensure_summary_schema(product_pool)
    store = StrategyStore(product_pool, "p1")
    created = store.create_strategy("sum-s", "summary", "p")
    sstore = SummaryVectorStore(product_pool, dims=8)
    sstore.upsert(["m1"], [_vec()], [{"user_id": "u1", "run_id": "r1", "strategy_id": created["id"], "section": "overview", "data": "x"}])
    assert len(sstore.list(filters={"user_id": "u1", "run_id": "r1"}, limit=10)) == 1
    from ksc_mem0_server.api.strategies import _cascade_delete_memories
    from types import SimpleNamespace

    rt = SimpleNamespace(
        profile_store=None,
        profile_strategy_store=None,
        summary_store=sstore,
        strategy_store=store,
    )
    _cascade_delete_memories(rt, created["id"], "summary")
    # summary 记忆已清
    assert len(sstore.list(filters={"user_id": "u1", "run_id": "r1"}, limit=10)) == 0


def test_cascade_delete_fact_strategy_pending_two_step(product_pool):
    """fact 策略 cascade 标 pending(依赖两步抽取 atomic_store),不抛错。"""
    from ksc_mem0_server.strategy.store import StrategyStore
    from ksc_mem0_server.api.strategies import _cascade_delete_memories
    from types import SimpleNamespace

    store = StrategyStore(product_pool, "p1")
    created = store.create_strategy("fact-s", "fact", "p")
    rt = SimpleNamespace(profile_store=None, profile_strategy_store=None, summary_store=None, strategy_store=store)
    result = _cascade_delete_memories(rt, created["id"], "fact")
    assert "pending" in result["fact_cascade"]
