"""token_metrics.rollup 单测：窗口对齐、回补、锁跳过与自检字段。"""

import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from ksc_mem0_server.token_metrics.rollup import TokenMetricsRollupBuilder


class FakeStore:
    def __init__(self, latest=None, earliest=None, locked=True):
        self.product_id = "t1"
        self.rollup_table = "token_usage_rollup_t1"
        self._latest = latest
        self._earliest = earliest
        self._locked = locked
        self.windows = []

    def latest_rollup_second(self):
        return self._latest

    def earliest_detail_at(self):
        return self._earliest

    @contextmanager
    def rollup_lock(self, name):
        yield self._locked

    def rebuild_rollup(self, start, end):
        self.windows.append((start, end))
        return 1


class WindowTests(unittest.TestCase):
    def test_first_run_uses_lookback(self):
        store = FakeStore(latest=None, earliest=None)
        builder = TokenMetricsRollupBuilder(store, lookback_seconds=300)
        builder.run_once()
        self.assertEqual(len(store.windows), 1)
        start, end = store.windows[0]
        self.assertEqual((end - start).total_seconds(), 300)
        self.assertEqual(end.second % 30, 0)
        self.assertEqual(end.microsecond, 0)
        self.assertEqual(start.second % 30, 0)

    def test_first_run_backfills_from_detail_when_rollup_empty(self):
        earliest = datetime.now(timezone.utc) - timedelta(hours=2)
        store = FakeStore(latest=None, earliest=earliest)
        builder = TokenMetricsRollupBuilder(store, lookback_seconds=300)
        builder.run_once()
        start = store.windows[0][0]
        self.assertLessEqual(start, earliest)

    def test_resume_recomputes_lookback_before_watermark(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        latest = now - timedelta(seconds=30)
        store = FakeStore(latest=latest)
        builder = TokenMetricsRollupBuilder(store, lookback_seconds=120)
        builder.run_once()
        start = store.windows[0][0]
        self.assertEqual(start, latest - timedelta(seconds=120))

    def test_long_gap_is_chunked(self):
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        latest = now - timedelta(hours=3)
        store = FakeStore(latest=latest)
        builder = TokenMetricsRollupBuilder(
            store, lookback_seconds=60, chunk_seconds=3600, max_backfill_seconds=7 * 86400,
        )
        builder.run_once()
        self.assertGreaterEqual(len(store.windows), 3)
        # 相邻窗口首尾相接
        for (_, prev_end), (next_start, _) in zip(store.windows, store.windows[1:]):
            self.assertEqual(prev_end, next_start)

    def test_lock_busy_skips(self):
        store = FakeStore(latest=None, earliest=None, locked=False)
        builder = TokenMetricsRollupBuilder(store)
        rows = builder.run_once()
        self.assertEqual(rows, 0)
        self.assertEqual(store.windows, [])
        stats = builder.stats()
        self.assertEqual(stats["skipped_locked_total"], 1)
        self.assertEqual(stats["runs"], 0)


class StatsTests(unittest.TestCase):
    def test_stats_after_success(self):
        store = FakeStore(latest=None, earliest=None)
        builder = TokenMetricsRollupBuilder(store)
        builder.run_once()
        stats = builder.stats()
        self.assertEqual(stats["runs"], 1)
        self.assertEqual(stats["last_rows"], 1)
        self.assertIsNotNone(stats["last_window_end"])
        self.assertIsNotNone(stats["last_success_at"])
        self.assertIsNone(stats["last_error"])
        self.assertIsInstance(stats["rollup_lag_seconds"], int)

    def test_stats_on_failure(self):
        class BoomStore(FakeStore):
            def rebuild_rollup(self, start, end):
                raise RuntimeError("db down")

        builder = TokenMetricsRollupBuilder(BoomStore(latest=None, earliest=None))
        rows = builder.run_once()
        self.assertEqual(rows, 0)
        stats = builder.stats()
        self.assertEqual(stats["runs"], 0)
        self.assertIn("db down", stats["last_error"])


if __name__ == "__main__":
    unittest.main()
