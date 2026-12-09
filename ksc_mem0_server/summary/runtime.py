"""SummaryRuntime:摘要 review 协调闭环(claim → 多策略 fan-out LLM → embed+upsert → publish)。

迁移自参考库 summary/runtime.py。与 ProfileRuntime 对称,但:
  - K=(user_id, run_id) session 级
  - 一次 claim 内 fan-out 多策略(strategies_snapshot 冻结)
  - 每个 strategy 生成 entries(7 章节),全部 upsert 到 mem0_summary,payload 带 strategy_id/section
  - active_snapshot_id = review_id(无数值 version)
"""

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List


logger = logging.getLogger(__name__)


class LeaseLost(Exception):
    pass


class LeaseHeartbeat:
    def __init__(self, tasks, run, lease_seconds: int = 120, timeout: int = 900):
        self.tasks = tasks
        self.run = run
        self.lease_seconds = lease_seconds
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.deadline = time.monotonic() + timeout
        self.thread = threading.Thread(target=self._loop, name="summary-lease-heartbeat", daemon=True)

    def _loop(self):
        interval = max(5, self.lease_seconds // 4)
        while not self.stop.wait(interval):
            try:
                self.check()
                self.tasks.heartbeat(self.run)
            except Exception:
                self.lost.set()
                return

    def check(self):
        if self.lost.is_set() or time.monotonic() >= self.deadline:
            raise LeaseLost("Summary heartbeat failed")

    def __enter__(self):
        self.tasks.heartbeat(self.run)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=1)


class SummaryRuntime:
    def __init__(self, task_store, summary_store, strategy_store, reviewer) -> None:
        self.tasks = task_store
        self.store = summary_store
        self.strategy_store = strategy_store
        self.reviewer = reviewer

    def review(self, user_id: str, run_id: str) -> None:
        strategies = self.strategy_store.list_active_summary_strategies()
        run = self.tasks.claim(user_id, run_id, strategies=strategies)
        if run is None:
            return
        logger.info(
            "summary_claim user=%s run=%s review=%s strategies=%d",
            user_id, run_id, run["review_id"], len(strategies),
        )
        try:
            with LeaseHeartbeat(self.tasks, run, self.tasks.lease_seconds) as heartbeat:
                self._publish(run, self._generate(run, strategies, heartbeat), heartbeat)
        except Exception as error:
            if self.tasks.is_published(run["review_id"]):
                return
            self.tasks.fail(run, str(error))
            raise

    def _generate(self, run, strategies, heartbeat) -> List[Dict[str, Any]]:
        if not strategies or not run["inputs"]:
            return []
        all_entries: List[Dict[str, Any]] = []
        active_ids = {strategy.get("strategy_id", "default") for strategy in strategies}
        # 发布替换整个 session 快照。被禁用(或尚未缓存)的策略保留其旧内容,不再跑提取。
        # 取 base_snapshot_id 对应的旧条目,把不在 active_ids 的策略内容原样保留到新快照。
        base_snapshot = run.get("base_snapshot_id")
        if base_snapshot:
            heartbeat.check()
            old_items = self.store.list(
                filters={
                    "user_id": run["user_id"],
                    "run_id": run["run_id"],
                    "snapshot_id": base_snapshot,
                },
                limit=500,
            )
            for item in old_items:
                payload = item.get("payload") or {}
                sid = payload.get("strategy_id", "default")
                if sid not in active_ids:
                    all_entries.append(
                        {
                            "strategy_id": sid,
                            "strategy_name": payload.get("strategy_name", sid),
                            "section": payload.get("section", ""),
                            "content": payload.get("data", ""),
                        }
                    )
        for strategy in strategies:
            heartbeat.check()
            entries = self.reviewer.generate_strategy(strategy, run["user_id"], run["run_id"], run["inputs"])
            for e in entries:
                e["strategy_id"] = strategy.get("strategy_id", "default")
                e["strategy_name"] = strategy.get("name", strategy.get("strategy_id", "default"))
                all_entries.append(e)
        return all_entries

    def _publish(self, run, entries, heartbeat) -> None:
        if not entries:
            heartbeat.check()
            # noop 路径:materialize + publish 同事务原子(noop 无向量写入)
            with self.store.pool.connection() as conn:
                with conn.cursor() as cur:
                    self.tasks._materialize_in_tx(cur, run, [])
                    self.tasks._publish_in_tx(cur, run, noop=True)
                conn.commit()
            return
        now = datetime.now(timezone.utc).isoformat()
        manifest = []
        for e in entries:
            heartbeat.check()
            payload = {
                "user_id": run["user_id"],
                "run_id": run["run_id"],
                "strategy_id": e.get("strategy_id", "default"),
                "strategy_name": e.get("strategy_name", "default"),
                "section": e.get("section", ""),
                "data": e.get("content", ""),
                "snapshot_id": run["review_id"],
                "created_at": now,
                "updated_at": now,
            }
            pid = str(uuid.uuid4())
            vector = self.reviewer.embedding_model.embed(payload["data"], "add")
            manifest.append({"id": pid, "metadata": payload, "vectors": vector})
        heartbeat.check()
        # 单事务原子:materialize(CAS) -> upsert(向量) -> publish(state 切换),全成功或全回滚,
        # 消除中间崩溃的孤儿快照(向量已写但 active_snapshot_id 未切)。
        from psycopg.types.json import Json

        upsert_rows = [(m["id"], m["vectors"], Json(self.store._normalize_payload(m["metadata"]))) for m in manifest]
        with self.store.pool.connection() as conn:
            with conn.cursor() as cur:
                self.tasks._materialize_in_tx(cur, run, manifest)
                if manifest:
                    self.store._upsert_in_tx(cur, upsert_rows)
                self.tasks._publish_in_tx(cur, run)
            conn.commit()

    def trigger(self, user_id: str, run_id: str, inputs: list, operation: str = None) -> str:
        op = operation or uuid.uuid4().hex
        return self.tasks.register(user_id, run_id, op, inputs, ready=True, event_type="MANUAL_REVIEW")
