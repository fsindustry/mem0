"""SummaryTaskStore:summary_change_events / summary_review_runs / summary_state 租约流。

迁移自参考库 summary/task_store.py(MySQL→PG,去后缀)。K=(user_id, run_id)。
复用 profile/task_store.py 的 claim/heartbeat/publish/fail 模式,改为 run_id 维度,
strategies_snapshot 存冻结策略列表(一次摘要多策略),无 base_version(用 base_snapshot_id)。

租约安全(对齐参考库 mem0_3):
  - register:确定性 event_id=sha256(user,run,operation)、input_hash=sha256(canonical inputs),
    (user,run,operation) 唯一约束下幂等(一致则返回既有 event_id,不一致则抛错);input 体积上限 4MiB;
    user/run_id/operation 长度校验;deleted scope 守卫(已删则抛 ScopeDeleted)。
  - claim:FOR UPDATE 后重检 deleted/retry/next_run_at/lease_until,不符则 rollback 返回 None;
    接管时把该 (user,run) 已有 CLAIMED/MATERIALIZED/VECTOR_READY run 置 ABORTED;
    lease_epoch 从该 (user,run) 现有 lease_epoch +1(单调,替墙钟)。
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
    """显式删除的摘要 scope;resume 前新输入被忽略。"""


class LeaseLost(RuntimeError):
    """该 attempt 不再持有 publish/heartbeat 所有权。"""


def encode(value: Any) -> str:
    """稳定序列化:排序键、紧凑分隔,用于确定性摘要。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    """sha256(canonical(value)) 的十六进制摘要,作为确定性 event_id / input_hash。"""
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


class SummaryTaskStore:
    def __init__(self, pool, product_id: str, lease_seconds: int = 300, retry_limit: int = 10) -> None:
        self.pool = pool
        self.product_id = product_id
        self.lease_seconds = lease_seconds
        self.retry_limit = retry_limit

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def register(
        self,
        user: str,
        run_id: str,
        operation: str,
        inputs: Dict[str, Any],
        ready: bool = False,
        event_type: str = "INPUT_CHANGE",
    ) -> str:
        if not user or len(user) > 64 or not run_id or len(run_id) > 64 or not operation or len(operation) > 64:
            raise ValueError("Invalid summary user/run_id/operation")
        body = encode(inputs)
        if len(body.encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("Summary input event exceeds 4 MiB; split before registration")
        event_id = digest([user, run_id, operation])
        input_hash = digest(inputs)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO summary_state (user_id, run_id) VALUES (%s, %s) "
                    "ON CONFLICT (user_id, run_id) DO NOTHING",
                    (user, run_id),
                )
                cur.execute(
                    "SELECT deleted FROM summary_state WHERE user_id = %s AND run_id = %s FOR UPDATE",
                    (user, run_id),
                )
                st = cur.fetchone()
                if st is not None and st[0]:
                    conn.rollback()
                    raise ScopeDeleted("Summary scope is deleted; explicit resume is required")
                status = "READY" if ready else "PENDING"
                cur.execute(
                    """
                    INSERT INTO summary_change_events
                    (event_id, operation_id, user_id, run_id, event_type, status, input_snapshot, input_hash)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, run_id, operation_id) DO NOTHING
                    """,
                    (event_id, operation, user, run_id, event_type, status, Json(inputs), input_hash),
                )
                inserted = cur.rowcount == 1
                if not inserted:
                    cur.execute(
                        "SELECT input_hash FROM summary_change_events "
                        "WHERE user_id = %s AND run_id = %s AND operation_id = %s",
                        (user, run_id, operation),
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
        nb = not_before or self._now()
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, run_id FROM summary_change_events WHERE event_id = %s", (event_id,)
                )
                row = cur.fetchone()
                if row is None:
                    raise ValueError(f"event not found: {event_id}")
                user, run_id = row
                cur.execute(
                    "SELECT COALESCE(requested_generation, 0), deleted FROM summary_state "
                    "WHERE user_id = %s AND run_id = %s FOR UPDATE",
                    (user, run_id),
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
                    INSERT INTO summary_state (user_id, run_id, requested_generation)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, run_id)
                    DO UPDATE SET requested_generation = EXCLUDED.requested_generation
                    """,
                    (user, run_id, gen),
                )
                cur.execute(
                    "UPDATE summary_change_events SET status = 'READY', generation = %s, next_check_at = %s "
                    "WHERE event_id = %s",
                    (gen, nb, event_id),
                )
            conn.commit()
        return gen

    def due(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT user_id, run_id, requested_generation, processed_generation, retry_count
                    FROM summary_state
                    WHERE deleted = 0 AND retry_count < %s
                      AND requested_generation > processed_generation
                      AND next_run_at <= now()
                      AND (lease_until IS NULL OR lease_until <= now())
                    ORDER BY next_run_at ASC LIMIT %s
                    """,
                    (self.retry_limit, limit),
                )
                rows = cur.fetchall()
        return [
            {"user_id": r[0], "run_id": r[1], "requested_generation": r[2],
             "processed_generation": r[3], "retry_count": r[4]}
            for r in rows
        ]

    @deadlock_retry
    def claim(self, user: str, run_id: str, strategies: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        review_id = str(uuid.uuid4())
        lease_token = str(uuid.uuid4())
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT processed_generation, requested_generation, active_snapshot_id,
                           lease_epoch, deleted, retry_count, next_run_at, lease_until, now() AS db_now
                    FROM summary_state WHERE user_id = %s AND run_id = %s FOR UPDATE
                    """,
                    (user, run_id),
                )
                st = cur.fetchone()
                if st is None:
                    conn.rollback()
                    return None
                (processed, requested, base_snapshot, lease_epoch, deleted,
                 retry_count, next_run_at, lease_until, db_now) = st
                if (
                    deleted
                    or retry_count >= self.retry_limit
                    or requested <= processed
                    or (next_run_at is not None and next_run_at > db_now)
                    or (lease_until is not None and lease_until > db_now)
                ):
                    conn.rollback()
                    return None
                cur.execute(
                    """
                    SELECT event_id, input_snapshot FROM summary_change_events
                    WHERE user_id = %s AND run_id = %s AND status = 'READY'
                      AND generation > %s AND generation <= %s
                    ORDER BY generation ASC
                    """,
                    (user, run_id, processed, requested),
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
                # 接管:abort 该 (user,run) 已有 CLAIMED/MATERIALIZED/VECTOR_READY run。
                # 先 SELECT review_id 再按主键 IN 更新,主键定点更新锁面更小。
                cur.execute(
                    """
                    SELECT review_id FROM summary_review_runs
                    WHERE user_id = %s AND run_id = %s
                      AND status IN ('CLAIMED', 'MATERIALIZED', 'VECTOR_READY')
                    """,
                    (user, run_id),
                )
                stale_ids = [r[0] for r in cur.fetchall()]
                if stale_ids:
                    cur.execute(
                        "UPDATE summary_review_runs SET status = 'ABORTED', retired_at = now() "
                        "WHERE review_id = ANY(%s)",
                        (stale_ids,),
                    )
                cur.execute(
                    """
                    INSERT INTO summary_review_runs
                    (review_id, user_id, run_id, lease_token, lease_epoch, base_snapshot_id,
                     from_generation, target_generation, strategies_snapshot, input_manifest, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'CLAIMED')
                    """,
                    (
                        review_id, user, run_id, lease_token, epoch, base_snapshot,
                        processed, requested, Json(strategies or []), Json(input_manifest),
                    ),
                )
                cur.execute(
                    """
                    UPDATE summary_state SET lease_token = %s, lease_epoch = %s,
                        lease_until = now() + make_interval(secs => %s)
                    WHERE user_id = %s AND run_id = %s
                    """,
                    (lease_token, epoch, self.lease_seconds, user, run_id),
                )
            conn.commit()
        return {
            "review_id": review_id,
            "user_id": user,
            "run_id": run_id,
            "lease_token": lease_token,
            "lease_epoch": epoch,
            "base_snapshot_id": base_snapshot,
            "from_generation": processed,
            "target_generation": requested,
            "strategies": strategies or [],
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
                    SELECT 1 FROM summary_state
                    WHERE user_id = %s AND run_id = %s AND lease_token = %s AND lease_epoch = %s
                      AND lease_until > now() AND deleted = 0
                    FOR UPDATE
                    """,
                    (run["user_id"], run["run_id"], run["lease_token"], run["lease_epoch"]),
                )
                if cur.fetchone() is None:
                    conn.rollback()
                    raise LeaseLost("Summary lease expired or replaced")
                cur.execute(
                    """
                    UPDATE summary_state SET lease_until = now() + make_interval(secs => %s)
                    WHERE user_id = %s AND run_id = %s AND lease_token = %s AND lease_epoch = %s
                      AND deleted = 0
                    """,
                    (self.lease_seconds, run["user_id"], run["run_id"], run["lease_token"], run["lease_epoch"]),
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
            UPDATE summary_review_runs SET status = 'MATERIALIZED', candidate_manifest = %s
            WHERE review_id = %s AND lease_token = %s AND lease_epoch = %s AND status = 'CLAIMED'
            """,
            (Json(manifest), run["review_id"], run["lease_token"], run["lease_epoch"]),
        )
        if cur.rowcount != 1:
            raise LeaseLost("Candidate already frozen or retired")

    @deadlock_retry
    def publish(self, run: Dict[str, Any], noop: bool = False) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                self._publish_in_tx(cur, run, noop)
            conn.commit()

    def _publish_in_tx(self, cur, run: Dict[str, Any], noop: bool = False) -> None:
        """在调用方事务的 cursor 上 publish(供 _publish 单事务原子提交)。校验失败 raise LeaseLost。"""
        cur.execute(
            """
            SELECT active_snapshot_id, processed_generation, deleted, lease_token, lease_epoch
            FROM summary_state WHERE user_id = %s AND run_id = %s FOR UPDATE
            """,
            (run["user_id"], run["run_id"]),
        )
        st = cur.fetchone()
        if st is None:
            return
        active_snapshot, processed, deleted, ltoken, lepoch = st
        cur.execute(
            "SELECT status FROM summary_review_runs WHERE review_id = %s FOR UPDATE",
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
            raise LeaseLost("Summary publication ownership lost")
        if not noop and active_snapshot and active_snapshot != run["review_id"]:
            cur.execute(
                "UPDATE summary_review_runs SET status = 'SUPERSEDED', retired_at = now() "
                "WHERE review_id = %s AND status = 'PUBLISHED'",
                (active_snapshot,),
            )
        new_snapshot = active_snapshot if noop else run["review_id"]
        cur.execute(
            """
            UPDATE summary_state
            SET active_snapshot_id = %s, processed_generation = %s,
                lease_token = NULL, lease_until = NULL, lease_epoch = 0,
                next_run_at = now(), retry_count = 0, last_error = NULL
            WHERE user_id = %s AND run_id = %s
            """,
            (new_snapshot, run["target_generation"], run["user_id"], run["run_id"]),
        )
        cur.execute(
            "UPDATE summary_change_events SET status = 'ACKED' "
            "WHERE user_id = %s AND run_id = %s AND status = 'READY' AND generation <= %s",
            (run["user_id"], run["run_id"], run["target_generation"]),
        )
        cur.execute(
            "UPDATE summary_review_runs SET status = %s WHERE review_id = %s",
            ("NOOP" if noop else "PUBLISHED", run["review_id"]),
        )

    def fail(self, run: Dict[str, Any], error: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE summary_state
                    SET lease_token = NULL, lease_until = NULL, lease_epoch = 0,
                        retry_count = retry_count + 1, last_error = %s,
                        next_run_at = now() + make_interval(secs => LEAST(3600, 60 * (2 ^ LEAST(retry_count, 10))))
                    WHERE user_id = %s AND run_id = %s AND lease_token = %s AND lease_epoch = %s
                    """,
                    (error[:1000], run["user_id"], run["run_id"], run["lease_token"], run["lease_epoch"]),
                )
                cur.execute(
                    "UPDATE summary_review_runs SET status = 'ABORTED', retired_at = now() "
                    "WHERE review_id = %s AND status NOT IN ('PUBLISHED', 'NOOP')",
                    (run["review_id"],),
                )
            conn.commit()

    def is_published(self, review_id: str) -> bool:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM summary_review_runs WHERE review_id = %s", (review_id,))
                row = cur.fetchone()
        return bool(row and row[0] in ("PUBLISHED", "NOOP"))

    # --- scope 生命周期 & GC(独立新增,现有测试不调用) ---

    def invalidate(self, user: str, run_id: str) -> None:
        """置 summary_state.deleted=1、lease_epoch+1,取消 READY 事件,abort 在途 run。供 delete_scope 用。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM summary_state WHERE user_id = %s AND run_id = %s FOR UPDATE",
                    (user, run_id),
                )
                if cur.fetchone() is None:
                    conn.commit()
                    return
                cur.execute(
                    "UPDATE summary_state SET deleted = 1, lease_epoch = lease_epoch + 1, "
                    "lease_token = NULL, lease_until = NULL WHERE user_id = %s AND run_id = %s",
                    (user, run_id),
                )
                cur.execute(
                    "UPDATE summary_change_events SET status = 'CANCELLED' "
                    "WHERE user_id = %s AND run_id = %s AND status <> 'ACKED'",
                    (user, run_id),
                )
                cur.execute(
                    "UPDATE summary_review_runs SET status = 'ABORTED', retired_at = now() "
                    "WHERE user_id = %s AND run_id = %s AND status NOT IN ('GC_PENDING', 'GC_DONE')",
                    (user, run_id),
                )
            conn.commit()

    def pointers(self, user: str, run_id: str) -> Dict[str, Any]:
        """返回 (user,run) 当前指针:active_snapshot_id / processed_generation / deleted 等。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT active_snapshot_id, processed_generation, requested_generation, "
                    "deleted, lease_epoch, migration_state "
                    "FROM summary_state WHERE user_id = %s AND run_id = %s",
                    (user, run_id),
                )
                r = cur.fetchone()
        if r is None:
            return {
                "active_snapshot_id": None,
                "processed_generation": 0,
                "requested_generation": 0,
                "deleted": False,
                "lease_epoch": 0,
                "migration_state": "LEGACY",
            }
        return {
            "active_snapshot_id": r[0],
            "processed_generation": r[1],
            "requested_generation": r[2],
            "deleted": bool(r[3]),
            "lease_epoch": r[4],
            "migration_state": r[5],
        }

    def resume(self, user: str, run_id: str) -> None:
        """清当前会话 deleted(不动 user 级墓碑),lease_epoch+1 令旧租约失效。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT deleted FROM summary_state WHERE user_id = %s AND run_id = %s FOR UPDATE",
                    (user, run_id),
                )
                if cur.fetchone() is None:
                    conn.commit()
                    return
                cur.execute(
                    "UPDATE summary_state SET deleted = 0, lease_epoch = lease_epoch + 1, "
                    "lease_token = NULL, lease_until = NULL, retry_count = 0, next_run_at = now() "
                    "WHERE user_id = %s AND run_id = %s AND deleted = 1",
                    (user, run_id),
                )
            conn.commit()

    def deleted_snapshots(self, user: str, run_id: str) -> List[str]:
        """返回该 (user,run) 下 ABORTED/GC_PENDING/GC_DONE 的 review_id,供 delete_scope 回收向量。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT review_id FROM summary_review_runs "
                    "WHERE user_id = %s AND run_id = %s AND status IN ('ABORTED', 'GC_PENDING', 'GC_DONE')",
                    (user, run_id),
                )
                return [r[0] for r in cur.fetchall()]

    def retired_legacy(self, retention_seconds: int) -> List[tuple]:
        """migration_state='SNAPSHOT' 且 legacy_retired_at 早于 retention 的 (user,run) 列表。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, run_id FROM summary_state WHERE migration_state = 'SNAPSHOT' "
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
                    SELECT review_id FROM summary_review_runs
                    WHERE status IN ('ABORTED', 'SUPERSEDED', 'NOOP', 'GC_PENDING', 'GC_DONE')
                      AND retired_at < now() - make_interval(secs => %s)
                    ORDER BY gc_checked_at, review_id LIMIT 100
                    """,
                    (max(300, int(retention_seconds)),),
                )
                ids = [r[0] for r in cur.fetchall()]
                for rid in ids:
                    cur.execute(
                        "UPDATE summary_review_runs SET status = 'GC_PENDING', gc_checked_at = now() "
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
                    "UPDATE summary_review_runs SET status = 'GC_DONE', candidate_manifest = NULL, "
                    "input_manifest = '[]' WHERE review_id = %s AND status = 'GC_PENDING'",
                    (review_id,),
                )
            conn.commit()
