"""token_metrics.records 单测：三类模型响应的字段推导与失败归类。"""

import unittest
from types import SimpleNamespace

from ksc_mem0_server.token_metrics.records import (
    TokenUsageEvent,
    build_chat_event,
    build_embedding_event,
    build_error_event,
    build_rerank_event,
    classify_error_type,
)


def _chat(prompt_tokens=None, completion_tokens=None, cached=None, has_details=True, reasoning=None):
    details = None
    if has_details:
        details = SimpleNamespace(cached_tokens=cached)
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_tokens_details=details,
        reasoning_tokens=reasoning,
    )
    return SimpleNamespace(id="chat-id-1", model="glm-5.2", usage=usage)


class ChatEventTests(unittest.TestCase):
    def test_cache_hit(self):
        event = build_chat_event(_chat(100, 10, cached=80), provider="vllm", model="glm-5.2")
        assert event.input_tokens == 100
        assert event.cache_hit_tokens == 80
        assert event.cache_miss_tokens == 20
        assert event.output_tokens == 10
        assert event.token_source == "actual"
        assert event.call_id == "chat-id-1"
        assert event.model_reported == "glm-5.2"

    def test_cache_miss_when_details_null(self):
        # 实测：未命中时整个 prompt_tokens_details 为 None，属正常语义
        event = build_chat_event(_chat(100, 10, has_details=False), provider="vllm", model="glm-5.2")
        assert event.input_tokens == 100
        assert event.cache_hit_tokens == 0
        assert event.cache_miss_tokens == 100
        assert event.token_source == "actual"
        # 前端据此在抽屉里说明「接口未提供缓存拆分」
        assert event.metering["cache_split"] is False

    def test_missing_usage(self):
        event = build_chat_event(SimpleNamespace(id="x", model="glm-5.2", usage=None), provider="vllm", model="glm-5.2")
        assert event.input_tokens == 0
        assert event.token_source == "missing"

    def test_reasoning_tokens_preserved_in_metering(self):
        event = build_chat_event(_chat(100, 10, cached=0, reasoning=12), provider="vllm", model="glm-5.2")
        assert event.metering["reasoning_tokens"] == 12

    def test_raw_usage_kept_in_metering(self):
        # 抽屉「未提供」时展示原始 prompt_tokens，需要把原始字段留底
        event = build_chat_event(_chat(100, 10, cached=80), provider="vllm", model="glm-5.2")
        assert event.metering == {
            "prompt_tokens": 100,
            "cache_split": True,
            "completion_tokens": 10,
        }

    def test_call_id_generated_when_response_id_absent(self):
        event = build_chat_event(SimpleNamespace(id=None, model="m", usage=None), provider="vllm", model="m")
        assert event.call_id.startswith("call-")

    def test_api_key_fp_from_context(self):
        from ksc_mem0_server.token_metrics.context import api_key_scope

        with api_key_scope("abcdef0123456789"):
            event = build_chat_event(_chat(100, 10, cached=0), provider="vllm", model="glm-5.2")
        assert event.api_key_fp == "abcdef0123456789"


class EmbeddingEventTests(unittest.TestCase):
    def test_input_tokens(self):
        resp = SimpleNamespace(model="qwen3-embedding-8b", usage=SimpleNamespace(prompt_tokens=11))
        event = build_embedding_event(resp, provider="openai", model="qwen3-embedding-8b")
        assert event.input_tokens == 11
        assert event.token_source == "actual"
        assert event.call_kind == "embedding"

    def test_no_cache_miss_for_embedding(self):
        # 缓存命中/未命中只对 Chat 有意义，不能把输入量当成"未命中"
        resp = SimpleNamespace(model="m", usage=SimpleNamespace(prompt_tokens=11))
        event = build_embedding_event(resp, provider="openai", model="m")
        assert event.cache_hit_tokens == 0
        assert event.cache_miss_tokens == 0

    def test_missing_usage(self):
        resp = SimpleNamespace(model="m", usage=None)
        event = build_embedding_event(resp, provider="openai", model="m")
        assert event.token_source == "missing"


class RerankEventTests(unittest.TestCase):
    def test_jina_backend(self):
        resp = {"id": "score-1", "model": "qwen3-reranker-8b", "usage": {"prompt_tokens": 21, "total_tokens": 21}}
        event = build_rerank_event(resp, provider="api_reranker", model="qwen3-reranker-8b", documents=2, query_chars=4)
        assert event.input_tokens == 21
        assert event.token_source == "actual"
        assert event.metering["backend"] == "jina"
        assert event.metering["documents"] == 2

    def test_dashscope_backend(self):
        resp = {"output": {"results": []}, "usage": {"total_tokens": 40}}
        event = build_rerank_event(resp, provider="api_reranker", model="qwen3-reranker-8b")
        assert event.input_tokens == 40
        assert event.token_source == "actual"
        assert event.metering["backend"] == "dashscope"

    def test_missing_usage(self):
        resp = {"results": [{"index": 0, "relevance_score": 0.5}]}
        event = build_rerank_event(resp, provider="api_reranker", model="m", documents=1)
        assert event.input_tokens == 0
        assert event.token_source == "missing"
        assert event.metering["documents"] == 1

    def test_no_cache_miss_for_rerank(self):
        resp = {"id": "score-1", "usage": {"prompt_tokens": 21}}
        event = build_rerank_event(resp, provider="api_reranker", model="m")
        assert event.input_tokens == 21
        assert event.cache_hit_tokens == 0
        assert event.cache_miss_tokens == 0


class ErrorEventTests(unittest.TestCase):
    def test_error_event_shape(self):
        event = build_error_event(
            call_kind="chat", provider="vllm", model="glm-5.2", error_code="429", error_type="rpm_limited"
        )
        assert event.status == "error"
        assert event.error_code == "429"
        assert event.token_source == "missing"
        assert event.input_tokens == 0
        assert event.call_id.startswith("call-")


class _GatewayError(Exception):
    """模拟 openai SDK 的 APIStatusError：带 body 与 status_code。"""

    def __init__(self, status_code, err_type, message):
        super().__init__(message)
        self.status_code = status_code
        self.body = {"error": {"type": err_type, "message": message}, "type": "error"}


class ClassifyErrorTests(unittest.TestCase):
    """按网关限流错误格式表逐条验证。"""

    def test_model_tpm_exceeded(self):
        err = _GatewayError(
            429, "TPM Ratelimit", "TPM (Tokens Per Minute) limit is exceeded for model: kimi-k2"
        )
        assert classify_error_type(err) == "tpm_limited"

    def test_endpoint_tpm_exceeded(self):
        err = _GatewayError(
            429, "TPM Ratelimit", "TPM (Tokens Per Minute) limit is exceeded for endpoint: ep-1"
        )
        assert classify_error_type(err) == "tpm_limited"

    def test_model_ipm_exceeded(self):
        err = _GatewayError(429, "IPM Ratelimit", "IPM (Images Per Minute) limit is exceeded for model: kimi-k2")
        assert classify_error_type(err) == "ipm_limited"

    def test_batch_token_limit(self):
        err = _GatewayError(
            429, "ExceededDailyLimit", "Token rate limit exceeded for batch inference. Please retry later."
        )
        assert classify_error_type(err) == "batch_limited"

    def test_rpm_legacy_too_many_requests(self):
        # 网关优化前 RPM 用 "Too Many Requests"，message 里带 RPM
        err = _GatewayError(
            429,
            "Too Many Requests",
            "RPM (Requests Per Minute) limit is exceeded for model: kimi-k2",
        )
        assert classify_error_type(err) == "rpm_limited"

    def test_endpoint_rpm_exceeded(self):
        err = _GatewayError(
            429, "RPM Ratelimit", "RPM (Requests Per Minute) limit is exceeded for endpoint: ep-1"
        )
        assert classify_error_type(err) == "rpm_limited"

    def test_rpm_unknown_model_dimension(self):
        err = _GatewayError(
            429, "Too Many Requests", "RPM (Requests Per Minute) limit is exceeded for model: unknown"
        )
        assert classify_error_type(err) == "rpm_limited"

    def test_plain_429_falls_back_to_rpm(self):
        err = _GatewayError(429, "", "rate limit exceeded")
        assert classify_error_type(err) == "rpm_limited"

    def test_auth_failed(self):
        err = _GatewayError(401, "Unauthorized", "invalid api key")
        assert classify_error_type(err) == "auth_failed"

    def test_timeout(self):
        assert classify_error_type(TimeoutError("request timed out")) == "timeout"

    def test_other(self):
        assert classify_error_type(ValueError("bad json")) == "other"

    def test_body_missing_uses_exception_text(self):
        err = Exception("429 TPM Ratelimit for model: x")
        err.status_code = 429
        assert classify_error_type(err) == "tpm_limited"


class EventRowTests(unittest.TestCase):
    def test_to_row_serializes_metering(self):
        event = TokenUsageEvent(call_kind="rerank", provider="p", model="m", metering={"documents": 2})
        row = event.to_row()
        assert row["metering"] == '{"documents": 2}'
        assert row["call_id"]

    def test_to_row_null_metering(self):
        event = TokenUsageEvent(call_kind="chat", provider="p", model="m")
        assert event.to_row()["metering"] is None


class EntityDimensionTests(unittest.TestCase):
    def test_event_carries_entity_scope(self):
        from ksc_mem0_server.token_metrics.context import entity_scope

        with entity_scope("user-1", "agent-1", "run-1"):
            event = build_chat_event(_chat(10, 1), provider="vllm", model="glm-5.2")
        assert (event.user_id, event.agent_id, event.run_id) == ("user-1", "agent-1", "run-1")

    def test_event_defaults_to_empty(self):
        event = build_chat_event(_chat(10, 1), provider="vllm", model="glm-5.2")
        assert (event.user_id, event.agent_id, event.run_id) == ("", "", "")


if __name__ == "__main__":
    unittest.main()
