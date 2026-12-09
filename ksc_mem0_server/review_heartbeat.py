"""One serial lease-renewal worker per durable profile/summary runtime.

迁移自 mem0_3 review_heartbeat.py(纯逻辑,无 DB 依赖)。替代每 attempt 一个 LeaseHeartbeat
线程的旧模式:单线程串行管理所有活跃 attempt 的续租,高并发下线程数从 N 降为 1。
续租时不持注册锁做 SQL/row-lock 等待,其他 attempt 仍可 register/unregister。
线程异常终止时 invalidate 所有 outstanding attempt(fail-closed)。
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)


class ReviewLeaseRenewer:
    def __init__(self, tasks, *, thread_name, clock=None):
        self.tasks = tasks
        self._thread_name = thread_name
        self._clock = clock or time.monotonic
        self._condition = threading.Condition()
        self._registrations = {}
        self._stopped = False
        self._thread = None

    def start(self):
        with self._condition:
            if self._stopped:
                raise RuntimeError("Review lease renewer is stopped")
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name=self._thread_name, daemon=True)
            self._thread.start()

    def register(self, heartbeat):
        with self._condition:
            if self._stopped:
                raise RuntimeError("Review lease renewer is stopped")
            if heartbeat.key in self._registrations:
                raise RuntimeError("Review lease already registered")
            heartbeat.check()
            heartbeat.next_renew_at = self._clock() + self.tasks.lease_seconds / 4
            self._registrations[heartbeat.key] = heartbeat
            self._condition.notify_all()

    def unregister(self, heartbeat):
        with self._condition:
            # A late exit must not remove another registration for the same attempt.
            if self._registrations.get(heartbeat.key) is heartbeat:
                del self._registrations[heartbeat.key]
                self._condition.notify_all()

    def renew_due(self):
        with self._condition:
            now = self._clock()
            for key, heartbeat in list(self._registrations.items()):
                if now >= heartbeat.deadline:
                    heartbeat.lost.set()
                    del self._registrations[key]
            due = sorted((h for h in self._registrations.values() if h.next_renew_at <= now),
                         key=lambda h: h.next_renew_at)
        for heartbeat in due:
            with self._condition:
                if self._stopped:
                    return
                if self._registrations.get(heartbeat.key) is not heartbeat:
                    continue
            try:
                heartbeat.check()
                # Do not hold the registry lock during SQL/row-lock waits: other
                # tasks must still be able to register, exit or cancel.
                self.tasks.heartbeat(heartbeat.run)
                heartbeat.check()
            except Exception:
                # Preserve fail-closed behavior, scoped to this attempt only.
                heartbeat.lost.set()
                self.unregister(heartbeat)
                logger.warning("Review heartbeat failed: worker=%s review=%s",
                               self._thread_name, heartbeat.run.get("review_id"), exc_info=True)
                continue
            with self._condition:
                if self._registrations.get(heartbeat.key) is heartbeat:
                    heartbeat.next_renew_at = self._clock() + self.tasks.lease_seconds / 4

    def _run(self):
        try:
            while True:
                self.renew_due()
                with self._condition:
                    if self._stopped:
                        return
                    if not self._registrations:
                        self._condition.wait()
                    else:
                        next_at = min(min(h.next_renew_at, h.deadline) for h in self._registrations.values())
                        self._condition.wait(max(0.0, next_at - self._clock()))
        finally:
            # Unexpected thread termination invalidates its outstanding attempts;
            # watchdog restart cannot silently revive an unrenewed owner.
            with self._condition:
                for heartbeat in self._registrations.values():
                    heartbeat.lost.set()
                self._registrations.clear()

    def stop(self):
        with self._condition:
            self._stopped = True
            for heartbeat in self._registrations.values():
                heartbeat.lost.set()
                heartbeat.stop.set()
            self._registrations.clear()
            self._condition.notify_all()

    def join(self, timeout=None):
        self.stop()
        if self._thread is not None:
            self._thread.join(timeout)

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()


class ReviewLeaseHeartbeat:
    """Per-attempt heartbeat handle, registered to a shared ReviewLeaseRenewer.

    Renewal needs ownership fields only, not source inputs or prompt text.
    """

    def __init__(self, tasks, run, renewer, *, timeout_env, lease_lost, message):
        self.tasks, self.renewer = tasks, renewer
        self.run = {key: run[key] for key in
                    ("review_id", "user_id", "strategy_id", "run_id", "lease_token", "lease_epoch") if key in run}
        self.key = (self.run["review_id"], self.run.get("lease_token"), self.run.get("lease_epoch"))
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.deadline = renewer._clock() + max(30, int(os.getenv(timeout_env, "900")))
        self.next_renew_at = 0.0
        self._lease_lost, self._message = lease_lost, message

    def check(self):
        if self.lost.is_set() or self.stop.is_set() or self.renewer._clock() >= self.deadline:
            raise self._lease_lost(self._message)

    def __enter__(self):
        self.check()
        # Initial validation stays synchronous; only subsequent renewals share
        # the worker. A failed initial lease must never enter business work.
        self.tasks.heartbeat(self.run)
        self.check()
        self.renewer.start()
        self.renewer.register(self)
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.renewer.unregister(self)
