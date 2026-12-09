"""Protect explicit 12-digit phone candidates without manufacturing boundaries."""

import json

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError

VALUES = [
    "123456789012",
    "138 6789 01234",
    "123 4567 89012",
    "138-67890-1234",
    "1234-5678-9012",
    "+86 123456789012",
    "0086 138 6789 01234",
    "000000000000",
    "123\t4567\t89012",
]


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("structured", [False, True])
def test_complete_explicit_values_are_fully_protected(runtime, value, structured):
    fields = {"metadata": {"mobile": value}} if structured else {"text": f"手机号：{value}。继续处理"}
    expected = (
        {"metadata": {"mobile": "<已脱敏_手机号>"}} if structured else {"text": "手机号：<已脱敏_手机号>。继续处理"}
    )
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields == expected
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["status"] == "FILTERED"
    assert [(hit["rule_id"], hit["hit_count"]) for hit in record["hit_rules"]] == [("S008", 1)]
    assert value not in json.dumps(record, ensure_ascii=False, default=str)
    span = record["hit_spans"][0]
    assert record["sanitized_context"][span["start"] : span["end"]] == "<已脱敏_手机号>"
    assert runtime.sanitizer.prepare_fields(expected, runtime.cache.snapshot(), allow_redacted=True).fields == expected


@pytest.mark.parametrize(
    "value",
    [
        "13867890123 4",
        "13867890 2026",
        "13867890123 2026",
        "138 6789 01234 2026",
        "123456789012 2026",
        "138--6789-01234",
        "123456789012A",
        "123456789012-2026",
        "123456789012,2026",
    ],
)
@pytest.mark.parametrize("structured", [False, True])
def test_ambiguous_candidates_are_not_concatenated_or_truncated(runtime, value, structured):
    fields = {"metadata": {"mobile": value}} if structured else {"text": "手机号：" + value}
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields(fields, source="v1")
    assert error.value.status == 400
    record = next(iter(runtime.store.records.values()))
    assert record["status"] == "ERROR" and record["sanitized_context"] is None


@pytest.mark.parametrize("value", ["123456789012", "123 4567 89012", "业务编号：123456789012"])
def test_unlabelled_business_numbers_are_not_reclassified(runtime, value):
    prepared = runtime.prepare_fields({"text": value}, source="v1")
    assert prepared.fields["text"] == value and prepared.observer is None


def test_integer_metadata_and_valid_phone_format(runtime):
    prepared = runtime.prepare_fields({"metadata": {"mobile": 123456789012}}, source="v1")
    assert prepared.fields["metadata"]["mobile"] == "<已脱敏_手机号>"
    prepared = runtime.prepare_fields({"text": "手机号：+86 138-6789-0123"}, source="v1")
    assert prepared.fields["text"] == "手机号：<手机号_138****0123>"


@pytest.mark.parametrize("value", VALUES)
def test_parent_switch_keeps_the_original_scope(runtime, value):
    runtime.cache.update([{"rule_id": "S008", "status": 0}])
    fields = {"metadata": {"mobile": value}, "text": "手机号：" + value}
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields == fields and prepared.observer is None
