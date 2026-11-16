"""FailureCompensationScanner:全局后台线程,周期遍历各 product 补偿失败任务。

迁移自参考库 extraction/scanner.py,改为多 product:遍历 registry 中所有 ProductRuntime,
对每个 product 的 extraction_failures 表 due 记录 CAS 抢占 → 调 rerun 回调 → mark_succeeded/
defer_dependency_failure(依赖故障延期)/complete_failed_attempt(原子重试或死信)。

B4 增强(对齐 mem0_3 scanner,适配 feat 多 product):
  - 配置驱动:从 Settings 读 enabled/interval/batch_size/max_retry/lookback(全局单例)。
  - 防雪崩 _check_pressure:extraction_pool shutdown / LLM None / embedding None → 跳过该 product。
  - 依赖故障延期:rerun 返回 dependency=llm/embedding → defer_dependency_failure(不增 retry)。
  - reload 感知:refresh_schedule 唤醒调度线程立即重读配置(简化版,无 TASK_RELOAD_LOCK)。
  - 分页 + 单轮上限 + 结果摘要 dict。

rerun 回调由调用方注入,返回 dict {"success":bool,"dependency":Optional[str],"error":...,
"facts_persisted":int}(app.py 路由 profile/summary/fact;fact 直接返 ExtractionRerunner.rerun)。
"""

import logging
import threading
from typing import Any, Callable, Optional

from ..config import get_settings

logger = logging.getLogger(__name__)

# 单轮单 product 最大处理记录数 = batch_size * 此倍数(限单轮 LLM 成本/运行时长)。
MAX_RECORDS_BATCH_RATIO = 4


class FailureCompensationScanner:
    def __init__(
        self,
        stop_event: threading.Event,
        registry,
        rerun: Callable[[Any, dict], dict],
        interval: Optional[float] = None,
    ) -> None:
        """Args:
            stop_event: 进程关闭事件。
            registry: ProductRegistry,遍历其 runtimes。
            rerun: rerun(runtime, failure_dict) -> dict。dict 含 success/dependency/error/facts_persisted。
            interval: 扫描间隔(秒);None 则从 Settings 读(默认 30)。
        """
        self._stop = stop_event
        self._registry = registry
        self._rerun = rerun
        self._interval = interval
        self._schedule_changed = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- 生命周期 ---
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="extraction-compensation-scanner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._schedule_changed.set()

    def refresh_schedule(self) -> None:
        """唤醒调度线程,使 interval 和启停配置立即重新读取。"""
        self._schedule_changed.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _wait(self, timeout: Optional[float]) -> bool:
        """等待配置变化或停止;timeout 到期返回 False,事件唤醒返回 True。"""
        if self._stop.is_set():
            return True
        signaled = self._schedule_changed.wait(timeout=timeout)
        if signaled:
            self._schedule_changed.clear()
        return signaled or self._stop.is_set()

    def _interval_seconds(self) -> int:
        if self._interval is not None:
            return max(1, int(self._interval))
        return max(1, int(get_settings().extraction_compensation_interval_seconds))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not get_settings().extraction_compensation_enabled:
                    # 关闭时不做周期空轮询;refresh_schedule 会唤醒重新读取
                    self._wait(None)
                    continue
                interval = self._interval_seconds()
                if self._wait(interval):
                    # reload 打断旧间隔,立即按新配置重新计时
                    continue
                self.scan_once()
            except Exception:
                logger.exception("Compensation scan round failed")
                self._wait(5)  # 单轮异常后退避,避免紧密重试
        logger.info("Compensation scanner stopped")

    # --- 扫描 ---
    def scan_once(self, ignore_lookback: bool = False) -> dict:
        """扫一轮所有 product 的失败补偿,返回结果摘要。

        ignore_lookback=True(人工触发):不按 lookback 过滤,扫全部历史 PENDING。
        """
        result = {
            "skipped": False,
            "skip_reason": None,
            "scanned": 0,
            "succeeded": 0,
            "failed": 0,
            "dead": 0,
            "deferred": 0,
            "reclaimed_running": 0,
        }
        s = get_settings()
        batch_size = int(s.extraction_compensation_batch_size)
        max_retry = int(s.extraction_compensation_max_retry)
        max_records = batch_size * MAX_RECORDS_BATCH_RATIO
        lookback_seconds = int(s.extraction_compensation_lookback_hours) * 3600
        effective_lookback = None if ignore_lookback or lookback_seconds <= 0 else lookback_seconds

        for product_id, runtime in self._registry.snapshot().items():
            if self._stop.is_set():
                break
            store = runtime.extraction_failure_store
            # 回收超 lease 的 RUNNING 孤儿
            try:
                result["reclaimed_running"] += store.reclaim_stale_running()
            except Exception:
                logger.debug("[compensation] reclaim_stale_running skipped (error) product=%s", product_id)
            # 防雪崩
            ok, reason = self._check_pressure(runtime)
            if not ok:
                logger.info("[compensation] product %s skipped: %s", product_id, reason)
                continue

            processed = 0
            dependency_failed = False
            while processed < max_records and not self._stop.is_set():
                page_limit = min(batch_size, max_records - processed)
                pending = store.list_pending(limit=page_limit, max_retry=max_retry, lookback_seconds=effective_lookback)
                if not pending:
                    break
                processed_this_page = 0
                for record in pending:
                    if self._stop.is_set():
                        break
                    failure_id = record["id"]
                    owner_key = store.mark_running(failure_id)
                    if not owner_key:
                        continue  # 被其他扫描器抢占
                    try:
                        rr = self._rerun(runtime, record)
                    except Exception as e:
                        logger.exception("[compensation] rerun crashed id=%s product=%s", failure_id, product_id)
                        rr = {"success": False, "error": f"rerun crashed: {e}", "facts_persisted": 0}

                    if rr.get("success"):
                        if store.mark_succeeded(failure_id, owner_key):
                            result["succeeded"] += 1
                    elif rr.get("dependency") in ("llm", "embedding"):
                        if store.defer_dependency_failure(failure_id, owner_key):
                            result["deferred"] += 1
                        dependency_failed = True  # 同依赖故障,本轮该 product 停止
                    else:
                        completion = store.complete_failed_attempt(failure_id, owner_key, max_retry=max_retry, reason=rr.get("error", "unknown"))
                        if completion is None:
                            pass  # owner 丢失(被 reclaim),不计 failed/dead
                        else:
                            status, _new_retry = completion
                            if status == store.STATUS_DEAD:
                                result["dead"] += 1
                            else:
                                result["failed"] += 1
                    processed += 1
                    processed_this_page += 1
                    if dependency_failed:
                        break
                if processed_this_page == 0 or dependency_failed:
                    break
            result["scanned"] += processed

        logger.info(
            "[compensation] scan_once done: scanned=%d succeeded=%d failed=%d dead=%d deferred=%d reclaimed=%d",
            result["scanned"], result["succeeded"], result["failed"], result["dead"], result["deferred"], result["reclaimed_running"],
        )
        return result

    def _check_pressure(self, runtime) -> tuple:
        """防雪崩检查(per-product)。Returns (True, None) 可继续; (False, reason) 跳过。

        不做真实 LLM/embedding ping(耗配额+延迟);不可用会自然反映为重跑失败→DEAD。
        """
        memory = getattr(runtime, "facts", None)
        if memory is None:
            return False, "memory_unavailable"
        # extraction_pool 可用性
        pool = getattr(memory, "extraction_pool", None)
        if pool is not None and getattr(pool, "_shutdown", False):
            return False, "extraction_pool_shutdown"
        # LLM 可用性
        if getattr(memory, "llm", None) is None:
            return False, "llm_not_available"
        # embedding 可用性
        if getattr(memory, "embedding_model", None) is None:
            return False, "embedding_not_available"
        return True, None
