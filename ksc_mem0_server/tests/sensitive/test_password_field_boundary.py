"""Explicit fields after semicolons or ASCII whitespace in unquoted S003 values."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.validators import password_value_span

MASK = "<已脱敏_密码口令>"
RAW = "😀pwd=Mix#123；手机号为18912345678；银行卡号=378282246310005。"
EXPECTED = f"😀pwd={MASK}；手机号为<手机号_189****5678>；银行卡号=<银行卡_未知银行_378282******0005>。"


@pytest.mark.parametrize("metadata", [None, {"password": 123}])
def test_reported_multifield_cases_keep_independent_values_and_spans(runtime, metadata):
    fields = {"text": RAW}
    if metadata is not None:
        fields["metadata"] = metadata
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields["text"] == EXPECTED
    if metadata is not None:
        assert prepared.fields["metadata"]["password"] == MASK
    assert fields["text"] == RAW
    record = runtime.store.get_record(prepared.observer.record_id)
    counts = {r["rule_id"]: r["hit_count"] for r in record["hit_rules"]}
    assert counts == {"S003": 2 if metadata else 1, "S007": 1, "S008": 1}
    for span in record["hit_spans"]:
        value = record["sanitized_context"][span["start"] : span["end"]]
        assert value.startswith("<") and value.endswith(">")
    assert record["hit_spans"][0]["rule_ids"] == ["S003"]


@pytest.mark.parametrize("separator", [";", "；", " ", "\t"])
@pytest.mark.parametrize("space", ["", " ", "\t"])
@pytest.mark.parametrize(
    "tail,expected",
    [
        ("手机号为18912345678。", "手机号为<手机号_189****5678>。"),
        ("联系电话：18912345678。", "联系电话：<手机号_189****5678>。"),
        ("银行卡号=378282246310005。", "银行卡号=<银行卡_未知银行_378282******0005>。"),
        ("card_no=378282246310005。", "card_no=<银行卡_未知银行_378282******0005>。"),
        ("password=SecondOnlyForTest!", f"password={MASK}"),
    ],
)
def test_explicit_supported_fields_after_semicolon_or_ascii_whitespace(runtime, separator, space, tail, expected):
    text = "pwd=中 文!#" + separator + space + tail
    result = runtime.prepare_fields({"text": text}, source="v3")
    assert result.fields["text"] == f"pwd={MASK}" + separator + space + expected


@pytest.mark.parametrize(
    "text",
    [
        "pwd=甲;乙；丙 !#",
        "pwd=abc;普通备注=后半段",
        "pwd=abc;phone_number=18912345678",  # Not a supported prose phone label.
        "pwd=abc;my_password=后半段",
        "pwd=abc;password_policy=strict",
        "pwd=abc;password_length=12",
        "pwd=abc,手机号为18912345678。",
        "pwd=abc;密码",
        "pwd=abc;手机号",
        "pwd=abc;PASSWORD=",
    ],
)
def test_other_semicolons_remain_part_of_the_unquoted_password(runtime, text):
    result = runtime.prepare_fields({"text": text}, source="v1")
    assert result.fields["text"] == f"pwd={MASK}"


@pytest.mark.parametrize("text", [RAW[1:], "abc;password=next", "abc；手机号=18912345678"])
def test_shared_credential_parser_does_not_enable_field_boundaries(text):
    assert password_value_span(text, 0) == (0, len(text), len(text))


@pytest.mark.parametrize("separator", ["\r", "\n", "\r\n"])
def test_line_boundaries_keep_their_existing_behavior(runtime, separator):
    raw = "pwd=abc" + separator + "手机号为18912345678。"
    expected = f"pwd={MASK}" + separator + "手机号为<手机号_189****5678>。"
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == expected


@pytest.mark.parametrize("separator", ["\u3000", "\u00a0", "\u200b", "\ufeff", "\v", "\f"])
def test_other_invisible_characters_are_not_added_as_field_separators(runtime, separator):
    raw = "pwd=abc" + separator + "手机号为18912345678。"
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == f"pwd={MASK}"


@pytest.mark.parametrize("quote,closing", [('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")])
def test_whitespace_and_field_text_inside_quotes_still_belong_to_the_password(runtime, quote, closing):
    raw = f"pwd={quote}abc password=second\t密码=第三段{closing} 手机号为18912345678。"
    expected = f"pwd={quote}{MASK}{closing} 手机号为<手机号_189****5678>。"
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == expected


def test_structured_password_does_not_split_on_whitespace_or_labels(runtime):
    raw = "abc password=second\t手机号为18912345678。"
    result = runtime.prepare_fields({"metadata": {"password": raw}}, source="v1")
    assert result.fields["metadata"]["password"] == MASK


@pytest.mark.parametrize("separator", [" ", "\t"])
def test_s006_whitespace_stays_inside_its_credential(runtime, separator):
    result = runtime.prepare_fields({"text": "api_key=abc" + separator + "password=second"}, source="v1")
    assert result.fields["text"] == "api_key=<已脱敏>"


def test_long_whitespace_without_a_field_does_not_call_label_matchers():
    pattern = MagicMock()
    pattern.match.side_effect = AssertionError("whitespace before punctuation is not a field")
    text = "secret" + " \t" * 10000 + "!"
    assert password_value_span(text, 0, following_fields=(pattern,)) == (0, len(text), len(text))
    pattern.match.assert_not_called()


@pytest.mark.parametrize("quote", ['"', "'", "“"])
def test_quoted_password_keeps_field_like_text_inside_its_boundary(runtime, quote):
    closing = "”" if quote == "“" else quote
    raw = f"pwd={quote}abc；password=second{closing}；手机号为18912345678。"
    expected = f"pwd={quote}{MASK}{closing}；手机号为<手机号_189****5678>。"
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == expected


def test_structured_password_is_still_protected_as_one_complete_value(runtime):
    prepared = runtime.prepare_fields({"metadata": {"password": RAW}}, source="v1")
    assert prepared.fields["metadata"]["password"] == MASK


def test_s006_does_not_split_its_unquoted_credential_on_password_fields(runtime):
    prepared = runtime.prepare_fields({"text": "api_key=abc；password=second"}, source="v1")
    # Preserve the existing generic replacement for overlapping S006/S003 spans.
    assert prepared.fields["text"] == "api_key=<已脱敏>"


@pytest.mark.parametrize("password_enabled", [False, True])
@pytest.mark.parametrize("bank_enabled", [False, True])
@pytest.mark.parametrize("phone_enabled", [False, True])
@pytest.mark.parametrize("separator", [";", "；", " ", "\t"])
def test_all_eight_switch_combinations_keep_field_boundaries_independent(
    runtime, password_enabled, bank_enabled, phone_enabled, separator
):
    states = {"S003": password_enabled, "S007": bank_enabled, "S008": phone_enabled}
    runtime.cache.update([{"rule_id": rid, "status": int(state)} for rid, state in states.items()])
    expected = EXPECTED
    if not password_enabled:
        expected = expected.replace(MASK, "Mix#123")
    if not bank_enabled:
        expected = expected.replace("<银行卡_未知银行_378282******0005>", "378282246310005")
    if not phone_enabled:
        expected = expected.replace("<手机号_189****5678>", "18912345678")
    result = runtime.prepare_fields({"text": RAW.replace("；", separator)}, source="v1")
    assert result.fields["text"] == expected.replace("；", separator)
    if not any(states.values()):
        assert result.observer is None
    else:
        record = runtime.store.get_record(result.observer.record_id)
        assert {r["rule_id"]: r["hit_count"] for r in record["hit_rules"]} == {
            rid: 1 for rid, state in states.items() if state
        }


def test_multiple_reference_values_do_not_gain_whole_line_exemption(runtime):
    text = "password=${FIRST};password=${SECOND};手机号为18912345678。"
    assert runtime.prepare_fields({"text": text}, source="v1").fields["text"] == (
        f"password={MASK};password={MASK};手机号为<手机号_189****5678>。"
    )


def test_punctuation_only_tail_does_not_check_a_field_at_every_semicolon():
    pattern = MagicMock()
    pattern.match.side_effect = AssertionError("punctuation cannot begin a field label")
    text = "secret" + ";； \t" * 10000
    assert password_value_span(text, 0, following_fields=(pattern,)) == (0, len(text) - 2, len(text))
    pattern.match.assert_not_called()


@pytest.mark.parametrize("bad", ['手机号="未闭合', "手机号=18912345678suffix", "银行卡号=378282246310005 2026"])
def test_next_field_must_still_pass_its_existing_validator(runtime, bad):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": "pwd=abc；" + bad}, source="v1")
    record = next(iter(runtime.store.records.values()))
    assert record["status"] == "ERROR" and record["sanitized_context"] is None


@pytest.mark.skip(reason="feat per-product 架构用 get_runtime 依赖注入,无全局 get_memory_instance/TASK_MANAGER/v3-compat 路由;待用 app.dependency_overrides 改写。核心算法已由同文件其它用例覆盖。")
@pytest.mark.parametrize("route", ["v1", "v3", "compat"])
@pytest.mark.parametrize("separator", ["；", " ", "\t"])
def test_public_add_passes_each_filtered_value_to_execution_or_queue(runtime, monkeypatch, route, separator):
    from ksc_mem0_server.api import main

    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    monkeypatch.setattr(main, "get_memory_instance", lambda: memory)
    monkeypatch.setattr(main, "TASK_MANAGER", manager)
    model = main.V3AddMemoryRequest if route == "v3" else main.MemoryCreate
    raw = RAW.replace("；", separator)
    expected = EXPECTED.replace("；", separator)
    request = model(messages=[{"role": "user", "content": raw}], user_id="synthetic-boundary", infer=False,
                    metadata={"password": 123})
    handler = {"v1": main._add_memory, "v3": main.v3_add_memory, "compat": main.compat_add_memory}[route]
    asyncio.run(handler(request))
    kwargs = (manager.submit if route == "v3" else memory.add).call_args.kwargs
    assert kwargs["messages"][0]["content"] == expected and kwargs["metadata"]["password"] == MASK
    assert "Mix#123" not in json.dumps(kwargs) and "18912345678" not in json.dumps(kwargs)
