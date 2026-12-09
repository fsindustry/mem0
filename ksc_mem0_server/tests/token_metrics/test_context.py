"""token_metrics.context 单测：标签作用域、request_id 校验、采集开关。"""

import os
import threading
import unittest
from unittest.mock import patch

from ksc_mem0_server.token_metrics.context import (
    api_key_fingerprint,
    api_key_scope,
    attempt,
    collect_scope,
    current_agent_id,
    current_api_key_fp,
    current_attempt,
    current_operation_name,
    current_request_id,
    current_run_id,
    current_usage_tag,
    current_user_id,
    entity_scope,
    is_collect_enabled,
    new_request_id,
    normalize_entity_id,
    normalize_request_id,
    operation,
    request_scope,
    usage_scope,
)
from ksc_mem0_server.token_metrics.enums import UNSET_TAG, OperationName, UsageTag


class UsageScopeTests(unittest.TestCase):
    def test_default_is_unset(self):
        assert current_usage_tag() == UNSET_TAG
        assert current_operation_name() == "unset"

    def test_scope_sets_and_restores(self):
        with usage_scope(UsageTag.MEMORY_GENERATION):
            assert current_usage_tag() == "memory_generation"
        assert current_usage_tag() == UNSET_TAG

    def test_nested_scope_restores_outer(self):
        with usage_scope(UsageTag.USER_PROFILE):
            with usage_scope(UsageTag.SHARED_MEMORY):
                assert current_usage_tag() == "shared_memory"
            assert current_usage_tag() == "user_profile"
        assert current_usage_tag() == UNSET_TAG

    def test_tag_derived_from_operation(self):
        with operation(OperationName.PROFILE_COMPARE):
            assert current_usage_tag() == "user_profile"
            assert current_operation_name() == "profile_compare"

    def test_explicit_tag_wins_over_derived(self):
        with operation(OperationName.EVENTLOG_EXTRACT), usage_scope(UsageTag.SHARED_MEMORY):
            assert current_usage_tag() == "shared_memory"

    def test_accepts_plain_string(self):
        with usage_scope("memory_summary"):
            assert current_usage_tag() == "memory_summary"

    def test_unknown_operation_falls_back_to_unset(self):
        with operation("not_a_registered_operation"):
            assert current_usage_tag() == UNSET_TAG

    def test_thread_isolation(self):
        seen = {}

        def worker():
            seen["tag"] = current_usage_tag()

        with usage_scope(UsageTag.MEMORY_RETRIEVAL):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
        # 新线程不继承主线程的 contextvar
        assert seen["tag"] == UNSET_TAG


class RequestIdTests(unittest.TestCase):
    def test_generated_format(self):
        rid = new_request_id("memory")
        parts = rid.split("-")
        assert parts[0] == "memory"
        assert len(parts[1]) == 15  # YYYYMMDDTHHMMSS
        assert len(parts[2]) == 8

    def test_generated_is_unique(self):
        assert new_request_id() != new_request_id()

    def test_scope_sets_and_restores(self):
        with request_scope("req-a"):
            assert current_request_id() == "req-a"
        assert current_request_id() is None

    def test_none_scope_keeps_outer(self):
        with request_scope("req-a"):
            with request_scope(None):
                assert current_request_id() == "req-a"

    def test_normalize_accepts_valid(self):
        assert normalize_request_id("abc-123_x.y:z") == "abc-123_x.y:z"

    def test_normalize_rejects_empty(self):
        assert normalize_request_id("") is None
        assert normalize_request_id(None) is None
        assert normalize_request_id("   ") is None

    def test_normalize_rejects_too_long(self):
        assert normalize_request_id("a" * 65) is None
        assert normalize_request_id("a" * 64) is not None

    def test_normalize_rejects_illegal_chars(self):
        assert normalize_request_id("abc\n123") is None
        assert normalize_request_id("abc 123") is None
        assert normalize_request_id("<script>") is None

    def test_normalize_strips_whitespace(self):
        assert normalize_request_id("  abc  ") == "abc"


class AttemptTests(unittest.TestCase):
    def test_default_is_one(self):
        assert current_attempt() == 1

    def test_scope_restores(self):
        with attempt(3):
            assert current_attempt() == 3
        assert current_attempt() == 1

    def test_non_positive_clamped(self):
        with attempt(0):
            assert current_attempt() == 1


class ApiKeyFingerprintTests(unittest.TestCase):
    def test_deterministic_and_16_hex(self):
        fp = api_key_fingerprint("secret-key")
        assert fp == api_key_fingerprint("secret-key")
        assert len(fp) == 16
        assert fp != api_key_fingerprint("other-key")

    def test_empty_key(self):
        assert api_key_fingerprint(None) == ""
        assert api_key_fingerprint("") == ""

    def test_scope(self):
        assert current_api_key_fp() == ""
        with api_key_scope("abc123"):
            assert current_api_key_fp() == "abc123"
        assert current_api_key_fp() == ""


class CollectSwitchTests(unittest.TestCase):
    def test_default_enabled(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKEN_METRICS_ENABLED", None)
            assert is_collect_enabled() is True

    def test_env_disables(self):
        with patch.dict(os.environ, {"TOKEN_METRICS_ENABLED": "false"}):
            assert is_collect_enabled() is False

    def test_scope_overrides_env(self):
        with patch.dict(os.environ, {"TOKEN_METRICS_ENABLED": "false"}):
            with collect_scope(True):
                assert is_collect_enabled() is True

    def test_scope_restores(self):
        with collect_scope(False):
            assert is_collect_enabled() is False
        assert is_collect_enabled() is True


class EntitiesTests(unittest.TestCase):
    def test_default_empty(self):
        assert current_user_id() == ""
        assert current_agent_id() == ""
        assert current_run_id() == ""

    def test_scope_sets_and_restores(self):
        with entity_scope("u1", "a1", "r1"):
            assert (current_user_id(), current_agent_id(), current_run_id()) == ("u1", "a1", "r1")
        assert (current_user_id(), current_agent_id(), current_run_id()) == ("", "", "")

    def test_none_keeps_outer(self):
        with entity_scope("u1", "a1", "r1"):
            with entity_scope(run_id="r2"):
                assert current_user_id() == "u1"
                assert current_agent_id() == "a1"
                assert current_run_id() == "r2"
            assert current_run_id() == "r1"

    def test_normalize_entity_id(self):
        assert normalize_entity_id(None) == ""
        assert normalize_entity_id("  u1  ") == "u1"
        assert normalize_entity_id(["u1", "u2"]) == "u1"
        assert len(normalize_entity_id("x" * 200)) == 128

    def test_thread_isolation(self):
        result = {}

        def worker():
            result["seen"] = current_user_id()

        with entity_scope("u1"):
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
        assert result["seen"] == ""


if __name__ == "__main__":
    unittest.main()
