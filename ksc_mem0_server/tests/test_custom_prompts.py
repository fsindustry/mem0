"""Prompt 片段化 + 自定义组装器(含 global 类型)测试(迁移自 mem0_3,改 import 路径)。

验证点:
- PUBLIC_FRAGMENTS 含五类非业务约束片段;
- build_custom_eventlog_prompt 保留默认完整 prompt(含 _QUALITY/_EXAMPLES),
  自定义指令作为业务倾向补充拼接到后面,不替换系统部分;
- 组装顺序:默认 prompt → 安全守卫 → 业务提取倾向补充;
- 安全守卫强制输入/输出格式/公共约束不可被自定义改变;
- global 类型 custom_instructions 作为补充段一部分注入;
- 默认 EVENTLOG_EXTRACTION_PROMPT 字节级不变(回归)。

注:mem0_3 的 test_format_observation_date_strips_tz 依赖 _format_observation_date,
feat 的 extraction/memory.py 未迁该函数(属 B3 两步抽取范围),此处暂不迁该用例。
"""

import re
import unittest

from ksc_mem0_server.extraction.prompts import (
    _CUSTOM_STRATEGY_SAFETY_GUARD,
    _EVENTLOG_EXAMPLES,
    _EVENTLOG_INPUTS,
    _EVENTLOG_OUTPUT_FORMAT,
    _EVENTLOG_QUALITY,
    _EVENTLOG_ROLE,
    _EXTRACTION_INTEGRITY,
    _EXTRACTION_QUALITY_SHARED_A,
    _EXTRACTION_QUALITY_SHARED_B,
    EVENTLOG_EXTRACTION_PROMPT,
    NON_EMPTY_EXTRACTION_RULE,
    PUBLIC_FRAGMENTS,
    TEMPORAL_NORMALIZATION_INSTRUCTIONS,
    build_custom_eventlog_prompt,
)

from mem0.configs.prompts import _EXTRACTION_JSON_RULES


class PublicFragmentsTests(unittest.TestCase):
    """公共片段层内容与完整性。"""

    def test_public_fragments_contains_all_non_business_constraints(self):
        """PUBLIC_FRAGMENTS 须含五类非业务约束片段(决策 G:SHARED_A 归公共层)。"""
        for frag in (
            _EXTRACTION_QUALITY_SHARED_A,
            _EXTRACTION_QUALITY_SHARED_B,
            _EXTRACTION_INTEGRITY,
            TEMPORAL_NORMALIZATION_INSTRUCTIONS,
            NON_EMPTY_EXTRACTION_RULE,
        ):
            self.assertIn(frag, PUBLIC_FRAGMENTS, f"公共层缺失片段: {frag[:30]!r}")

    def test_public_fragments_excludes_business_fragments(self):
        """公共层不含业务倾向片段(_QUALITY/_EXAMPLES 是 EventLog 专用业务层)。"""
        self.assertNotIn(_EVENTLOG_QUALITY, PUBLIC_FRAGMENTS)
        self.assertNotIn(_EVENTLOG_EXAMPLES, PUBLIC_FRAGMENTS)


class BuildCustomEventlogPromptTests(unittest.TestCase):
    """自定义 EventLog prompt 组装器(修订版:拼接补充,不替换)。"""

    def test_keeps_default_quality_and_examples(self):
        """修订:自定义组装保留默认 _QUALITY/_EXAMPLES,不替换。"""
        prompt = build_custom_eventlog_prompt("提取价格敏感表达")

        # 默认完整 prompt 全部保留(含业务倾向的 _QUALITY/_EXAMPLES)
        self.assertIn(EVENTLOG_EXTRACTION_PROMPT, prompt)
        self.assertIn(_EVENTLOG_QUALITY, prompt)
        self.assertIn(_EVENTLOG_EXAMPLES, prompt)

    def test_custom_supplement_appended_after_default(self):
        """自定义指令作为补充拼接到默认 prompt 之后(不替换、不插入系统部分中间)。"""
        prompt = build_custom_eventlog_prompt("重点提取订单意图")

        default_end = prompt.find(_EVENTLOG_OUTPUT_FORMAT) + len(_EVENTLOG_OUTPUT_FORMAT)
        business_pos = prompt.find("重点提取订单意图")

        # 默认 prompt 完整出现在自定义指令之前
        self.assertGreater(business_pos, default_end)

    def test_fixed_assembly_order(self):
        """组装顺序:默认 prompt → 安全守卫 → 业务提取倾向补充。"""
        prompt = build_custom_eventlog_prompt("重点提取订单意图")

        default_pos = prompt.find(EVENTLOG_EXTRACTION_PROMPT)
        guard_pos = prompt.find(_CUSTOM_STRATEGY_SAFETY_GUARD)
        business_pos = prompt.find("重点提取订单意图")

        for pos in (default_pos, guard_pos, business_pos):
            self.assertGreater(pos, -1)

        self.assertLess(default_pos, guard_pos)
        self.assertLess(guard_pos, business_pos)

    def test_safety_guard_always_present(self):
        """安全守卫强制存在,即使 strategy_prompt 为空。"""
        prompt = build_custom_eventlog_prompt("")
        self.assertIn(_CUSTOM_STRATEGY_SAFETY_GUARD, prompt)

        prompt_none = build_custom_eventlog_prompt(None)
        self.assertIn(_CUSTOM_STRATEGY_SAFETY_GUARD, prompt_none)

    def test_safety_guard_constraints_text(self):
        """安全守卫含输入/输出格式/公共约束不可改变的强制约束文字。"""
        prompt = build_custom_eventlog_prompt("x")
        self.assertIn("输入字段定义", prompt)
        self.assertIn("输出格式契约", prompt)
        self.assertIn("公共约束", prompt)
        self.assertIn("以系统部分为准", prompt)

    def test_default_prompt_is_prefix(self):
        """默认完整 EVENTLOG_EXTRACTION_PROMPT 是组装结果的前缀(未被改写)。"""
        prompt = build_custom_eventlog_prompt("业务指令")
        self.assertTrue(prompt.startswith(EVENTLOG_EXTRACTION_PROMPT))

    def test_empty_strategy_prompt_keeps_skeleton(self):
        """空业务指令仍保留默认 prompt + 安全守卫。"""
        prompt = build_custom_eventlog_prompt("")
        self.assertTrue(prompt.startswith(EVENTLOG_EXTRACTION_PROMPT))
        self.assertIn(_CUSTOM_STRATEGY_SAFETY_GUARD, prompt)

    def test_global_custom_instructions_in_supplement_section(self):
        """global custom_instructions 作为补充段一部分,位于安全守卫之后。"""
        prompt = build_custom_eventlog_prompt(
            "提取订单意图",
            custom_instructions="全局规则:所有记忆须标注来源渠道",
        )

        global_pos = prompt.find("全局规则:所有记忆须标注来源渠道")
        guard_pos = prompt.find(_CUSTOM_STRATEGY_SAFETY_GUARD)
        business_pos = prompt.find("提取订单意图")

        self.assertGreater(business_pos, guard_pos)
        self.assertGreater(global_pos, business_pos)
        self.assertIn("# 用户自定义规则（global）", prompt)

    def test_global_only_without_strategy_prompt(self):
        """仅有 global 指令(无 fact 业务指令)时仍正常组装补充段。"""
        prompt = build_custom_eventlog_prompt(
            "", custom_instructions="全局规则:记忆须带时间戳"
        )
        self.assertTrue(prompt.startswith(EVENTLOG_EXTRACTION_PROMPT))
        self.assertIn("全局规则:记忆须带时间戳", prompt)
        self.assertIn(_CUSTOM_STRATEGY_SAFETY_GUARD, prompt)


class DefaultPromptRegressionTests(unittest.TestCase):
    """默认 EVENTLOG_EXTRACTION_PROMPT 字节级不变(回归保护)。"""

    def test_default_prompt_unchanged(self):
        """默认 prompt 仍按原顺序含全部片段,PUBLIC_FRAGMENTS 新增不破坏既有常量。"""
        expected = (
            _EVENTLOG_ROLE
            + _EVENTLOG_INPUTS
            + _EVENTLOG_QUALITY
            + _EXTRACTION_QUALITY_SHARED_A
            + _EXTRACTION_QUALITY_SHARED_B
            + _EXTRACTION_INTEGRITY
            + _EVENTLOG_EXAMPLES
            + TEMPORAL_NORMALIZATION_INSTRUCTIONS
            + NON_EMPTY_EXTRACTION_RULE
            + _EVENTLOG_OUTPUT_FORMAT
            + _EXTRACTION_JSON_RULES
        )
        self.assertEqual(EVENTLOG_EXTRACTION_PROMPT, expected)

    def test_public_fragments_components_all_in_default(self):
        """公共片段的各组成部分都出现在默认 prompt 中(默认 prompt 含全部公共约束)。"""
        for frag in (
            _EXTRACTION_QUALITY_SHARED_A,
            _EXTRACTION_QUALITY_SHARED_B,
            _EXTRACTION_INTEGRITY,
            TEMPORAL_NORMALIZATION_INSTRUCTIONS,
            NON_EMPTY_EXTRACTION_RULE,
        ):
            self.assertIn(frag, EVENTLOG_EXTRACTION_PROMPT)


class ObservationDatePrecisionTests(unittest.TestCase):
    """observation_date 精度到秒:秒级 ISO 透传进 prompt,不截断到天。"""

    def test_second_precision_observation_date_in_prompt(self):
        """显式传秒级 observation_date → 原样出现在 prompt 的 Observation Date 段。"""
        from ksc_mem0_server.extraction.prompt_builder import (
            generate_episode_extraction_prompt,
        )

        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
            observation_date="2026-08-26 12:34:56",
        )
        self.assertIn("2026-08-26 12:34:56", prompt)

    def test_default_observation_date_is_second_precision(self):
        """不传 observation_date → fallback 取当前,秒级无时区(YYYY-MM-DD HH:MM:SS,非纯天级)。"""
        from ksc_mem0_server.extraction.prompt_builder import (
            generate_episode_extraction_prompt,
        )

        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
        )
        match = re.search(r"## Observation Date\s+(.+)", prompt)
        self.assertIsNotNone(match, "prompt 缺 Observation Date 段")
        date_str = match.group(1).strip()
        self.assertRegex(date_str, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertNotRegex(date_str, r"^\d{4}-\d{2}-\d{2}$")

    def test_day_level_input_passed_through_unchanged(self):
        """调用方传天级字符串 → 原样透传(不强制重格式化,向后兼容)。"""
        from ksc_mem0_server.extraction.prompt_builder import (
            generate_episode_extraction_prompt,
        )

        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
            observation_date="2026-08-26",
        )
        self.assertIn("2026-08-26", prompt)


if __name__ == "__main__":
    unittest.main()
