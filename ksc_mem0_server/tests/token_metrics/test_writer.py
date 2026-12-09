"""token_metrics.writer 单测：队列丢弃策略、批量 flush、失败降级与自检。"""

import threading
import unittest

from ksc_mem0_server.token_metrics.records import TokenUsageEvent
from ksc_mem0_server.token_metrics.writer import TokenMetricsWriter


def _event(tag="memory_generation"):
    return TokenUsageEvent(call_kind="chat", provider="vllm", model="glm-5.2", usage_tag=tag, request_id="r1")


class FakeStore:
    def __init__(self, fail=False):
        self.fail = fail
        self.batches = []

    def write_batch(self, events):
        if self.fail:
            raise RuntimeError("db down")
        events = list(events)
        self.batches.append(events)
        return len(events)


class WriterTests(unittest.TestCase):
    def test_flush_writes_batch(self):
        store = FakeStore()
        writer = TokenMetricsWriter(store, queue_size=10, batch_size=5)
        writer.enqueue(_event())
        batch = writer._collect(blocking=False)
        writer._flush(batch)
        self.assertEqual(len(store.batches), 1)
        self.assertEqual(writer.stats()["written_total"], 1)

    def test_flush_failure_counts_dropped(self):
        store = FakeStore(fail=True)
        writer = TokenMetricsWriter(store)
        writer._flush([_event(), _event()])
        self.assertEqual(writer.stats()["dropped_total"], 2)
        self.assertEqual(writer.stats()["written_total"], 0)

    def test_unset_counted(self):
        writer = TokenMetricsWriter(FakeStore())
        writer.enqueue(_event(tag="unset"))
        writer.enqueue(_event())
        self.assertEqual(writer.stats()["unset_total"], 1)

    def test_queue_full_drops_oldest(self):
        writer = TokenMetricsWriter(FakeStore(), queue_size=2)
        writer.enqueue(_event())
        writer.enqueue(_event())
        writer.enqueue(_event())
        self.assertEqual(writer.stats()["queue_depth"], 2)
        self.assertEqual(writer.stats()["dropped_total"], 1)

    def test_stats_shape(self):
        writer = TokenMetricsWriter(FakeStore())
        stats = writer.stats()
        for key in ("unset_total", "dropped_total", "written_total", "queue_depth", "last_flush_at", "writer_alive"):
            self.assertIn(key, stats)

    def test_start_stop_drains_queue(self):
        store = FakeStore()
        stop = threading.Event()
        writer = TokenMetricsWriter(store, stop_event=stop, flush_interval=0.05)
        writer.start()
        for _ in range(3):
            writer.enqueue(_event())
        writer.stop()
        writer.join(timeout=3)
        self.assertFalse(writer.is_alive())
        written = sum(len(b) for b in store.batches)
        self.assertEqual(written, 3)


if __name__ == "__main__":
    unittest.main()
