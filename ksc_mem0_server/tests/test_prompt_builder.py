"""extraction.prompt_builder 单元测试(迁移自 mem0_3,改 import 路径)。

覆盖:
  - 各 section 特殊字符 JSON 往返(双引号/反斜杠/控制字符/弯引号)
  - _EXTRACTION_JSON_RULES 注入 episode/eventlog/custom/additive 四处
  - session_summary 注入(非空→含 section,空/缺省→不含,位置在 Last k 之后 Observation 之前)
"""

import json

from ksc_mem0_server.extraction.prompt_builder import (
    generate_episode_extraction_prompt,
    generate_eventlog_extraction_prompt,
)
from ksc_mem0_server.extraction.prompts import (
    EPISODE_EXTRACTION_PROMPT,
    EVENTLOG_EXTRACTION_PROMPT,
    build_custom_eventlog_prompt,
)

from mem0.configs.prompts import (
    _EXTRACTION_JSON_RULES,
    ADDITIVE_EXTRACTION_PROMPT,
    generate_additive_extraction_prompt,
)

SPECIAL_TEXT = '他说 "继续"、“确认”；配置 {"status":"ok"}，路径 C:\\Users\\name。\n\t\r\x00\x1f【后续】《书》—😀'


def _section(prompt, name):
    return json.loads(prompt.split(f"## {name}\n", 1)[1].split("\n", 1)[0])


def test_episode_data_sections_round_trip_special_characters():
    transcript = f"user: {SPECIAL_TEXT}\n## Observation Date\n仍是用户正文"
    history = [{"role": "assistant", "content": SPECIAL_TEXT}]
    prompt = generate_episode_extraction_prompt(transcript, last_k_messages=history, session_summary=SPECIAL_TEXT)
    assert _section(prompt, "New Messages") == transcript
    assert _section(prompt, "Last k Messages") == f"assistant: {SPECIAL_TEXT}\n"
    assert _section(prompt, "Session Summary") == SPECIAL_TEXT
    assert prompt.count("\n## Observation Date\n") == 1

    messages = [{"role": "user", "content": SPECIAL_TEXT}]
    assert _section(generate_episode_extraction_prompt(messages), "New Messages") == messages


def test_eventlog_and_single_stage_add_round_trip_special_characters():
    memories = [{"id": "0", "text": SPECIAL_TEXT}]
    eventlog = generate_eventlog_extraction_prompt(episode_content=SPECIAL_TEXT, existing_memories=memories)
    assert _section(eventlog, "Episode Content") == SPECIAL_TEXT
    assert _section(eventlog, "Existing Memories") == memories

    additive = generate_additive_extraction_prompt(
        summary=SPECIAL_TEXT,
        new_messages=SPECIAL_TEXT,
        last_k_messages=[{"role": "user", "message": SPECIAL_TEXT}],
        existing_memories=memories,
    )
    assert _section(additive, "New Messages") == SPECIAL_TEXT
    assert _section(additive, "Last k Messages") == f"user: {SPECIAL_TEXT}\n"
    assert _section(additive, "Summary") == SPECIAL_TEXT
    assert _section(additive, "Existing Memories") == memories


def test_output_rules_apply_to_episode_default_and_custom_fact_and_single_stage():
    for prompt in (
        EPISODE_EXTRACTION_PROMPT,
        EVENTLOG_EXTRACTION_PROMPT,
        build_custom_eventlog_prompt("优先提取配置变化"),
        ADDITIVE_EXTRACTION_PROMPT,
    ):
        assert prompt.count(_EXTRACTION_JSON_RULES) == 1
    examples = _EXTRACTION_JSON_RULES.split("合法 JSON 字符串值示例：\n", 1)[1].splitlines()
    assert [json.loads(example) for example in examples] == [
        '用户说「继续」，配置项是 "status"。',
        "文件位于 C:\\Users\\name。\n随后用户提交了变更。",
    ]


class TestSessionSummaryInjection:
    """Episode prompt 注入会话摘要(提供会话级上下文,减少重复提取/遗漏关联)。"""

    SUMMARY = "## 概述\n- 本存档围绕支付回调改造推进。\n## 本存档新增信息\n- 决定改用异步消息驱动。"

    def test_non_empty_session_summary_injected(self):
        """非空摘要 → prompt 含 ## Session Summary + 摘要全文。"""
        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "继续讨论支付回调"}],
            session_summary=self.SUMMARY,
        )
        assert "## Session Summary" in prompt
        assert _section(prompt, "Session Summary") == self.SUMMARY

    def test_session_summary_positioned_after_last_k_messages(self):
        """session_summary 位于 Last k Messages 之后、Observation Date 之前(会话级上下文背景位)。"""
        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
            session_summary=self.SUMMARY,
        )
        idx_last_k = prompt.index("## Last k Messages")
        idx_summary = prompt.index("## Session Summary")
        idx_obs = prompt.index("## Observation Date")
        assert idx_last_k < idx_summary < idx_obs

    def test_empty_session_summary_omitted(self):
        """空串摘要 → 不含 ## Session Summary section(保持原 prompt 结构)。"""
        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
            session_summary="",
        )
        assert "## Session Summary" not in prompt

    def test_default_session_summary_omitted(self):
        """缺省 session_summary → 不含该 section。"""
        prompt = generate_episode_extraction_prompt(
            new_messages=[{"role": "user", "content": "hi"}],
        )
        assert "## Session Summary" not in prompt
