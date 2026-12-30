"""InputOperations 会话摘要 DAO 测试(真实 PG)。

迁移自 v2.4 test_input_operations.py 的 sessions summary 子集(09f6d49a):
content 取前 2 条可见非空消息,每条截断 256 字符。剥离 durable dispatch 测试
(feat 同步 add,无 claim/execute/due/finish/AsyncTaskManager)。
"""

from unittest.mock import MagicMock

import pytest

from ksc_mem0_server.input_operations import InputOperations


@pytest.fixture
def operations(product_pool):
    memory = MagicMock()
    ops = InputOperations(product_pool, "p", lambda: memory, retention_days=30)
    yield ops, memory


def test_list_sessions_content_takes_first_visible_message(operations):
    ops, _ = operations
    ops.admit("add", [], {"messages": [{"role": "user", "content": "请帮我安排周末行程。"}]}, user_id="u-1")
    item = ops.list_sessions(user_id="u-1")["results"][0]
    assert item["content"] == [{"role": "user", "content": "请帮我安排周末行程。"}]


def test_list_sessions_content_capped_at_two_messages(operations):
    """content 最多展示前 2 条可见消息,保持原顺序与 role。"""
    ops, _ = operations
    messages = [
        {"role": "user", "content": "第一条"},
        {"role": "assistant", "content": "第二条"},
        {"role": "user", "content": "第三条不应出现"},
    ]
    ops.admit("add", [], {"messages": messages}, user_id="u-1")
    item = ops.list_sessions(user_id="u-1")["results"][0]
    assert item["content"] == [
        {"role": "user", "content": "第一条"},
        {"role": "assistant", "content": "第二条"},
    ]


def test_list_sessions_content_truncated_to_256_chars(operations):
    """单条消息 content 截断到 256 个 Unicode 字符。"""
    ops, _ = operations
    long_text = "字" * 300
    ops.admit("add", [], {"messages": [{"role": "user", "content": long_text}]}, user_id="u-1")
    item = ops.list_sessions(user_id="u-1")["results"][0]
    assert len(item["content"]) == 1
    assert len(item["content"][0]["content"]) == 256
    assert item["content"][0]["content"] == "字" * 256


def test_list_sessions_content_skips_empty_messages(operations):
    """content 跳过空/非字符串消息,只取可见非空的前 2 条。"""
    ops, _ = operations
    messages = [
        {"role": "user", "content": ""},
        {"role": "assistant", "content": None},
        {"role": "user", "content": "可见第一条"},
        {"role": "assistant", "content": "可见第二条"},
    ]
    ops.admit("add", [], {"messages": messages}, user_id="u-1")
    item = ops.list_sessions(user_id="u-1")["results"][0]
    assert [m["content"] for m in item["content"]] == ["可见第一条", "可见第二条"]


def test_list_sessions_content_empty_array_when_no_visible_message(operations):
    """无可见正文时 content 为空数组。"""
    ops, _ = operations
    ops.admit("add", [], {"messages": [{"role": "user", "content": ""}, {"role": "assistant", "content": None}]}, user_id="u-1")
    item = ops.list_sessions(user_id="u-1")["results"][0]
    assert item["content"] == []
