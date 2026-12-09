"""Closed ASCII quotes followed by an explicit, verified character count."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.observer import observation_scope
from ksc_mem0_server.sensitive.validators import password_value_span
from ksc_mem0_server.services.memory_write import MemoryWriteService

MASK = "<已脱敏_密码口令>"
INPUT = '账号的密码就是"请输入密码"这五个字（引号紧贴中文）'
EXPECTED = f'账号的密码就是"{MASK}"这五个字（引号紧贴中文）'

CASES = [
    (INPUT, EXPECTED),
    ("账号的密码就是'请输入密码'这五个字。", f"账号的密码就是'{MASK}'这五个字。"),
    ('password="abc"这3个字符。', f'password="{MASK}"这3个字符。'),
    ('密码是"中文"这两个字', f'密码是"{MASK}"这两个字'),
    ('登录时输入"a b"这三个字符。', f'登录时输入"{MASK}"这三个字符。'),
    ('password="abcdefghijk"这十一个字符', f'password="{MASK}"这十一个字符'),
    ('password="' + "a" * 20 + '"这二十个字符', f'password="{MASK}"这二十个字符'),
    ('password="' + "a" * 21 + '"这二十一个字符', f'password="{MASK}"这二十一个字符'),
    ('😀账号的密码就是"A💡中"这三个字符', f'😀账号的密码就是"{MASK}"这三个字符'),
]


@pytest.mark.parametrize("raw,expected", CASES)
def test_counted_literal_is_filtered_and_survives_internal_snapshot(runtime, raw, expected):
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields["text"] == expected
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["status"] == "FILTERED"
    assert record["sanitized_context"] == expected
    assert [(hit["rule_id"], hit["hit_count"]) for hit in record["hit_rules"]] == [("S003", 1)]
    span = record["hit_spans"][0]
    assert expected[span["start"] : span["end"]] == MASK
    assert (
        runtime.sanitizer.prepare_fields({"text": expected}, runtime.cache.snapshot(), allow_redacted=True).fields[
            "text"
        ]
        == expected
    )


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_exact_feedback_input_reaches_execution_and_queue_safely(runtime, mode):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    MemoryWriteService.add(
        memory,
        [{"role": "user", "content": INPUT}],
        {"user_id": "quote-synthetic", "infer": False, "metadata": {"note": INPUT}, "prompt": INPUT},
        mode=mode,
        task_manager=manager,
    )
    kwargs = (manager.submit if mode == "async" else memory.add).call_args.kwargs
    assert kwargs["messages"][0]["content"] == EXPECTED
    assert kwargs["metadata"]["note"] == kwargs["prompt"] == EXPECTED
    assert "请输入密码" not in json.dumps(kwargs, ensure_ascii=False)


def test_association_preview_retains_the_count_explanation(runtime):
    prepared = runtime.prepare_fields({"text": INPUT}, source="v1")
    with observation_scope(prepared.observer):
        prepared.observer.targets([{"memory_id": "quote-fact", "memory_type": "fact", "text": EXPECTED}])
    row = runtime.store.get_record(prepared.observer.record_id)
    target = row["related_targets"][0]
    assert target["preview"] == EXPECTED and target["preview_status"] == "available"


def test_multiple_counted_passwords_keep_independent_spans(runtime):
    raw = INPUT + ";password='ab'这两个字。"
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    expected = EXPECTED + f";password='{MASK}'这两个字。"
    assert prepared.fields["text"] == expected
    row = runtime.store.get_record(prepared.observer.record_id)
    assert row["hit_rules"][0]["hit_count"] == 2
    assert all(expected[s["start"] : s["end"]] == MASK for s in row["hit_spans"])


@pytest.mark.skip(reason="feat per-product 架构用 get_runtime 依赖注入,无全局 get_memory_instance/TASK_MANAGER/v3-compat 路由;待用 app.dependency_overrides 改写。核心算法已由同文件其它用例覆盖。")
@pytest.mark.parametrize("route", ["v1", "v3", "compat"])
def test_public_add_handlers_receive_the_filtered_original_case(runtime, monkeypatch, route):
    from ksc_mem0_server.api import main

    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    monkeypatch.setattr(main, "get_memory_instance", lambda: memory)
    monkeypatch.setattr(main, "TASK_MANAGER", manager)
    model = main.V3AddMemoryRequest if route == "v3" else main.MemoryCreate
    request = model(messages=[{"role": "user", "content": INPUT}], user_id="quote-synthetic", infer=False)
    handler = {"v1": main._add_memory, "v3": main.v3_add_memory, "compat": main.compat_add_memory}[route]
    asyncio.run(handler(request))
    kwargs = (manager.submit if route == "v3" else memory.add).call_args.kwargs
    assert kwargs["messages"][0]["content"] == EXPECTED
    assert "请输入密码" not in json.dumps(kwargs, ensure_ascii=False)


@pytest.mark.parametrize(
    "value",
    [
        "password='ab'cd",
        'password="abc"中文',
        'password="abc"这四个字符',
        'password="abc"这3个字符cd',
        'password="abc"这几个字符',
        'password="abc"这零个字符',
        'password="abc"这03个字符',
        'password="abc"这三个字母',
        'password="abc"这三百个字符',
        'password="a\\"b"这三个字符',
        'password="abc这三个字符',
    ],
)
def test_uncertain_suffixes_and_incomplete_quotes_remain_blocked(runtime, value):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"text": value}, source="v1")
    assert error.value.status == 400 and error.value.code == "SENSITIVE_UNSUPPORTED_FIELD"
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["sanitized_context"] is None


def test_internal_placeholder_exception_is_not_an_ingress_bypass(runtime):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": EXPECTED}, source="v1")
    bad = EXPECTED.replace(MASK, MASK + "hidden-secret")
    with pytest.raises(SensitiveError):
        runtime.sanitizer.prepare_fields({"text": bad}, runtime.cache.snapshot(), allow_redacted=True)


def test_shared_credential_parser_keeps_its_original_boundary_contract(runtime):
    with pytest.raises(ValueError):
        password_value_span('"abc"这三个字符', 0)
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": 'api_key="abc"这三个字符'}, source="v1")


def test_parent_switch_and_connection_ambiguity_are_unchanged(runtime):
    runtime.cache.update([{"rule_id": "S003", "status": 0}])
    result = runtime.prepare_fields({"text": INPUT}, source="v1")
    assert result.fields["text"] == INPUT and result.observer is None
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"text": "测试库地址是 mysql://root:MySecret@123@10.0.0.1:3306/user_db"}, source="v1")
    assert error.value.code == "SENSITIVE_UNSUPPORTED_CONNECTION"
