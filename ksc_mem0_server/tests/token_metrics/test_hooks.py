"""token_metrics.hooks 单测：SDK 回调 → 事件转换与采集开关。"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ksc_mem0_server.token_metrics import bus
from ksc_mem0_server.token_metrics.hooks import build_event, install, uninstall


class BuildEventTests(unittest.TestCase):
    def test_chat_event(self):
        response = SimpleNamespace(
            id="r1",
            model="glm-5.2",
            usage=SimpleNamespace(
                prompt_tokens=10,
                completion_tokens=5,
                prompt_tokens_details=None,
            ),
        )
        event = build_event("chat", {"provider": "vllm", "model": "glm-5.2", "response": response, "latency_ms": 12})
        self.assertIsNotNone(event)
        self.assertEqual(event.call_kind, "chat")
        self.assertEqual(event.input_tokens, 10)
        self.assertEqual(event.cache_miss_tokens, 10)
        self.assertEqual(event.latency_ms, 12)

    def test_error_event(self):
        err = TimeoutError("timed out")
        event = build_event("chat", {"provider": "vllm", "model": "glm-5.2", "error": err})
        self.assertIsNotNone(event)
        self.assertEqual(event.status, "error")
        self.assertEqual(event.error_type, "timeout")

    def test_unknown_kind_returns_none(self):
        self.assertIsNone(build_event("unknown", {"provider": "x", "model": "y"}))

    def test_strategy_from_context(self):
        from ksc_mem0_server.token_metrics.context import strategy_scope

        response = SimpleNamespace(id="r1", model="m", usage=None)
        with strategy_scope("custom-a"):
            event = build_event("chat", {"provider": "vllm", "model": "m", "response": response})
        self.assertEqual(event.strategy_id, "custom-a")


class RecorderWiringTests(unittest.TestCase):
    def setUp(self):
        self.received = []
        bus.register("test-collector", self.received.append)

    def tearDown(self):
        bus.unregister("test-collector")
        uninstall()

    def test_install_publishes_event(self):
        install()
        from mem0.llms.usage_hook import record_usage

        record_usage("chat", provider="vllm", model="m", response=SimpleNamespace(id="1", model="m", usage=None))
        self.assertEqual(len(self.received), 1)

    def test_collect_disabled_drops_event(self):
        install()
        from mem0.llms.usage_hook import record_usage

        with patch.dict(os.environ, {"TOKEN_METRICS_ENABLED": "false"}):
            record_usage("chat", provider="vllm", model="m", response=SimpleNamespace(id="1", model="m", usage=None))
        self.assertEqual(self.received, [])

    def test_recorder_exception_never_propagates(self):
        def boom(_event):
            raise RuntimeError("collector down")

        bus.register("test-collector", boom)
        install()
        from mem0.llms.usage_hook import record_usage

        record_usage("chat", provider="vllm", model="m", response=SimpleNamespace(id="1", model="m", usage=None))


if __name__ == "__main__":
    unittest.main()
