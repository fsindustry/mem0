"""Number-label contract and regressions found in 79086880 review."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.rules import DEFINITION_MAP, fingerprint
from ksc_mem0_server.services.memory_write import MemoryWriteService

CASES = [
    ("工资卡号为", "5555 5555 5555 4444", "<银行卡_未知银行_555555******4444>", "S007"),
    ("银行卡号=", "378282246310005", "<银行卡_未知银行_378282******0005>", "S007"),
    ("工资卡号=", "62258812345678905", "<银行卡_招商银行_622588******8905>", "S007"),
    ("手机号为", "13112345678", "<手机号_131****5678>", "S008"),
    ("手机号=", "18912345678", "<手机号_189****5678>", "S008"),
    ("注册手机为", "19912345678", "<手机号_199****5678>", "S008"),
    ("手机号码为", "+86 131-1234-5678", "<手机号_131****5678>", "S008"),
    ("联系电话=", "0086 189 1234 5678", "<手机号_189****5678>", "S008"),
    ("银行卡号为", "4111111111111112", "<已脱敏_银行卡>", "S007"),
    ("手机号为", "123456789012", "<已脱敏_手机号>", "S008"),
]
BOUNDARIES = [
    ("银行卡号为4111111111111111 2026", "SENSITIVE_AMBIGUOUS_BANK_VALUE"),
    ("银行卡号=5555 5555 5555 4444 2026", "SENSITIVE_AMBIGUOUS_BANK_VALUE"),
    ("工资卡号为4111111111111111 5555555555554444", "SENSITIVE_AMBIGUOUS_BANK_VALUE"),
    ("手机号为13812345678 2026", "SENSITIVE_UNSUPPORTED_FIELD"),
    ("手机号=123456789012 2026", "SENSITIVE_UNSUPPORTED_FIELD"),
    ('手机号为"13812345678', "SENSITIVE_UNSUPPORTED_FIELD"),
    ("手机号为11位数字13812345678", "SENSITIVE_UNSUPPORTED_FIELD"),
    ("手机号为11位数字 13812345678", "SENSITIVE_UNSUPPORTED_FIELD"),
    ("银行卡号为16至19位数字4111111111111111", "SENSITIVE_AMBIGUOUS_BANK_VALUE"),
]
DESCRIPTIONS = [
    "手机号为必填字段。",
    "手机号为11位数字。",
    "银行卡号为字符串类型。",
    "银行卡号为16至19位数字。",
]
BASELINE = json.loads((Path(__file__).parent / "fixtures/number_label_version_baseline.json").read_text())


@pytest.mark.parametrize("label,value,marker,rid", CASES)
def test_complete_output_hits_spans_versions_and_snapshot(runtime, label, value, marker, rid):
    raw, expected = f"😀{label}{value}。保留后文", f"😀{label}{marker}。保留后文"
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields == {"text": expected}
    row = runtime.store.get_record(prepared.observer.record_id)
    policy = runtime.cache.snapshot()
    assert row["status"] == "FILTERED" and row["sanitized_context"] == expected
    assert row["total_hits"] == 1
    assert [(h["rule_id"], h["hit_count"]) for h in row["hit_rules"]] == [(rid, 1)]
    assert row["hit_rules"][0]["definition_version"] == DEFINITION_MAP[rid]["definition_version"]
    assert row["ruleset_version"] == policy.ruleset_version
    assert row["rules_revision"] == policy.rules_revision
    assert row["policy_version"] == fingerprint(
        {
            "status": runtime.config.snapshot().status,
            "ruleset_version": policy.ruleset_version,
            "rules_revision": policy.rules_revision,
        }
    )
    assert len(row["hit_spans"]) == 1
    span = row["hit_spans"][0]
    assert expected[span["start"] : span["end"]] == marker
    assert value not in row["sanitized_context"]
    assert runtime.sanitizer.prepare_fields(prepared.fields, policy, allow_redacted=True).fields == prepared.fields


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("label,value,marker,rid", CASES)
def test_safe_execution_parameters_and_async_payload(runtime, mode, label, value, marker, rid):
    raw, expected = f"{label}{value}。保留后文", f"{label}{marker}。保留后文"
    response = {"results": [{"id": "number-label-memory", "memory": expected, "memory_type": "raw"}]}
    memory = SimpleNamespace(add=MagicMock(return_value=response), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="number-label-event"))
    result = MemoryWriteService.add(
        memory,
        [{"role": "user", "content": raw}],
        {"user_id": "copula-synthetic", "infer": False, "metadata": {"note": raw}, "prompt": raw},
        mode=mode,
        task_manager=manager,
    )
    call = manager.submit if mode == "async" else memory.add
    call.assert_called_once()
    kwargs = call.call_args.kwargs
    assert kwargs["messages"] == [{"role": "user", "content": expected}]
    assert kwargs["metadata"] == {"note": expected} and kwargs["prompt"] == expected
    assert value not in json.dumps(kwargs, ensure_ascii=False)
    assert len(runtime.store.records) == 1
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "FILTERED" and row["hit_rules"][0]["rule_id"] == rid
    assert row["hit_rules"][0]["hit_count"] == 3
    if mode == "async":
        assert result == "number-label-event"
        assert kwargs["payload"]["messages"] == kwargs["messages"]
        memory.add.assert_not_called()
    else:
        assert result == response
        assert row["related_targets"][0]["preview"] == expected
        manager.submit.assert_not_called()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("text,code", BOUNDARIES)
def test_ambiguous_values_block_before_business_or_submission(runtime, mode, text, code):
    memory, manager = SimpleNamespace(add=MagicMock()), SimpleNamespace(submit=MagicMock())
    with pytest.raises(HTTPException) as error:
        MemoryWriteService.add(
            memory,
            [{"role": "user", "content": text}],
            {"user_id": "copula-synthetic", "infer": False},
            mode=mode,
            task_manager=manager,
        )
    assert error.value.status_code == 400 and code in str(error.value.detail)
    memory.add.assert_not_called()
    manager.submit.assert_not_called()
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["error_code"] == code
    assert row["sanitized_context"] is None and not row["hit_spans"]
    assert text not in json.dumps(row, ensure_ascii=False, default=str)


@pytest.mark.parametrize("label,value,marker,rid", CASES)
def test_parent_rule_disable_is_effective(runtime, label, value, marker, rid):
    runtime.cache.update([{"rule_id": rid, "status": 0}])
    raw = label + value
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields["text"] == raw and prepared.observer is None
    assert not runtime.store.records


@pytest.mark.parametrize(
    "text", ["5555 5555 5555 4444", "378282246310005", "13112345678", "+86 131-1234-5678", "0086 189 1234 5678"]
)
def test_bare_originals_are_a_scope_control_not_a_filtered_acceptance_claim(runtime, text):
    # Current label-only scope is intentional in this control. This does not
    # assert that the original QA request to protect bare cards is satisfied.
    prepared = runtime.prepare_fields({"text": text}, source="v1")
    assert prepared.fields["text"] == text and prepared.observer is None
    assert not runtime.store.records


@pytest.mark.parametrize("text", DESCRIPTIONS)
def test_descriptions_without_values_should_pass_unchanged(runtime, text):
    prepared = runtime.prepare_fields({"text": text}, source="v1")
    assert prepared.fields["text"] == text and prepared.observer is None
    assert not runtime.store.records


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("text", DESCRIPTIONS)
def test_descriptions_reach_business_or_async_submission(runtime, text, mode):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="description-event"))
    messages = [{"role": "user", "content": text}]
    MemoryWriteService.add(
        memory,
        messages,
        {"user_id": "description-synthetic", "infer": False, "metadata": {"note": text}, "prompt": text},
        mode=mode,
        task_manager=manager,
    )
    call, unused = (manager.submit, memory.add) if mode == "async" else (memory.add, manager.submit)
    call.assert_called_once()
    unused.assert_not_called()
    kwargs = call.call_args.kwargs
    assert kwargs["messages"] == messages
    assert kwargs["metadata"] == {"note": text} and kwargs["prompt"] == text
    if mode == "async":
        assert kwargs["payload"]["messages"] == messages
    assert not runtime.store.records


@pytest.mark.parametrize("connector", [":", "：", "=", "是", "为"])
@pytest.mark.parametrize(
    "label,description,value,marker",
    [
        ("手机号", "11位数字", "13112345678", "<手机号_131****5678>"),
        ("银行卡号", "16至19位数字", "4111111111111112", "<已脱敏_银行卡>"),
    ],
)
def test_format_exclusion_does_not_hide_later_actual_values(runtime, connector, label, description, value, marker):
    prefix = f"{label}{connector}{description}，实际"
    raw = prefix + label + connector + value + "。"
    prepared = runtime.prepare_fields({"text": raw}, source="v1")
    assert prepared.fields["text"] == prefix + label + connector + marker + "。"
    row = runtime.store.get_record(prepared.observer.record_id)
    assert row["total_hits"] == 1 and row["status"] == "FILTERED"


@pytest.mark.parametrize("key,value", [("phone_number", "11位数字"), ("bank_card_number", "16至19位数字")])
def test_format_exclusion_never_bypasses_structured_field_validation(runtime, key, value):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"metadata": {key: value}}, source="v1")
    assert error.value.status == 400


@pytest.mark.parametrize("rid", ["S007", "S008"])
def test_expanded_rule_definition_should_differ_from_pre_expansion_baseline(rid):
    # Frozen historical hashes avoid a dependency on Git/deep history in CI.
    assert DEFINITION_MAP[rid]["definition_version"] != BASELINE["definition_versions"][rid]
