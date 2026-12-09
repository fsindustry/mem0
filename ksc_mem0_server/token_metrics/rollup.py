"""定时从明细表生成 30 秒预聚合。

设计变更（替代写入时双写）：
- 明细表是唯一事实源，写入路径只写明细；
- 预聚合由本模块周期重算，口径与 `store.rebuild_rollup()` 完全一致；
- 只处理**已关闭**的 30 秒桶（`end` 对齐到桶边界），当前桶留给下一轮；
- 每轮回补最近 `lookback_seconds`，覆盖 writer 批量延迟（≤2 秒）与服务重启；
- 多实例通过 MySQL 命名锁串行化，拿不到锁直接跳过；
- 重启时从聚合表 `MAX(stat_second)` 续算；聚合表为空但有明细时回补最多 7 天。

延迟上界 = 定时周期 + 一个 30 秒桶（默认 15s + 30s ≈ 45s，实际通常 30s 内）。
"""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from .store import TokenMetricsStore, _floor_30s

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 15.0
DEFAULT_LOOKBACK_SECONDS = 300
DEFAULT_CHUNK_SECONDS = 3600
DEFAULT_MAX_BACKFILL_SECONDS = 7 * 24 * 3600


class TokenMetricsRollupBuilder:
    """后台线程：周期性地从明细重算预聚合。实现 watchdog 契约。"""

    def __init__(
        self,
        store: TokenMetricsStore,
        stop_event: Optional[threading.Event] = None,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS,
        chunk_seconds: int = DEFAULT_CHUNK_SECONDS,
        max_backfill_seconds: int = DEFAULT_MAX_BACKFILL_SECONDS,
    ):
        self._store = store
        self._stop_event = stop_event or threading.Event()
        self._interval = max(float(interval_seconds), 1.0)
        self._lookback = max(int(lookback_seconds), 60)
        self._chunk = max(int(chunk_seconds), 60)
        self._max_backfill = max(int(max_backfill_seconds), self._lookback)
        self._thread: Optional[threading.Thread] = None
        # 从聚合表现有进度续算；空表为 None，首次运行按回补策略处理。
        try:
            self._last_end: Optional[datetime] = store.latest_rollup_second()
        except Exception:
            logger.warning("[token_metrics] read rollup watermark failed", exc_info=True)
            self._last_end = None
        self._last_success_at: Optional[datetime] = None
        self._last_window_end: Optional[datetime] = None
        self._last_duration_ms: Optional[int] = None
        self._last_rows = 0
        self._last_error: Optional[str] = None
        self._runs = 0
        self._skipped_locked = 0
        self._lock_name = f"token_rollup_{store.product_id}"[:64]

    # ------------------------------------------------------------------
    # watchdog 契约
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="token-metrics-rollup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def _run(self) -> None:
        logger.info(
            "[token_metrics] rollup builder started interval=%ss lookback=%ss table=%s",
            self._interval, self._lookback, self._store.rollup_table,
        )
        # 启动即跑一轮，尽早补齐停机期间的缺口。
        while not self._stop_event.is_set():
            self.run_once()
            if self._stop_event.wait(self._interval):
                break
        logger.info("[token_metrics] rollup builder stopped")

    def run_once(self) -> int:
        """重算一轮，返回写入的聚合行数。异常只记录，不终止线程。"""
        started = time.perf_counter()
        window_end = _floor_30s(datetime.now(timezone.utc))
        window_start = self._window_start(window_end)
        if window_start >= window_end:
            return 0

        rows = 0
        try:
            with self._store.rollup_lock(self._lock_name) as acquired:
                if not acquired:
                    self._skipped_locked += 1
                    logger.debug("[token_metrics] rollup lock busy, skip this round")
                    return 0
                cursor = window_start
                while cursor < window_end and not self._stop_event.is_set():
                    chunk_end = min(cursor + timedelta(seconds=self._chunk), window_end)
                    rows += self._store.rebuild_rollup(cursor, chunk_end)
                    cursor = chunk_end
        except Exception as exc:
            self._last_error = str(exc)
            self._last_duration_ms = int((time.perf_counter() - started) * 1000)
            logger.warning("[token_metrics] rollup rebuild failed window=[%s, %s): %s",
                           window_start, window_end, exc)
            return 0

        self._runs += 1
        self._last_rows = rows
        self._last_window_end = window_end
        self._last_success_at = datetime.now(timezone.utc)
        self._last_duration_ms = int((time.perf_counter() - started) * 1000)
        self._last_error = None
        self._last_end = window_end
        logger.debug(
            "[token_metrics] rollup rebuilt window=[%s, %s) rows=%d cost=%dms",
            window_start, window_end, rows, self._last_duration_ms,
        )
        return rows

    def _window_start(self, window_end: datetime) -> datetime:
        """本轮起始时间：总是回补最近 lookback，并与聚合表现有进度衔接。"""
        lookback_start = window_end - timedelta(seconds=self._lookback)
        if self._last_end is None:
            # 聚合表为空：若明细里已有历史，最多回补 max_backfill；否则只回补 lookback。
            earliest = None
            try:
                earliest = self._store.earliest_detail_at()
            except Exception:
                logger.debug("[token_metrics] read earliest detail failed", exc_info=True)
            if earliest is None:
                return lookback_start
            floor_earliest = _floor_30s(earliest.astimezone(timezone.utc))
            return max(floor_earliest, window_end - timedelta(seconds=self._max_backfill))
        # 续算：从上轮结束点回退 lookback；若停机较久，则从最后进度回退 lookback。
        cursor = min(self._last_end, window_end)
        return max(cursor - timedelta(seconds=self._lookback), window_end - timedelta(seconds=self._max_backfill))

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        lag = None
        if self._last_window_end is not None:
            lag = max(int((now - self._last_window_end).total_seconds()), 0)
        return {
            "interval_seconds": self._interval,
            "lookback_seconds": self._lookback,
            "runs": self._runs,
            "skipped_locked_total": self._skipped_locked,
            "last_window_end": self._last_window_end.isoformat() if self._last_window_end else None,
            "last_success_at": self._last_success_at.isoformat() if self._last_success_at else None,
            "last_rows": self._last_rows,
            "last_duration_ms": self._last_duration_ms,
            "last_error": self._last_error,
            "rollup_lag_seconds": lag,
            "builder_alive": self.is_alive(),
        }
