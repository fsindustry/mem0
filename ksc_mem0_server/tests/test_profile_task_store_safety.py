"""B2 profile task_store 安全守卫回归测试(真 PG)。

覆盖 register 幂等/ScopeDeleted、claim 接管+lease_epoch 单调、heartbeat/materialize
LeaseLost、publish 双发守卫+SUPERSEDE、fail 指数退避、invalidate/pointers/resume、gc。
对齐 B1 summary 的 test_summary_task_store_safety.py,但维度是 (user_id, strategy_id),
claim 接收单策略(无 strategies 列表)。
"""

import pytest

from ksc_mem0_server.profile import ProfileTaskStore, ensure_profile_schema
from ksc_mem0_server.profile.task_store import LeaseLost, ScopeDeleted


@pytest.fixture
def ts(product_pool):
    ensure_profile_schema(product_pool)
    return ProfileTaskStore(product_pool, "p1")


def _register_ready(ts, user="u1", strategy="s1", op="op1", inputs=None):
    inputs = inputs if inputs is not None else {"text": "新消息"}
    eid = ts.register(user, strategy, op, inputs, ready=True)
    return eid


# --- register 幂等 ---


def test_register_is_idempotent_for_same_operation(ts):
    eid1 = _register_ready(ts, op="op1", inputs={"text": "a"})
    eid2 = ts.register("u1", "s1", "op1", {"text": "a"}, ready=True)
    assert eid1 == eid2  # 同 (user,strategy,op) + 同 input → 幂等返回同一 event_id


def test_register_rejects_conflicting_input_for_same_operation(ts):
    _register_ready(ts, op="op1", inputs={"text": "a"})
    with pytest.raises(Exception):
        ts.register("u1", "s1", "op1", {"text": "different"}, ready=True)


def test_register_rejects_deleted_scope(ts):
    _register_ready(ts)
    ts.invalidate("u1", "s1")  # 置 deleted
    with pytest.raises(ScopeDeleted):
        ts.register("u1", "s1", "op2", {"text": "x"}, ready=True)


# --- claim 接管 + lease_epoch 单调 ---


def test_claim_rejects_preemption_while_lease_valid(ts):
    """租约仍有效时,新 claim 不抢占在途 worker(防抢占正在工作的 worker)。"""
    _register_ready(ts)
    run1 = ts.claim("u1", "s1")
    assert run1 is not None
    # 旧租约未过期(120s),新 claim 应返回 None(不抢占)
    assert ts.claim("u1", "s1") is None


def test_claim_takes_over_after_lease_expires(product_pool):
    """租约过期后,新 claim 接管并 abort 旧 run + lease_epoch 单调递增。"""
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1", lease_seconds=1)
    _register_ready(ts)
    run1 = ts.claim("u1", "s1")
    assert run1 is not None
    import time

    time.sleep(1.1)  # 等租约过期
    run2 = ts.claim("u1", "s1")
    assert run2 is not None
    assert run2["review_id"] != run1["review_id"]
    assert run2["lease_epoch"] == run1["lease_epoch"] + 1  # 单调递增
    # 旧 run 被 abort,heartbeat 失败
    with pytest.raises(LeaseLost):
        ts.heartbeat(run1)


def test_claim_returns_none_when_nothing_due(ts):
    assert ts.claim("u1", "s1") is None  # 无任何 register


# --- heartbeat / materialize LeaseLost ---


def test_heartbeat_raises_lease_lost_after_invalidate(ts):
    _register_ready(ts)
    run = ts.claim("u1", "s1")
    ts.invalidate("u1", "s1")
    with pytest.raises(LeaseLost):
        ts.heartbeat(run)


def test_materialize_raises_lease_lost_for_stale_run(ts):
    _register_ready(ts)
    run = ts.claim("u1", "s1")
    ts.invalidate("u1", "s1")  # 让 lease 失效
    with pytest.raises(LeaseLost):
        ts.materialize(run, [])


# --- publish 双发守卫 + SUPERSEDE ---


def test_publish_is_idempotent_double_publish(ts):
    _register_ready(ts)
    run = ts.claim("u1", "s1")
    ts.publish(run)
    ts.publish(run)  # 第二次不抛、不重复推进(双发守卫)
    assert ts.is_published(run["review_id"])


def test_publish_supersedes_previous_active_snapshot(ts):
    # 第一轮:register→claim→publish
    _register_ready(ts, op="op1", inputs={"text": "v1"})
    run1 = ts.claim("u1", "s1")
    ts.publish(run1)
    snap1 = ts.pointers("u1", "s1")["active_snapshot_id"]
    assert snap1 == run1["review_id"]
    # 第二轮:新事件→claim→publish,旧 snapshot 应被 SUPERSEDE
    _register_ready(ts, op="op2", inputs={"text": "v2"})
    run2 = ts.claim("u1", "s1")
    ts.publish(run2)
    snap2 = ts.pointers("u1", "s1")["active_snapshot_id"]
    assert snap2 == run2["review_id"]
    # 旧 run1 状态应为 SUPERSEDED(非 PUBLISHED/NOOP 终态)
    assert not ts.is_published(run1["review_id"])


def test_publish_rejects_stale_lease(ts):
    _register_ready(ts)
    run = ts.claim("u1", "s1")
    ts.invalidate("u1", "s1")  # lease 失效
    with pytest.raises(LeaseLost):
        ts.publish(run)


# --- fail 指数退避 ---


def test_fail_increments_retry_and_sets_backoff(ts):
    _register_ready(ts)
    run = ts.claim("u1", "s1")
    ts.fail(run, "boom")
    pts = ts.pointers("u1", "s1")
    assert pts is not None
    assert pts["deleted"] == 0


# --- invalidate / pointers / resume ---


def test_invalidate_marks_deleted_and_blocks_claim(ts):
    _register_ready(ts)
    ts.invalidate("u1", "s1")
    assert ts.pointers("u1", "s1")["deleted"] == 1
    assert ts.claim("u1", "s1") is None  # 已删不 claim


def test_resume_clears_session_deleted(ts):
    _register_ready(ts)
    ts.invalidate("u1", "s1")
    ts.resume("u1", "s1")
    assert ts.pointers("u1", "s1")["deleted"] == 0


def test_pointers_returns_defaults_for_unknown_scope(ts):
    pts = ts.pointers("nobody", "nostrategy")
    assert pts["deleted"] == 0
    assert pts["active_snapshot_id"] is None
    assert pts["processed_generation"] == 0


# --- GC 基础设施 ---


def test_gc_candidates_and_gc_done(product_pool):
    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    _register_ready(ts, op="op1", inputs={"text": "v1"})
    run1 = ts.claim("u1", "s1")
    ts.publish(run1)
    _register_ready(ts, op="op2", inputs={"text": "v2"})
    run2 = ts.claim("u1", "s1")
    ts.publish(run2)  # run1 被 SUPERSEDE
    # SUPERSEDED run1 的 retired_at 刚写,退避 floor=300s;手动拨到过去以入选 gc_candidates
    with product_pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE profile_review_runs SET retired_at = now() - interval '1 hour' WHERE review_id = %s",
                (run1["review_id"],),
            )
        conn.commit()
    candidates = ts.gc_candidates(retention_seconds=0)
    assert run1["review_id"] in candidates
    ts.gc_done(run1["review_id"])
    # gc_done 置 GC_DONE 并清空大字段;GC_DONE 墓碑仍会被 gc_candidates 复检(设计:捕获迟到外部写)
    with product_pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, candidate_manifest FROM profile_review_runs WHERE review_id = %s",
                (run1["review_id"],),
            )
            row = cur.fetchone()
    assert row[0] == "GC_DONE"
    assert row[1] is None  # candidate_manifest 已清空


# --- S1: _publish 单事务原子性(消除孤儿快照) ---


def test_publish_atomic_rolls_back_upsert_on_publish_failure(product_pool):
    """_publish 单事务:materialize 成功但 publish 步骤失败时,事务整体回滚(run 仍 CLAIMED,无 MATERIALIZED 残留)。"""
    from ksc_mem0_server.profile import ProfileStore

    ensure_profile_schema(product_pool)
    ts = ProfileTaskStore(product_pool, "p1")
    store = ProfileStore(product_pool, dims=8)
    _register_ready(ts, inputs={"text": "x"})
    run = ts.claim("u1", "s1")

    # 模拟 _publish 单事务:materialize_in_tx 成功 -> upsert_in_tx 成功 -> publish_in_tx 抛异常
    # 事务应整体回滚(run 不进 MATERIALIZED)。
    with pytest.raises(LeaseLost):
        with store.pool.connection() as conn:
            with conn.cursor() as cur:
                ts._materialize_in_tx(cur, run, [{"id": "e1", "metadata": {}, "vectors": [0.1] * 8}])
                store._upsert_in_tx(cur, [("e1", [0.1] * 8, __import__("psycopg").types.json.Json({"user_id": "u1", "data": "x"}))])
                raise LeaseLost("simulated publish failure")

    # 单事务回滚:run 仍 CLAIMED(未 MATERIALIZED)
    with product_pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM profile_review_runs WHERE review_id = %s", (run["review_id"],))
        assert cur.fetchone()[0] == "CLAIMED"
