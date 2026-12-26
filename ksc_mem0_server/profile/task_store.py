"""ProfileTaskStore:profile_change_events / profile_review_runs / profile_state 的租约与事件流。

迁移自参考库 profile/task_store.py(MySQL→PG,去后缀)。K=(user_id, strategy_id)。
claim 接收 (user, strategy) 单策略(summary 是多策略列表),profile 有 version 列(summary 无)。

租约安全(对齐参考库 mem0_3 + B1 summary 模式):
  - register:确定性 event_id=sha256(user,strategy,operation)、input_hash=sha256(canonical inputs),
    (user,strategy,operation) 唯一约束下幂等(一致则返回既有 event_id,不一致则抛错);input 体积上限 4MiB;
    user/strategy/operation 长度校验;deleted scope 守卫(已删则抛 ScopeDeleted)。
  - claim:FOR UPDATE 后重检 deleted/retry/next_run_at/lease_until,不符则 rollback 返回 None;
    接管时把该 (user,strategy) 已有 CLAIMED/MATERIALIZED/VECTOR_READY run 置 ABORTED;
    lease_epoch 从该 (user,strategy) 现有 lease_epoch +1(单调,替墙钟)。
  - heartbeat:UPDATE 加 lease_token+lease_epoch+lease_until>now+deleted=0,rowcount!=1 抛 LeaseLost。
  - materialize:UPDATE 加 lease_token+lease_epoch+status='CLAIMED',rowcount!=1 抛 LeaseLost。
  - publish:FOR UPDATE 重检双发(PUBLISHED/NOOP 直接返回)+ lease_token+lease_epoch+from_generation
    +active_snapshot 基线校验;SUPERSEDE 旧 active_snapshot_id 对应的 PUBLISHED run。
  - due:WHERE 加 next_run_at<=now() 退避;fail:next_run_at 指数退避。
  - invalidate/pointers/resume + GC 基础设施(deleted_snapshots/retired_legacy/gc_candidates/gc_done)。
"""

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from psycopg.types.json import Json

from ..db_retry import deadlock_retry

logger = logging.getLogger(__name__)


class ScopeDeleted(ValueError):
    """显式删除的画像 scope;resume 前新输入被忽略。"""


class LeaseLost(RuntimeError):
    """该 attempt 不再持有 publish/heartbeat 所有权。"""


def encode(value: Any) -> str:
    """稳定序列化:排序键、紧凑分隔,用于确定性摘要。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    """sha256(canonical(value)) 的十六进制摘要,作为确定性 event_id / input_hash。"""
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


class ProfileTaskStore:
    def __init__(self, pool, product_id: str, lease_seconds: int = 300, retry_limit: int = 10, *, strategy_store=None) -> None:
        self.pool = pool
        self.product_id = product_id
        self.lease_seconds = lease_seconds
        self.retry_limit = retry_limit
        self.strategy_store = strategy_store
        # 运行时注入(ProfileRuntime 构造后赋值):供 policies() 读 config.profile_default_strategy。
        # 启动期构造尚无 Memory 实例,故默认 None;policies() 见 None 时 default 走内置空 prompt。
        self.memory_provider = None
        # 运行时注入:复用 ProfileStrategyStore.get_default_strategy_prompt 解析默认策略 prompt
        # (与 review._resolve_strategy_name_prompt 默认分支同源)。
        self.profile_strategy_store = None

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    # --- 策略缓存快照 ---
    def policies(self):
        """读一份不可变策略缓存快照(无刷新/无 policy SQL)。

        default 项按 config.profile_default_strategy 取:空=内置(name="default", prompt="");
        非空(mem0_strategies.id)=改用该 id 策略的 name+prompt(复用
        ProfileStrategyStore.get_default_strategy_prompt,与 review 默认分支同源)。
        查不到/类型非 profile/异常时回退内置。落盘 strategy_id 仍为 "default"。
        """
        if self.strategy_store is None:
            raise RuntimeError("Profile strategy cache is not configured")
        default_name, default_prompt = self._resolve_default_policy()
        rows = self.strategy_store.get_enabled_strategies_by_type("profile")
        return {"default": {"name": default_name, "prompt": default_prompt}, **{
            r["strategy_id"]: {"name": r["name"], "prompt": r["prompt"]}
            for r in sorted(rows, key=lambda item: item["strategy_id"])
        }}

    def _resolve_default_policy(self) -> tuple[str, str]:
        """按 profile_default_strategy 配置解析默认策略 (name, prompt),供 policies() 使用。

        委托 ProfileStrategyStore.get_default_strategy_prompt(含 get_strategy + type 校验 + 诊断日志),
        本方法只做 config 读取与 None → 内置回退,不重复查询/校验逻辑。
          - memory_provider 未注入 / config 读异常 / profile_default_strategy 空 → ("default", "");
          - 非空但查不到 / 类型非 profile / 异常 → 回退 ("default", "")。
        """
        provider = self.memory_provider
        if provider is None:
            return "default", ""
        try:
            default_ref = getattr(provider().config, "profile_default_strategy", "") or ""
        except Exception:
            logger.exception("profile_default_strategy config read failed, fallback to default")
            return "default", ""
        if not default_ref:
            return "default", ""
        pss = self.profile_strategy_store
        if pss is None:
            return "default", ""
        pair = pss.get_default_strategy_prompt(default_ref)
        if pair is None:
            return "default", ""
        return pair[0], pair[1]

    # --- 事件注册 ---
    def register(
        self,
        user: str,
        strategy: str,
        operation: str,
        inputs: Dict[str, Any],
        ready: bool = False,
        event_type: str = "INPUT_CHANGE",
    ) -> str:
        if not user or len(user) > 64 or not strategy or len(strategy) > 128 or not operation or len(operation) > 64:
            raise ValueError("Invalid profile user/strategy/operation")
        body = encode(inputs)
        if len(body.encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("Profile input event exceeds 4 MiB; split before registration")
        event_id = digest([user, strategy, operation])
        input_hash = digest(inputs)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO profile_state (strategy_id, user_id) VALUES (%s, %s) "
                    "ON CONFLICT (strategy_id, user_id) DO NOTHING",
                    (strategy, user),
                )
                cur.execute(
                    "SELECT deleted FROM profile_state WHERE strategy_id = %s AND user_id = %s FOR UPDATE",
                    (strategy, user),
                )
                st = cur.fetchone()
                if st is not None and st[0]:
                    conn.rollback()
                    raise ScopeDeleted("Profile scope is deleted; explicit resume is required")
                status = "READY" if ready else "PENDING"
                cur.execute(
                    """
                    INSERT INTO profile_change_events
                    (event_id, operation_id, user_id, strategy_id, event_type, status, input_snapshot, input_hash)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, strategy_id, operation_id) DO NOTHING
                    """,
                    (event_id, operation, user, strategy, event_type, status, Json(inputs), input_hash),
                )
                inserted = cur.rowcount == 1
                if not inserted:
                    cur.execute(
                        "SELECT input_hash FROM profile_change_events "
                        "WHERE user_id = %s AND strategy_id = %s AND operation_id = %s",
                        (user, strategy, operation),
                    )
                    existing = cur.fetchone()
                    if existing is None or existing[0] != input_hash:
                        conn.rollback()
                        raise ValueError("Idempotency key reused with different input")
            conn.commit()
        if inserted and ready:
            self.ready(event_id)
        return event_id

    def ready(self, event_id: str, not_before: Optional[datetime] = None) -> int:
        """分配 generation + state.requested_generation+1,置 event READY。返回 generation。"""
        nb = not_before or self._now()
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, strategy_id FROM profile_change_events WHERE event_id = %s", (event_id,)
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError(f"event not found: {event_id}")
                user, strategy = row
                cur.execute(
                    "SELECT COALESCE(requested_generation, 0), deleted FROM profile_state "
                    "WHERE strategy_id = %s AND user_id = %s FOR UPDATE",
                    (strategy, user),
                )
                r = cur.fetchone()
                requested = r[0] if r else 0
                deleted = bool(r[1]) if r else False
                if deleted:
                    conn.commit()
                    return requested
                gen = requested + 1
                cur.execute(
                    """
                    INSERT INTO profile_state (strategy_id, user_id, requested_generation)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (strategy_id, user_id)
                    DO UPDATE SET requested_generation = EXCLUDED.requested_generation
                    """,
                    (strategy, user, gen),
                )
                cur.execute(
                    """
                    UPDATE profile_change_events
                    SET status = 'READY', generation = %s, next_check_at = %s
                    WHERE event_id = %s
                    """,
                    (gen, nb, event_id),
                )
            conn.commit()
        return gen

    # --- 到期查询 ---
    def due(self, limit: int = 100) -> List[Dict[str, Any]]:
        """查待处理:(requested>processed) AND retry<limit AND 租约空闲 AND 退避到期 AND not deleted。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT strategy_id, user_id, requested_generation, processed_generation, retry_count
                    FROM profile_state
                    WHERE deleted = 0
                      AND retry_count < %s
                      AND requested_generation > processed_generation
                      AND next_run_at <= now()
                      AND (lease_until IS NULL OR lease_until <= now())
                    ORDER BY next_run_at ASC
                    LIMIT %s
                    """,
                    (self.retry_limit, limit),
                )
                rows = cur.fetchall()
        return [
            {
                "strategy_id": r[0],
                "user_id": r[1],
                "requested_generation": r[2],
                "processed_generation": r[3],
                "retry_count": r[4],
            }
            for r in rows
        ]

    # --- 领租约 ---
    @deadlock_retry
    def claim(self, user: str, strategy: str) -> Optional[Dict[str, Any]]:
        """领取租约:FOR UPDATE 重检后,从最新 READY event 取 inputs,INSERT run,UPDATE state lease。"""
        review_id = str(uuid.uuid4())
        lease_token = str(uuid.uuid4())
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT version, processed_generation, requested_generation, active_snapshot_id,
                           lease_epoch, deleted, retry_count, next_run_at, lease_until, now() AS db_now
                    FROM profile_state WHERE strategy_id = %s AND user_id = %s FOR UPDATE
                    """,
                    (strategy, user),
                )
                st = cur.fetchone()
                if st is None:
                    conn.rollback()
                    return None
                (base_version, processed, requested, base_snapshot, lease_epoch,
                 deleted, retry_count, next_run_at, lease_until, db_now) = st
                if (
                    deleted
                    or retry_count >= self.retry_limit
                    or requested <= processed
                    or (next_run_at is not None and next_run_at > db_now)
                    or (lease_until is not None and lease_until > db_now)
                ):
                    conn.rollback()
                    return None
                # 取该 generation 范围内 READY 事件的 inputs 聚合
                cur.execute(
                    """
                    SELECT event_id, input_snapshot FROM profile_change_events
                    WHERE user_id = %s AND strategy_id = %s AND status = 'READY'
                      AND generation > %s AND generation <= %s
                    ORDER BY generation ASC
                    """,
                    (user, strategy, processed, requested),
                )
                ev_rows = cur.fetchall()
                inputs: list = []
                for r in ev_rows:
                    snap = r[1]
                    if isinstance(snap, list):
                        inputs.extend(snap)
                    elif snap is not None:
                        inputs.append(snap)
                input_manifest = {"events": [r[0] for r in ev_rows], "inputs": inputs}
                epoch = (lease_epoch or 0) + 1
                # 接管:abort 该 (user,strategy) 已有 CLAIMED/MATERIALIZED/VECTOR_READY run。
                # 先 SELECT review_id 再按主键 IN 更新,避免范围 UPDATE 锁定过多行(PG 无 gap lock
                # 但主键定点更新语义更清晰、锁面更小)。
                cur.execute(
                    """
                    SELECT review_id FROM profile_review_runs
                    WHERE user_id = %s AND strategy_id = %s
                      AND status IN ('CLAIMED', 'MATERIALIZED', 'VECTOR_READY')
                    """,
                    (user, strategy),
                )
                stale_ids = [r[0] for r in cur.fetchall()]
                if stale_ids:
                    cur.execute(
                        "UPDATE profile_review_runs SET status = 'ABORTED', retired_at = now() "
                        "WHERE review_id = ANY(%s)",
                        (stale_ids,),
                    )
                cur.execute(
                    """
                    INSERT INTO profile_review_runs
                    (review_id, user_id, strategy_id, lease_token, lease_epoch, base_version,
                     base_snapshot_id, from_generation, target_generation, strategy_snapshot,
                     input_manifest, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'CLAIMED')
                    """,
                    (
                        review_id, user, strategy, lease_token, epoch, base_version,
                        base_snapshot, processed, requested, Json({}), Json(input_manifest),
                    ),
                )
                cur.execute(
                    """
                    UPDATE profile_state
                    SET lease_token = %s, lease_epoch = %s,
                        lease_until = now() + make_interval(secs => %s)
                    WHERE strategy_id = %s AND user_id = %s
                    """,
                    (lease_token, epoch, self.lease_seconds, strategy, user),
                )
            conn.commit()
        return {
            "review_id": review_id,
            "user_id": user,
            "strategy_id": strategy,
            "lease_token": lease_token,
            "lease_epoch": epoch,
            "base_version": base_version,
            "base_snapshot_id": base_snapshot,
            "from_generation": processed,
            "target_generation": requested,
            "inputs": inputs,
        }

    @deadlock_retry
    def heartbeat(self, run: Dict[str, Any]) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                # 先 FOR UPDATE 取行锁,确保 UPDATE 的 now() 在锁等待完成后冻结,
                # 防止 lease_until 偏短导致误判过期。
                cur.execute(
                    """
                    SELECT 1 FROM profile_state
                    WHERE strategy_id = %s AND user_id = %s AND lease_token = %s AND lease_epoch = %s
                      AND lease_until > now() AND deleted = 0
                    FOR UPDATE
                    """,
                    (run["strategy_id"], run["user_id"], run["lease_token"], run["lease_epoch"]),
                )
                if cur.fetchone() is None:
                    conn.rollback()
                    raise LeaseLost("Profile lease expired or replaced")
                cur.execute(
                    """
                    UPDATE profile_state SET lease_until = now() + make_interval(secs => %s)
                    WHERE strategy_id = %s AND user_id = %s AND lease_token = %s AND lease_epoch = %s
                      AND deleted = 0
                    """,
                    (self.lease_seconds, run["strategy_id"], run["user_id"], run["lease_token"], run["lease_epoch"]),
                )
            conn.commit()

    def materialize(self, run: Dict[str, Any], manifest: Dict[str, Any]) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                self._materialize_in_tx(cur, run, manifest)
            conn.commit()

    def _materialize_in_tx(self, cur, run: Dict[str, Any], manifest: Dict[str, Any]) -> None:
        """在调用方事务的 cursor 上 materialize(供 _publish 单事务原子提交)。rowcount!=1 raise LeaseLost。"""
        cur.execute(
            """
            UPDATE profile_review_runs SET status = 'MATERIALIZED', candidate_manifest = %s
            WHERE review_id = %s AND lease_token = %s AND lease_epoch = %s AND status = 'CLAIMED'
            """,
            (Json(manifest), run["review_id"], run["lease_token"], run["lease_epoch"]),
        )
        if cur.rowcount != 1:
            raise LeaseLost("Candidate already frozen or retired")

    @deadlock_retry
    def publish(self, run: Dict[str, Any], noop: bool = False) -> None:
        """落盘成功:state.version+1(非 noop), processed=target, active_snapshot_id=review_id, 租约释放;events ACKED。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                self._publish_in_tx(cur, run, noop)
            conn.commit()

    def _publish_in_tx(self, cur, run: Dict[str, Any], noop: bool = False) -> None:
        """在调用方事务的 cursor 上 publish(供 _publish 单事务原子提交)。校验失败 raise LeaseLost。"""
        cur.execute(
            """
            SELECT active_snapshot_id, processed_generation, deleted, lease_token, lease_epoch
            FROM profile_state WHERE strategy_id = %s AND user_id = %s FOR UPDATE
            """,
            (run["strategy_id"], run["user_id"]),
        )
        st = cur.fetchone()
        if st is None:
            return
        active_snapshot, processed, deleted, ltoken, lepoch = st
        cur.execute(
            "SELECT status FROM profile_review_runs WHERE review_id = %s FOR UPDATE",
            (run["review_id"],),
        )
        attempt = cur.fetchone()
        if attempt and attempt[0] in ("PUBLISHED", "NOOP"):
            return
        if (
            deleted
            or ltoken != run["lease_token"]
            or lepoch != run["lease_epoch"]
            or processed != run["from_generation"]
            or active_snapshot != run["base_snapshot_id"]
        ):
            raise LeaseLost("Profile publication ownership lost")
        if not noop and active_snapshot and active_snapshot != run["review_id"]:
            cur.execute(
                "UPDATE profile_review_runs SET status = 'SUPERSEDED', retired_at = now() "
                "WHERE review_id = %s AND status = 'PUBLISHED'",
                (active_snapshot,),
            )
        new_snapshot = active_snapshot if noop else run["review_id"]
        cur.execute(
            """
            UPDATE profile_state
            SET version = CASE WHEN %s THEN version ELSE version + 1 END,
                active_snapshot_id = %s,
                processed_generation = %s,
                lease_token = NULL, lease_until = NULL, lease_epoch = 0,
                next_run_at = now(), retry_count = 0, last_error = NULL
            WHERE strategy_id = %s AND user_id = %s
            """,
            (noop, new_snapshot, run["target_generation"], run["strategy_id"], run["user_id"]),
        )
        cur.execute(
            """
            UPDATE profile_change_events SET status = 'ACKED'
            WHERE user_id = %s AND strategy_id = %s AND status = 'READY' AND generation <= %s
            """,
            (run["user_id"], run["strategy_id"], run["target_generation"]),
        )
        cur.execute(
            "UPDATE profile_review_runs SET status = %s WHERE review_id = %s",
            ("NOOP" if noop else "PUBLISHED", run["review_id"]),
        )

    def fail(self, run: Dict[str, Any], error: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE profile_state
                    SET lease_token = NULL, lease_until = NULL, lease_epoch = 0,
                        retry_count = retry_count + 1, last_error = %s,
                        next_run_at = now() + make_interval(secs => LEAST(3600, 60 * (2 ^ LEAST(retry_count, 10))))
                    WHERE strategy_id = %s AND user_id = %s AND lease_token = %s AND lease_epoch = %s
                    """,
                    (error[:1000], run["strategy_id"], run["user_id"], run["lease_token"], run["lease_epoch"]),
                )
                cur.execute(
                    "UPDATE profile_review_runs SET status = 'ABORTED', retired_at = now() "
                    "WHERE review_id = %s AND status NOT IN ('PUBLISHED', 'NOOP')",
                    (run["review_id"],),
                )
            conn.commit()

    def is_published(self, review_id: str) -> bool:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT status FROM profile_review_runs WHERE review_id = %s", (review_id,)
                )
                row = cur.fetchone()
        return bool(row and row[0] in ("PUBLISHED", "NOOP"))

    # --- scope 生命周期 & GC(独立新增,现有测试不调用) ---

    def invalidate(self, user: str, strategy: str) -> None:
        """置 profile_state.deleted=1、lease_epoch+1,取消 READY 事件,abort 在途 run。供 delete_scope 用。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM profile_state WHERE strategy_id = %s AND user_id = %s FOR UPDATE",
                    (strategy, user),
                )
                if cur.fetchone() is None:
                    conn.commit()
                    return
                cur.execute(
                    "UPDATE profile_state SET deleted = 1, lease_epoch = lease_epoch + 1, "
                    "lease_token = NULL, lease_until = NULL WHERE strategy_id = %s AND user_id = %s",
                    (strategy, user),
                )
                cur.execute(
                    "UPDATE profile_change_events SET status = 'CANCELLED' "
                    "WHERE user_id = %s AND strategy_id = %s AND status <> 'ACKED'",
                    (user, strategy),
                )
                cur.execute(
                    "UPDATE profile_review_runs SET status = 'ABORTED', retired_at = now() "
                    "WHERE user_id = %s AND strategy_id = %s AND status NOT IN ('GC_PENDING', 'GC_DONE')",
                    (user, strategy),
                )
            conn.commit()

    def pointers(self, user: str, strategy: str) -> Dict[str, Any]:
        """返回 (user,strategy) 当前指针:active_snapshot_id / processed_generation / deleted 等。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT active_snapshot_id, processed_generation, requested_generation, "
                    "deleted, lease_epoch, migration_state "
                    "FROM profile_state WHERE strategy_id = %s AND user_id = %s",
                    (strategy, user),
                )
                r = cur.fetchone()
        if r is None:
            return {
                "active_snapshot_id": None,
                "processed_generation": 0,
                "requested_generation": 0,
                "deleted": 0,
                "lease_epoch": 0,
                "migration_state": "LEGACY",
            }
        return {
            "active_snapshot_id": r[0],
            "processed_generation": r[1],
            "requested_generation": r[2],
            "deleted": r[3],
            "lease_epoch": r[4],
            "migration_state": r[5],
        }

    def resume(self, user: str, strategy: str) -> None:
        """清当前会话 deleted(不动 user 级墓碑),lease_epoch+1 令旧租约失效。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT deleted FROM profile_state WHERE strategy_id = %s AND user_id = %s FOR UPDATE",
                    (strategy, user),
                )
                if cur.fetchone() is None:
                    conn.commit()
                    return
                cur.execute(
                    "UPDATE profile_state SET deleted = 0, lease_epoch = lease_epoch + 1, "
                    "lease_token = NULL, lease_until = NULL, retry_count = 0, next_run_at = now() "
                    "WHERE strategy_id = %s AND user_id = %s AND deleted = 1",
                    (strategy, user),
                )
            conn.commit()

    def deleted_snapshots(self, user: str, strategy: str) -> List[str]:
        """返回该 (user,strategy) 下 ABORTED/GC_PENDING/GC_DONE 的 review_id,供 delete_scope 回收向量。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT review_id FROM profile_review_runs "
                    "WHERE user_id = %s AND strategy_id = %s AND status IN ('ABORTED', 'GC_PENDING', 'GC_DONE')",
                    (user, strategy),
                )
                return [r[0] for r in cur.fetchall()]

    def retired_legacy(self, retention_seconds: int) -> List[tuple]:
        """migration_state='SNAPSHOT' 且 legacy_retired_at 早于 retention 的 (user,strategy) 列表。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, strategy_id FROM profile_state WHERE migration_state = 'SNAPSHOT' "
                    "AND legacy_retired_at < now() - make_interval(secs => %s)",
                    (max(300, int(retention_seconds)),),
                )
                return cur.fetchall()

    def gc_candidates(self, retention_seconds: int) -> List[str]:
        """挑出 retired 早于 retention 的终态 run,标记 GC_PENDING(原子),返回 review_id 列表。

        PUBLISHED run 永不入选;墓碑(含 GC_DONE)保留并反复复检,捕获任意迟到的外部写。
        """
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT review_id FROM profile_review_runs
                    WHERE status IN ('ABORTED', 'SUPERSEDED', 'NOOP', 'GC_PENDING', 'GC_DONE')
                      AND retired_at < now() - make_interval(secs => %s)
                    ORDER BY gc_checked_at, review_id LIMIT 100
                    """,
                    (max(300, int(retention_seconds)),),
                )
                ids = [r[0] for r in cur.fetchall()]
                for rid in ids:
                    cur.execute(
                        "UPDATE profile_review_runs SET status = 'GC_PENDING', gc_checked_at = now() "
                        "WHERE review_id = %s AND status IN ('ABORTED', 'SUPERSEDED', 'NOOP', 'GC_PENDING', 'GC_DONE')",
                        (rid,),
                    )
            conn.commit()
        return ids

    def gc_done(self, review_id: str) -> None:
        """GC 完成后置 GC_DONE 并清空大字段(candidate_manifest / input_manifest)。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE profile_review_runs SET status = 'GC_DONE', candidate_manifest = NULL, "
                    "input_manifest = '[]' WHERE review_id = %s AND status = 'GC_PENDING'",
                    (review_id,),
                )
            conn.commit()

    def find_user_ids(self, pattern, limit=20, offset=0, strategy_id=None):
        """user_id LIKE 模糊枚举有画像记录的 (user_id, strategy_id, version),排除软删行。

        PG 版:LIKE ... ESCAPE '\'。按行分页不去重,调用方按 (user_id, strategy_id) 聚合。
        异常返回 None(调用方降级 503)。
        """
        conds = ["deleted = 0"]
        params = []
        if strategy_id:
            conds.append("strategy_id = %s")
            params.append(strategy_id)
        if pattern:
            escaped = pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conds.append("user_id LIKE %s ESCAPE '\\'")
            params.append(f"%{escaped}%")
        where = " WHERE " + " AND ".join(conds)
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) FROM profile_state{where}", tuple(params))
                    total = cur.fetchone()[0] or 0
                    cur.execute(
                        f"SELECT user_id, strategy_id, version FROM profile_state{where}"
                        f" ORDER BY user_id, strategy_id LIMIT %s OFFSET %s",
                        tuple(params + [limit, offset]),
                    )
                    rows = cur.fetchall()
        except Exception:
            logger.exception("ProfileTaskStore.find_user_ids failed (pattern=%r)", pattern)
            return None
        items = [(r[0], r[1], r[2]) for r in rows if r[0] and r[1] and r[2] is not None]
        return total, items
