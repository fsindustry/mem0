"""api.request 检索入参处理单元测试。

覆盖：
- estimate_query_tokens：空串/ASCII/CJK/混合的加权估算口径
- truncate_query_tokens：截断后 token 量不超上限、前缀保真、单遍语义
- prepare_search_query：未超限原样返回、超限截断、空串透传
- _max_query_tokens：SEARCH_QUERY_MAX_TOKENS 显式覆盖 > EMBEDDER_MODEL 映射 > 缺省
- 与 shared_space.tokens.estimate_tokens 的口径守卫（drift 防护）
"""

import pytest

from ksc_mem0_server.api.request import (
    _max_query_tokens,
    _resolve_context_window,
    estimate_query_tokens,
    prepare_search_query,
    truncate_query_tokens,
)


class TestEstimateQueryTokens:
    def test_empty_is_zero(self):
        assert estimate_query_tokens("") == 0

    def test_ascii_weighted(self):
        # ASCII 权重 0.3，"abcd" → round(1.2) = 1
        assert estimate_query_tokens("abcd") == 1
        # "a" * 10 → round(3.0) = 3
        assert estimate_query_tokens("a" * 10) == 3

    def test_cjk_weighted(self):
        # CJK 权重 1.0，"你好世界" → 4
        assert estimate_query_tokens("你好世界") == 4

    def test_non_empty_at_least_one(self):
        # 单个 ASCII 字符 → round(0.3) = 0，但非空至少为 1
        assert estimate_query_tokens("a") == 1

    def test_mixed(self):
        # 2 CJK(2.0) + 3 ASCII(0.9) = 2.9 → round = 3
        assert estimate_query_tokens("你好abc") == 3


class TestTruncateQueryTokens:
    def test_empty_passthrough(self):
        assert truncate_query_tokens("", 100) == ""

    def test_under_budget_unchanged(self):
        text = "你好世界"  # 4 tokens
        assert truncate_query_tokens(text, 10) == text

    def test_exact_budget_kept(self):
        text = "你好"  # 2 tokens
        # budget 累加：你好=2.0，未 > 2，保留全部
        assert truncate_query_tokens(text, 2) == text

    def test_over_budget_truncated(self):
        text = "你好世界测试"  # 6 tokens
        # max=3：累加 你(1) 好(2) 世(3) 测(4>3 截断) → 保留 "你好世"
        truncated = truncate_query_tokens(text, 3)
        assert truncated == "你好世"
        assert estimate_query_tokens(truncated) <= 3

    def test_truncated_prefix_is_exact_prefix(self):
        text = "你好世界测试"
        truncated = truncate_query_tokens(text, 3)
        assert text.startswith(truncated)

    def test_truncated_tokens_within_budget(self):
        # 随机长文本截断后估算必不超上限
        text = "测试" * 5000  # 10000 tokens
        for cap in (1, 10, 100, 1000):
            truncated = truncate_query_tokens(text, cap)
            assert estimate_query_tokens(truncated) <= cap

    def test_single_pass_no_double_scan(self):
        """单遍语义：超预算时返回的前缀长度恰为首次越界处，无需先全扫估算。"""
        text = "测" * 100  # 100 tokens
        # max=10：第 11 个字符 budget=11>10 → 返回前 10 个字符
        assert truncate_query_tokens(text, 10) == "测" * 10

    def test_estimate_truncate_consistency(self):
        """estimate 与 truncate 同口径：truncate(q, estimate(q)) 原样返回。

        round(budget) 判定（修复 round vs 浮点累加比较的口径发散）。
        覆盖 ASCII（0.3 权重，round 边界易发散）、CJK（1.0 整数）、混合。
        """
        cases = [
            "a" * 7,          # round(2.1)=2，曾触发 estimate=2 但 truncate(,2) 截断的 bug
            "a" * 10,        # round(3.0)=3
            "a" * 13,        # round(3.9)=4
            "你好世界测试",    # 整数权重
            "mixed 你好 abc",  # 混合
            "测" * 100,       # 长文本
            "a" * 333,        # round(99.9)=100 边界
        ]
        for text in cases:
            est = estimate_query_tokens(text)
            # estimate 说 N token，截断到 N 应原样返回（不截断）
            assert truncate_query_tokens(text, est) == text, (
                f"口径发散: estimate={est} 但 truncate(text, {est}) 被截断"
            )

    def test_truncate_result_within_budget(self):
        """截断后 estimate 不超预算（预算守恒）——覆盖 round 边界。"""
        cases = [
            ("a" * 7, 2),     # 曾发散的 case
            ("a" * 13, 3),
            ("测试" * 50, 10),
            ("mixed 你好 abc x" * 20, 5),
        ]
        for text, max_tokens in cases:
            truncated = truncate_query_tokens(text, max_tokens)
            assert estimate_query_tokens(truncated) <= max_tokens, (
                f"预算超限: max={max_tokens} 但截断后 estimate={estimate_query_tokens(truncated)}"
            )


class TestPrepareSearchQuery:
    def test_empty_passthrough(self):
        assert prepare_search_query("") == ""

    def test_under_limit_unchanged(self, monkeypatch):
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "1000")
        text = "short query 你好"
        assert prepare_search_query(text) == text

    def test_over_limit_truncated(self, monkeypatch):
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "5")
        text = "测试" * 100  # 100 tokens，远超 5
        result = prepare_search_query(text)
        assert result != text
        assert text.startswith(result)
        assert estimate_query_tokens(result) <= 5

    def test_default_limit_applied(self, monkeypatch):
        # 未设任何配置 → 缺省 32768（对齐 Qwen3-Embedding 官方 32K）
        monkeypatch.delenv("SEARCH_QUERY_MAX_TOKENS", raising=False)
        monkeypatch.delenv("EMBEDDER_MODEL", raising=False)
        text = "测" * 40000  # 40000 tokens > 32768
        result = prepare_search_query(text)
        assert result != text
        assert estimate_query_tokens(result) <= 32768

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "not-a-number")
        text = "短查询"
        # 非法值回退缺省，短文本不截断
        assert prepare_search_query(text) == text

    def test_non_positive_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "0")
        text = "短查询"
        # 非正值回退缺省，短文本不截断
        assert prepare_search_query(text) == text


class TestResolveContextWindow:
    def test_exact_model(self):
        assert _resolve_context_window("text-embedding-ada-002") == 8191

    def test_qwen3_family_prefix(self):
        # 同族变体按前缀命中，官方 32K
        assert _resolve_context_window("qwen3-embedding-8b") == 32768
        assert _resolve_context_window("qwen3-embedding-0.6b") == 32768
        assert _resolve_context_window("qwen3-embedding-4b") == 32768

    def test_text_embedding_3_family_prefix(self):
        assert _resolve_context_window("text-embedding-3-small") == 8191
        assert _resolve_context_window("text-embedding-3-large") == 8191

    def test_case_insensitive(self):
        assert _resolve_context_window("Qwen3-Embedding-8B") == 32768

    def test_platform_variant_prefix(self):
        # 平台派生名（量化/平台前缀）仍按族前缀命中
        assert _resolve_context_window("qwen3-embedding-8b-int4") == 32768

    def test_unknown_model_returns_none(self):
        assert _resolve_context_window("some-unknown-embedder") is None

    def test_empty_returns_none(self):
        assert _resolve_context_window("") is None


class TestMaxQueryTokens:
    def test_explicit_config_overrides_model_mapping(self, monkeypatch):
        # 显式配置优先于模型映射表
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "100")
        monkeypatch.setenv("EMBEDDER_MODEL", "qwen3-embedding-8b")
        assert _max_query_tokens() == 100

    def test_model_mapping_when_no_explicit_config(self, monkeypatch):
        monkeypatch.delenv("SEARCH_QUERY_MAX_TOKENS", raising=False)
        monkeypatch.setenv("EMBEDDER_MODEL", "qwen3-embedding-8b")
        assert _max_query_tokens() == 32768

    def test_text_embedding_3_mapping(self, monkeypatch):
        monkeypatch.delenv("SEARCH_QUERY_MAX_TOKENS", raising=False)
        monkeypatch.setenv("EMBEDDER_MODEL", "text-embedding-3-small")
        assert _max_query_tokens() == 8191

    def test_unknown_model_falls_back_to_default(self, monkeypatch):
        monkeypatch.delenv("SEARCH_QUERY_MAX_TOKENS", raising=False)
        monkeypatch.setenv("EMBEDDER_MODEL", "unknown-embedder")
        assert _max_query_tokens() == 32768

    def test_no_model_falls_back_to_default(self, monkeypatch):
        monkeypatch.delenv("SEARCH_QUERY_MAX_TOKENS", raising=False)
        monkeypatch.delenv("EMBEDDER_MODEL", raising=False)
        assert _max_query_tokens() == 32768

    def test_invalid_explicit_config_falls_back(self, monkeypatch):
        # 显式配置非法 → 回退（不查模型映射，直接回退缺省）
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "not-a-number")
        monkeypatch.setenv("EMBEDDER_MODEL", "qwen3-embedding-8b")
        assert _max_query_tokens() == 32768

    def test_non_positive_explicit_config_falls_back(self, monkeypatch):
        monkeypatch.setenv("SEARCH_QUERY_MAX_TOKENS", "0")
        monkeypatch.setenv("EMBEDDER_MODEL", "qwen3-embedding-8b")
        assert _max_query_tokens() == 32768


class TestParityWithSharedSpace:
    """_char_weight 本地复制（避开 shared_space/__init__ 重依赖链）的 drift 守卫。

    最小依赖环境（无 fastapi/pymysql）下 shared_space 不可导入 → importorskip 跳过；
    完整环境下断言两者同口径，防止本地副本与 shared_space.tokens 漂移。
    """

    def test_parity_with_shared_space_tokens(self):
        ss_tokens = pytest.importorskip("ksc_mem0_server.shared_space.tokens")
        cases = [
            "",
            "ascii only text",
            "你好世界",
            "mixed 你好 abc",
            "a" * 200,
            "测" * 200,
        ]
        for text in cases:
            assert estimate_query_tokens(text) == ss_tokens.estimate_tokens(text, "char_weighted"), (
                f"口径漂移: text={text!r}"
            )
