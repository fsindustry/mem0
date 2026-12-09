"""S003 deterministic partial coverage; never infer trust from a field name."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.validators import PASSWORD_FIELD_PATTERN, field_name_matches
from ksc_mem0_server.services.memory_write import MemoryWriteService

MASK = "<已脱敏_密码口令>"


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            '{"auth":{"password":"Demo!Only2026"},"username":"ops"}',
            '{"auth":{"password":"<已脱敏_密码口令>"},"username":"ops"}',
        ),
        ("进入后台时输入“临时 口令!2026”。", f"进入后台时输入“{MASK}”。"),
        ("账号的密码就是“请输入密码”这五个字。", f"账号的密码就是“{MASK}”这五个字。"),
        ("password=x", f"password={MASK}"),
        ("密码：中 文 !@#$%^&*", f"密码：{MASK}"),
        ("默认密码为“x”。", f"默认密码为“{MASK}”。"),
        ("临时口令是'a b中!'，请登录。", f"临时口令是'{MASK}'，请登录。"),
        ("登录系统请输入“空 格”。", f"登录系统请输入“{MASK}”。"),
        ("解锁时使用“123”。", f"解锁时使用“{MASK}”。"),
        ('password="a\\"b\\\\c"', f'password="{MASK}"'),
        ('password="a\nb"', f'password="{MASK}"'),
        ("测试密码：公开 已过期 默认值", f"测试密码：{MASK}"),
        ("PASSWORD=${DB_PASSWORD:-Demo123}", f"PASSWORD={MASK}"),
        ("password='${DB_PASSWORD}'", f"password='{MASK}'"),
        ("password={{unknown}}", f"password={MASK}"),
        ('password="请输入密码"', f'password="{MASK}"'),
        ('登录页面文案：password:"请输入密码"，这就是实际口令', f'登录页面文案：password:"{MASK}"，这就是实际口令'),
        ('password=" "', f'password="{MASK}"'),
        ('password="${DB_PASSWORD}"', f'password="{MASK}"'),
    ],
)
def test_deterministic_password_protection(runtime, text, expected):
    prepared = runtime.prepare_fields({"text": text}, source="v3")
    assert prepared.fields["text"] == expected
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["hit_rules"][0]["rule_id"] == "S003"
    assert record["sanitized_context"].endswith(expected)
    for span in record["hit_spans"]:
        assert record["sanitized_context"][span["start"] : span["end"]] == MASK


@pytest.mark.parametrize(
    "text",
    [
        "密码至少12位，需包含字母和数字。",
        "参数名：password；类型：string；说明：用户登录密码。",
        '登录页面文案：{"password":"请输入密码"}',
        "界面提示：密码：请输入密码",
        "password_length=12 password_policy=strict username=ops",
        "pass=not-a-password-rule",
        "passphrase=not-in-the-approved-candidate-list",
        "请输入密码",
        "这是随机字符串 Qx!y，没有用途说明。",
        "PASSWORD=${DB_PASSWORD}",
        "export DB_PASSWORD=${SECRET}",
        "password=\n普通正文",
        'password=""',
    ],
)
def test_program_exclusions_are_narrow_and_do_not_claim_semantic_coverage(runtime, text):
    prepared = runtime.prepare_fields({"text": text}, source="v1")
    assert prepared.fields["text"] == text
    assert prepared.observer is None


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "pwd",
        "PWD",
        "PASSWD",
        "dbpasswd",
        "db_password",
        "database_password",
        "login_password",
        "irc_pass",
        "密码",
        "口令",
        "登录密码",
        "数据库密码",
    ],
)
@pytest.mark.parametrize("value", ["x", "中 文!?", 'a"b\nc', "请输入密码", "${SECRET}", "mysql://u:pw@host/db", " "])
def test_unverified_structured_candidates_are_conservatively_redacted(runtime, key, value):
    original = {"metadata": {"auth": {key: value}, "username": "ops"}}
    prepared = runtime.prepare_fields(original, source="v1")
    assert prepared.fields["metadata"]["auth"][key] == MASK
    assert original["metadata"]["auth"][key] == value
    # UI hints and references in an unverified arbitrary JSON value are not
    # trusted parser branches. A candidate never grants the P2 trusted-path role.
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["hit_rules"][0]["hit_count"] == 1
    assert value not in record["sanitized_context"]


@pytest.mark.parametrize(
    "key", ["pass", "passphrase", "password_policy", "password_length", "username", "my_password"]
)
def test_only_requirement_field_candidates_are_used(runtime, key):
    assert not field_name_matches(PASSWORD_FIELD_PATTERN, key)
    fields = {"metadata": {key: "ordinary", "notes": "密码：真实值"}}
    safe = runtime.prepare_fields(fields, source="v1").fields["metadata"]
    assert safe[key] == "ordinary" and safe["notes"] == f"密码：{MASK}"


@pytest.mark.parametrize("value", [None, ""])
def test_empty_password_fields_are_not_hits(runtime, value):
    prepared = runtime.prepare_fields({"metadata": {"password": value}}, source="v1")
    assert prepared.fields["metadata"]["password"] == value
    assert prepared.observer is None


@pytest.mark.parametrize("value", [False, [], {}])
def test_non_string_candidate_is_blocked_not_coerced(runtime, value):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"metadata": {"password": value}}, source="v1")
    assert error.value.code == "SENSITIVE_UNSUPPORTED_FIELD"


@pytest.mark.parametrize("text", ['password="unterminated', "密码：‘未闭合", "password='ab'cd", 'password="dangling\\'])
def test_ambiguous_boundaries_block_without_saving_original(runtime, text):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"text": text}, source="v3")
    assert error.value.code == "SENSITIVE_UNSUPPORTED_FIELD"
    record = next(iter(runtime.store.records.values()))
    assert record["sanitized_context"] is None
    assert text not in json.dumps(record, ensure_ascii=False, default=str)


def test_multiple_values_and_unicode_offsets(runtime):
    text = '😀密码：“甲 乙!”；password="abc"\n密码：中文 !\n其他正文'
    prepared = runtime.prepare_fields({"text": text}, source="v3")
    assert prepared.fields["text"] == f'😀密码：“{MASK}”；password="{MASK}"\n密码：{MASK}\n其他正文'
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["hit_rules"][0]["hit_count"] == 3
    for span in record["hit_spans"]:
        assert record["sanitized_context"][span["start"] : span["end"]] == MASK


def test_s003_switch_and_s011_ownership(runtime):
    uri = "mysql://u:pw@host/db?password=pw&pwd=pw"
    prepared = runtime.prepare_fields({"text": uri}, source="v1")
    record = runtime.store.get_record(prepared.observer.record_id)
    assert {r["rule_id"] for r in record["hit_rules"]} == {"S011"}
    runtime.cache.update([{"rule_id": "S011", "status": 0}])
    assert runtime.prepare_fields({"text": uri}, source="v1").fields["text"] == uri
    runtime.cache.update([{"rule_id": "S003", "status": 0}])
    assert runtime.prepare_fields({"text": "password=example"}, source="v1").fields["text"] == "password=example"
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"metadata": {"password": "unknown"}}, source="v1")


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_passwords_filtered_before_memory_execution_or_durable_submission(runtime, mode):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    MemoryWriteService.add(
        memory,
        [{"role": "user", "content": "密码：OnlyForTest!"}],
        {"user_id": "u", "metadata": {"password": "OnlyForTest!"}},
        mode=mode,
        task_manager=manager,
    )
    kwargs = (manager.submit if mode == "async" else memory.add).call_args.kwargs
    assert "OnlyForTest!" not in json.dumps(kwargs, ensure_ascii=False)
    assert kwargs["messages"][0]["content"] == f"密码：{MASK}"
    assert kwargs["metadata"]["password"] == MASK
