"""parse_messages 单元测试:验证角色前缀/空内容跳过/未知角色/长会话线性。"""

import pytest

from mem0.memory.utils import parse_messages


class TestParseMessages:
    def test_basic_roles(self):
        messages = [
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        assert parse_messages(messages) == "system: be helpful\nuser: hello\nassistant: hi there\n"

    def test_empty_messages(self):
        assert parse_messages([]) == ""

    def test_skip_none_content(self):
        # assistant tool-call message with no content key is skipped
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "1"}]},
            {"role": "user", "content": "hi"},
        ]
        assert parse_messages(messages) == "user: hi\n"

    def test_skip_none_content_value(self):
        messages = [
            {"role": "user", "content": None},
            {"role": "assistant", "content": "ok"},
        ]
        assert parse_messages(messages) == "assistant: ok\n"

    def test_unknown_role_skipped(self):
        messages = [
            {"role": "tool", "content": "result"},
            {"role": "user", "content": "q"},
        ]
        assert parse_messages(messages) == "user: q\n"

    def test_no_trailing_newline_when_all_skipped(self):
        assert parse_messages([{"role": "assistant", "tool_calls": []}]) == ""

    @pytest.mark.parametrize("role,prefix", [
        ("system", "system: "),
        ("user", "user: "),
        ("assistant", "assistant: "),
    ])
    def test_prefix_format(self, role, prefix):
        assert parse_messages([{"role": role, "content": "x"}]) == f"{prefix}x\n"

    def test_long_conversation_linear(self):
        # regression: append+join must stay linear and produce identical output
        # to the previous concatenation form.
        messages = [{"role": "user", "content": f"msg-{i}"} for i in range(2000)]
        result = parse_messages(messages)
        assert result.count("\n") == 2000
        assert result.startswith("user: msg-0\n")
        assert result.endswith("user: msg-1999\n")
