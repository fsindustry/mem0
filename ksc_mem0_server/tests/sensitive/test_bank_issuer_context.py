"""Issuer context protects complete cards without treating short bank codes as PANs."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.sensitive.errors import InvalidRules, SensitiveError
from ksc_mem0_server.sensitive.rules import (
    DEFINITION_MAP,
    _validate_matcher_config,
    matcher_definitions,
)
from ksc_mem0_server.services.memory_write import MemoryWriteService

BANKS = [
    ("交通银行", "622260120003456789", "交通银行"),
    ("邮储银行", "621599120003456783", "中国邮政储蓄银行"),
    ("中信银行", "622690120003456789", "中信银行"),
    ("民生银行", "622622120003456782", "中国民生银行"),
    ("光大银行", "622660120003456785", "中国光大银行"),
    ("华夏银行", "622630120003456782", "华夏银行"),
    ("广发银行", "622568120003456788", "广东发展银行"),
    ("平安银行", "622155120003456787", "平安银行"),
    ("兴业银行", "622909120003456786", "兴业银行"),
    ("浦发银行", "622521120003456784", "上海浦东发展银行"),
]


def valid_card(prefix, length):
    stem = prefix + "0" * (length - len(prefix) - 1)
    # Independent right-to-left Luhn calculation, including the candidate check digit.
    for last in "0123456789":
        digits = stem + last
        values = [int(c) * (2 if i % 2 else 1) for i, c in enumerate(reversed(digits))]
        if sum(value - 9 if value > 9 else value for value in values) % 10 == 0:
            return digits
    raise AssertionError("Unable to construct a checksum-valid card")


@pytest.mark.parametrize("bank,number,issuer", BANKS)
@pytest.mark.parametrize("connector", [":", "：", "=", "是", "为", " ", "\t", "", "|"])
def test_ten_original_cards_complete_output_record_spans_and_internal_snapshot(
    runtime, bank, number, issuer, connector
):
    label = f"😀我的{bank}{connector}"
    marker = f"<银行卡_{issuer}_{number[:6]}******{number[-4:]}>"
    expected = label + marker + "。保留后文"
    prepared = runtime.prepare_fields({"text": label + number + "。保留后文"}, source="v1")
    assert prepared.fields == {"text": expected}
    row = runtime.store.get_record(prepared.observer.record_id)
    assert row["status"] == "FILTERED" and row["total_hits"] == 1
    assert row["sanitized_context"] == expected and number not in expected
    assert [(hit["rule_id"], hit["hit_count"]) for hit in row["hit_rules"]] == [("S007", 1)]
    assert row["hit_rules"][0]["definition_version"] == DEFINITION_MAP["S007"]["definition_version"]
    assert len(row["hit_spans"]) == 1
    span = row["hit_spans"][0]
    assert expected[span["start"] : span["end"]] == marker
    assert (
        runtime.sanitizer.prepare_fields(prepared.fields, runtime.cache.snapshot(), allow_redacted=True).fields
        == prepared.fields
    )


@pytest.mark.parametrize("bank,number,issuer", BANKS)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_safe_messages_metadata_prompt_and_async_payload(runtime, bank, number, issuer, mode):
    raw = bank + "：" + number
    safe = bank + f"：<银行卡_{issuer}_{number[:6]}******{number[-4:]}>"
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="bank-issuer-event"))
    MemoryWriteService.add(
        memory,
        [{"role": "user", "content": raw}],
        {"user_id": "issuer-synthetic", "infer": False, "metadata": {"note": raw}, "prompt": raw},
        mode=mode,
        task_manager=manager,
    )
    executed, unused = (manager.submit, memory.add) if mode == "async" else (memory.add, manager.submit)
    executed.assert_called_once()
    unused.assert_not_called()
    kwargs = executed.call_args.kwargs
    assert kwargs["messages"] == [{"role": "user", "content": safe}]
    assert kwargs["metadata"] == {"note": safe} and kwargs["prompt"] == safe
    assert number not in json.dumps(kwargs, ensure_ascii=False)
    if mode == "async":
        assert kwargs["payload"]["messages"] == kwargs["messages"]
    row = next(iter(runtime.store.records.values()))
    assert row["total_hits"] == 3 and row["status"] == "FILTERED"


@pytest.mark.parametrize(
    "text",
    [
        "交通银行：95559",
        "交通银行：601328",
        "兴业银行：股票代码601166。",
        "交通银行：16至19位数字。",
        "交通银行：银行卡号为必填字段。",
        "中国银行推出新的服务。",
        "不存在的银行：622260120003456789",
        "622260120003456789",
        "平安：622260120003456789",
        "华夏：622260120003456789",
        "民生：622260120003456789",
    ],
)
def test_short_codes_descriptions_unknown_issuers_and_bare_numbers_are_unchanged(runtime, text):
    result = runtime.prepare_fields({"text": text}, source="v1")
    assert result.fields == {"text": text} and result.observer is None
    assert not runtime.store.records


@pytest.mark.parametrize("label", ["交行", "工行", "农行", "建行", "中行", "招行"])
def test_configured_unambiguous_aliases_supply_context_not_issuer_override(runtime, label):
    result = runtime.prepare_fields({"text": label + "：622260120003456789"}, source="v1")
    assert result.fields["text"] == label + "：<银行卡_交通银行_622260******6789>"


@pytest.mark.parametrize("length", range(13, 20))
def test_every_supported_continuous_length_is_masked(runtime, length):
    number = valid_card("622260", length)
    result = runtime.prepare_fields({"text": "交通银行：" + number}, source="v1")
    assert result.fields["text"] == f"交通银行：<银行卡_交通银行_{number[:6]}******{number[-4:]}>"


@pytest.mark.parametrize("length", [12, 20])
@pytest.mark.parametrize("field", [False, True])
def test_explicit_bank_fields_and_labels_reject_unsupported_lengths(runtime, length, field):
    number = valid_card("622260", length)
    fields = {"metadata": {"bank_card": number}} if field else {"text": "银行卡号：" + number}
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields(fields, source="v1")
    assert error.value.status == 400
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["sanitized_context"] is None


@pytest.mark.parametrize(
    "number",
    ["6222 6012 0003 4567 89", "6222-6012-0003-4567-89", "6222\t6012\t0003\t4567\t89", '"622260120003456789"'],
)
def test_grouped_and_quoted_values_preserve_the_complete_boundary(runtime, number):
    raw = "交通银行：" + number + "。"
    expected = (
        '交通银行："<银行卡_交通银行_622260******6789>"。'
        if number.startswith('"')
        else "交通银行：<银行卡_交通银行_622260******6789>。"
    )
    result = runtime.prepare_fields({"text": raw}, source="v1")
    assert result.fields["text"] == expected
    assert (
        runtime.sanitizer.prepare_fields(result.fields, runtime.cache.snapshot(), allow_redacted=True).fields
        == result.fields
    )


def test_numeric_bad_luhn_is_fully_masked_and_later_label_still_matches(runtime):
    text = "交通银行：622260120003456780；兴业银行：622909120003456786。"
    result = runtime.prepare_fields({"text": text}, source="v1")
    assert result.fields["text"] == "交通银行：<已脱敏_银行卡>；兴业银行：<银行卡_兴业银行_622909******6786>。"
    assert runtime.store.get_record(result.observer.record_id)["total_hits"] == 2


@pytest.mark.parametrize(
    "text",
    [
        "交通银行：622260120003456789 2026",
        "交通银行：622260120003456789 622909120003456786",
        "交通银行：62226012000345678901",
        "交通银行：622260120003456789abc",
        '交通银行："622260120003456789',
        "交通银行：<银行卡_交通银行_622260******6789>622260120003456789",
        "交通银行：<身份证_地区:未知地区_出生:1990年_性别:男_尾号881X>622260120003456789",
        "交通银行：<已脱敏_身份证>622260120003456789",
        "交通银行：<已脱敏>622260120003456789",
    ],
)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_ambiguous_values_block_before_business_or_queue(runtime, text, mode):
    memory = SimpleNamespace(add=MagicMock(), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock())
    with pytest.raises(HTTPException) as error:
        MemoryWriteService.add(
            memory, [{"role": "user", "content": text}], {"user_id": "issuer-boundary"}, mode=mode, task_manager=manager
        )
    assert error.value.status_code == 400
    memory.add.assert_not_called()
    manager.submit.assert_not_called()
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["sanitized_context"] is None and not row["hit_spans"]


def test_parent_switch_disables_issuer_context_too(runtime):
    runtime.cache.update([{"rule_id": "S007", "status": 0}])
    text = "交通银行：622260120003456789"
    result = runtime.prepare_fields({"text": text}, source="v1")
    assert result.fields["text"] == text and result.observer is None


def test_configured_dictionary_names_are_literal_cached_and_versioned(runtime):
    dictionaries = {key: dict(value) for key, value in runtime.cache.dictionaries.items()}
    dictionaries["banks"]["999999"] = "测试银行(甲)"
    store = runtime.store.__class__()
    current = SensitiveRuntime(store, config_store=store.config_store, enabled=True, dictionaries=dictionaries)
    current.initialize()
    try:
        number = valid_card("999999", 18)
        snapshot = current.cache.snapshot()
        assert snapshot.ruleset_version != runtime.cache.snapshot().ruleset_version
        result = current.prepare_fields({"text": "测试银行(甲)：" + number}, source="v1")
        assert result.fields["text"] == f"测试银行(甲)：<银行卡_测试银行(甲)_999999******{number[-4:]}>"
        assert (
            current.cache.snapshot().compiled["S007"][0]["issuer_label_pattern"]
            is snapshot.compiled["S007"][0]["issuer_label_pattern"]
        )
        assert isinstance(snapshot.compiled["S007"][0]["issuer_aliases"], tuple)
    finally:
        current.cache.stop()
        current.cache.join(1)


def test_configured_aliases_still_protect_values_when_issuer_dictionary_is_missing(runtime):
    store = runtime.store.__class__()
    current = SensitiveRuntime(store, config_store=store.config_store, enabled=True, dictionaries={})
    current.initialize()
    try:
        result = current.prepare_fields({"text": "交通银行：622260120003456789"}, source="v1")
        assert result.fields["text"] == "交通银行：<银行卡_未知银行_622260******6789>"
    finally:
        current.cache.stop()
        current.cache.join(1)


def test_issuer_scope_changes_definition_version_without_a_new_public_switch():
    assert (
        DEFINITION_MAP["S007"]["definition_version"]
        != "0396a3296dc82ce6dfbb0cf731f98c92f9acd09adb5ac8d72ea79ae73a5ced28"
    )
    assert len(matcher_definitions(DEFINITION_MAP["S007"])) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer_aliases", "交通银行"),
        ("issuer_aliases", [123]),
        ("issuer_aliases", [" "]),
        ("issuer_label_pattern", "no-placeholder"),
        ("issuer_value_pattern", None),
    ],
)
def test_issuer_configuration_is_validated(field, value):
    matchers = copy.deepcopy(matcher_definitions(DEFINITION_MAP["S007"]))
    matchers[0][field] = value
    with pytest.raises(InvalidRules):
        _validate_matcher_config(matchers)
