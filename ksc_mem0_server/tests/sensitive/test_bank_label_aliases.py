"""Protect the 15 original QA inputs, with explicit and generic label boundaries."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from ksc_mem0_server.sensitive.errors import InvalidRules, SensitiveError
from ksc_mem0_server.sensitive.rules import (
    DEFINITION_MAP,
    _validate_matcher_config,
    matcher_definitions,
)
from ksc_mem0_server.services.memory_write import MemoryWriteService

from .test_bank_issuer_context import valid_card

QA_CASES = [
    ("银行卡号：622588021589346789", "银行卡号：<银行卡_招商银行_622588******6789>"),
    (
        "工资卡号 622588021589346789，开户行招商银行。",
        "工资卡号 <银行卡_招商银行_622588******6789>，开户行招商银行。",
    ),
    ("卡号是 622588021589346789", "卡号是 <银行卡_招商银行_622588******6789>"),
    ("card_no=622588021589346789", "card_no=<银行卡_招商银行_622588******6789>"),
    ("账号为 622588021589346789", "账号为 <银行卡_招商银行_622588******6789>"),
    ("银行卡号：622260120003456789", "银行卡号：<银行卡_交通银行_622260******6789>"),
    ("银行账号：6225880000000000028", "银行账号：<银行卡_招商银行_622588******0028>"),
    ("储蓄卡号：6225880000000000036", "储蓄卡号：<银行卡_招商银行_622588******0036>"),
    ("借记卡号：6225880000000000044", "借记卡号：<银行卡_招商银行_622588******0044>"),
    ("信用卡号：6225880000000000051", "信用卡号：<银行卡_招商银行_622588******0051>"),
    ("卡号：6225880000000000069", "卡号：<银行卡_招商银行_622588******0069>"),
    ("收款账号：6225880000000000077", "收款账号：<银行卡_招商银行_622588******0077>"),
    ("打款账户：6225880000000000085", "打款账户：<银行卡_招商银行_622588******0085>"),
    ("对私账户：6225880000000000093", "对私账户：<银行卡_招商银行_622588******0093>"),
    ("工资卡：6225880000000000101", "工资卡：<银行卡_招商银行_622588******0101>"),
]
NEW_LABELS = ["银行账号", "储蓄卡号", "借记卡号", "信用卡号", "收款账号", "打款账户", "对私账户", "工资卡", "card_no"]
ALL_LABELS = NEW_LABELS + ["卡号", "账号"]
BEFORE_ALIAS_VERSION = "d6076ee7ac40e2c0bd3eee0ec0800d50cc0dde2b5cbeac04c6af39760a021048"


@pytest.mark.parametrize("raw,expected", QA_CASES)
def test_original_qa_complete_output_record_and_internal_snapshot(runtime, raw, expected):
    # Exact original input: no contextual prefix that could accidentally trigger another label.
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields == {"text": expected}
    row = runtime.store.get_record(prepared.observer.record_id)
    assert row["status"] == "FILTERED" and row["total_hits"] == 1
    assert row["sanitized_context"] == expected
    assert [(h["rule_id"], h["hit_count"]) for h in row["hit_rules"]] == [("S007", 1)]
    assert row["hit_rules"][0]["definition_version"] == DEFINITION_MAP["S007"]["definition_version"]
    assert len(row["hit_spans"]) == 1
    span = row["hit_spans"][0]
    assert expected[span["start"] : span["end"]].startswith("<银行卡_")
    assert runtime.sanitizer.prepare_fields(prepared.fields, runtime.cache.snapshot(), allow_redacted=True).fields == {
        "text": expected
    }


@pytest.mark.parametrize("raw,expected", QA_CASES)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_safe_execution_parameters_and_payload(runtime, raw, expected, mode):
    response = {"results": [{"id": "bank-alias-memory", "memory": expected, "memory_type": "raw"}]}
    memory = SimpleNamespace(add=MagicMock(return_value=response), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="bank-alias-event"))
    result = MemoryWriteService.add(
        memory,
        [{"role": "user", "content": raw}],
        {"user_id": "bank-alias-synthetic", "infer": False, "metadata": {"note": raw}, "prompt": raw},
        mode=mode,
        task_manager=manager,
    )
    executed, unused = (manager.submit, memory.add) if mode == "async" else (memory.add, manager.submit)
    executed.assert_called_once()
    unused.assert_not_called()
    kwargs = executed.call_args.kwargs
    assert kwargs["messages"] == [{"role": "user", "content": expected}]
    assert kwargs["metadata"] == {"note": expected} and kwargs["prompt"] == expected
    row = next(iter(runtime.store.records.values()))
    assert row["total_hits"] == 3 and row["status"] == "FILTERED"
    if mode == "async":
        assert result == "bank-alias-event" and kwargs["payload"]["messages"] == kwargs["messages"]
    else:
        assert result == response and row["related_targets"][0]["preview"] == expected


@pytest.mark.parametrize("label", ALL_LABELS)
@pytest.mark.parametrize("connector", [":", "：", "=", "是", "为", " ", ""])
def test_connectors_bad_luhn_full_protection_and_preserved_context(runtime, label, connector):
    prefix = "😀" + label + connector
    prepared = runtime.prepare_fields({"text": prefix + "4111111111111112。保留后文"}, source="v1")
    assert prepared.fields == {"text": prefix + "<已脱敏_银行卡>。保留后文"}
    assert runtime.store.get_record(prepared.observer.record_id)["total_hits"] == 1


@pytest.mark.parametrize("label", NEW_LABELS)
def test_new_explicit_structured_fields(runtime, label):
    prepared = runtime.prepare_fields({"metadata": {label: "622588021589346789"}}, source="v1")
    assert prepared.fields == {"metadata": {label: "<银行卡_招商银行_622588******6789>"}}
    assert runtime.store.get_record(prepared.observer.record_id)["total_hits"] == 1


@pytest.mark.parametrize("label", ["卡号", "账号"])
@pytest.mark.parametrize("length", range(13, 20))
def test_generic_labels_support_all_card_lengths(runtime, label, length):
    value = valid_card("622588", length)
    raw = label + "：" + value
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    expected = label + f"：<银行卡_招商银行_622588******{value[-4:]}>"
    assert prepared.fields == {"text": expected}


@pytest.mark.parametrize("label", ["卡号", "账号", "card_no"])
@pytest.mark.parametrize(
    "value,marker",
    [
        ("5555 5555 5555 4444", "<银行卡_未知银行_555555******4444>"),
        ("3782 822463 10005", "<银行卡_未知银行_378282******0005>"),
        ("4111-1111-1111-1112", "<已脱敏_银行卡>"),
    ],
)
def test_grouped_values_are_complete_and_survive_snapshot_validation(runtime, label, value, marker):
    prepared = runtime.prepare_fields({"text": label + "：" + value + "。保留后文"}, source="v1")
    assert prepared.fields == {"text": label + "：" + marker + "。保留后文"}
    assert runtime.sanitizer.prepare_fields(prepared.fields, runtime.cache.snapshot(), allow_redacted=True).fields == (
        prepared.fields
    )


@pytest.mark.parametrize("label", NEW_LABELS)
def test_new_explicit_fields_do_not_silently_accept_short_values(runtime, label):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"metadata": {label: "12345678"}}, source="v1")
    assert error.value.status == 400


@pytest.mark.parametrize("label", ALL_LABELS)
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "value",
    [
        "622588021589346789 2026",
        "622588021589346789 6225880000000000028",
        '"622588021589346789',
        "622588021589346789abc",
        "62258802158934678901",
        "<银行卡_招商银行_622588******6789>622588021589346789",
    ],
)
def test_ambiguous_values_block_before_business_or_queue(runtime, label, mode, value):
    memory = SimpleNamespace(add=MagicMock(), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock())
    with pytest.raises(HTTPException) as error:
        MemoryWriteService.add(
            memory,
            [{"role": "user", "content": label + "：" + value}],
            {"user_id": "bank-alias-boundary"},
            mode=mode,
            task_manager=manager,
        )
    assert error.value.status_code == 400
    memory.add.assert_not_called()
    manager.submit.assert_not_called()
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["sanitized_context"] is None and not row["hit_spans"]
    assert value not in json.dumps(row, ensure_ascii=False, default=str)


@pytest.mark.parametrize(
    "text",
    [
        "会员卡号：622588021589346789",
        "会员的卡号是 622588021589346789",
        "社交账号为 622588021589346789",
        "业务账号：622588021589346789",
        "订单账号：622588021589346789",
        "QQ账号：622588021589346789",
        "mycard_no=622588021589346789",
        "credit_card_no=622588021589346789",
        "card_no_suffix=622588021589346789",
        "账号为 alice_2026",
        "账号：123456789012",
        "卡号是 12345678",
        "账号为必填字段。",
        "卡号为16至19位数字。",
        "card_no为字符串类型。",
        "银行账号为16至19位数字。",
        "622588021589346789",
    ],
)
def test_non_financial_compound_labels_short_accounts_and_descriptions_are_unchanged(runtime, text):
    prepared = runtime.prepare_fields({"text": text}, source="v1")
    assert prepared.fields == {"text": text} and prepared.observer is None
    assert not runtime.store.records


@pytest.mark.parametrize("prefix", ["", "我的", "本人的"])
@pytest.mark.parametrize("label", ["卡号", "账号"])
def test_generic_label_independent_boundary_and_safe_following_match(runtime, prefix, label):
    text = f"会员卡号：12345678；{prefix}{label}为622588021589346789。保留后文"
    prepared = runtime.prepare_fields({"text": text}, source="v1")
    assert prepared.fields == {
        "text": f"会员卡号：12345678；{prefix}{label}为<银行卡_招商银行_622588******6789>。保留后文"
    }
    assert runtime.store.get_record(prepared.observer.record_id)["total_hits"] == 1


def test_uppercase_body_assignment_and_casefolded_structured_alias(runtime):
    prepared = runtime.prepare_fields(
        {"text": 'CARD_NO="622588021589346789"', "metadata": {" CARD_NO ": "4111111111111112"}}, source="v1"
    )
    assert prepared.fields == {
        "text": 'CARD_NO="<银行卡_招商银行_622588******6789>"',
        "metadata": {" CARD_NO ": "<已脱敏_银行卡>"},
    }


@pytest.mark.parametrize("raw,expected", QA_CASES)
def test_parent_rule_off_applies_to_all_new_aliases(runtime, raw, expected):
    runtime.cache.update([{"rule_id": "S007", "status": 0}])
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields == {"text": raw} and prepared.observer is None
    assert not runtime.store.records


def test_definition_version_and_cached_patterns_change_with_alias_scope(runtime):
    assert DEFINITION_MAP["S007"]["definition_version"] != BEFORE_ALIAS_VERSION
    snapshot = runtime.cache.snapshot()
    assert len(snapshot.compiled["S007"]) == 1
    assert (
        snapshot.compiled["S007"][0]["generic_label_pattern"]
        is runtime.cache.snapshot().compiled["S007"][0]["generic_label_pattern"]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("generic_label_pattern", None),
        ("generic_label_pattern", 123),
        ("generic_value_pattern", ""),
        ("generic_value_pattern", []),
    ],
)
def test_generic_configuration_is_validated(field, value):
    matchers = copy.deepcopy(matcher_definitions(DEFINITION_MAP["S007"]))
    matchers[0][field] = value
    with pytest.raises(InvalidRules):
        _validate_matcher_config(matchers)
