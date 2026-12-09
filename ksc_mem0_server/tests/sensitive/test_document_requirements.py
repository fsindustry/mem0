"""Document expectations and regression boundaries for the approved program scope."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.services.memory_write import MemoryWriteService

from .document_cases import EXAMPLES, evaluate


@pytest.mark.parametrize("case", EXAMPLES, ids=lambda case: case["id"])
def test_all_document_examples(runtime, case):
    result = evaluate(runtime, case)
    # Still execute and collect actual results for excluded examples; they must
    # never be reported as implemented just because a negative happens to pass.
    if result["in_scope"]:
        assert result["status"] in ("PASS", "PASS_OVERRIDE"), result
        if result["status"] == "PASS_OVERRIDE":
            assert result["matches_document"] is False
            assert result["matches_current_policy"] is True
            assert result["user_override"]
    else:
        assert result["status"].startswith("EXCLUDED_")


APPROVED = [
    ({"metadata": {"password": 123}}, {"metadata": {"password": "<已脱敏_密码口令>"}}, "S003", "123"),
    ({"metadata": {"password": 0}}, {"metadata": {"password": "<已脱敏_密码口令>"}}, "S003", "0"),
    ({"metadata": {"password": 12.5}}, {"metadata": {"password": "<已脱敏_密码口令>"}}, "S003", "12.5"),
    (
        {"metadata": {"api_key": "opaque-freeform"}},
        {"metadata": {"api_key": "<已脱敏_API凭据>"}},
        "S006",
        "opaque-freeform",
    ),
    ({"text": 'api_key: "opaque-freeform"'}, {"text": 'api_key: "<已脱敏_API凭据>"'}, "S006", "opaque-freeform"),
    ({"text": "手机号：138678901234"}, {"text": "手机号：<已脱敏_手机号>"}, "S008", "138678901234"),
    ({"text": "手机号：123456789012"}, {"text": "手机号：<已脱敏_手机号>"}, "S008", "123456789012"),
    ({"text": "手机号：138 6789 01234"}, {"text": "手机号：<已脱敏_手机号>"}, "S008", "138 6789 01234"),
    ({"metadata": {"mobile": "123456789012"}}, {"metadata": {"mobile": "<已脱敏_手机号>"}}, "S008", "123456789012"),
    ({"metadata": {"mobile": 138678901234}}, {"metadata": {"mobile": "<已脱敏_手机号>"}}, "S008", "138678901234"),
    ({"text": "银行卡号：4111111111111112"}, {"text": "银行卡号：<已脱敏_银行卡>"}, "S007", "4111111111111112"),
    (
        {"metadata": {"bank_card": "4111 1111 1111 1112"}},
        {"metadata": {"bank_card": "<已脱敏_银行卡>"}},
        "S007",
        "4111 1111 1111 1112",
    ),
    (
        {"text": "Authorization: Basic dXNlcjpwYXNz"},
        {"text": "Authorization: Basic <已脱敏_API凭据>"},
        "S006",
        "dXNlcjpwYXNz",
    ),
    (
        {"metadata": {"Authorization": "Basic dXNlcjpwYXNz"}},
        {"metadata": {"Authorization": "Basic <已脱敏_API凭据>"}},
        "S006",
        "dXNlcjpwYXNz",
    ),
    ({"text": "ghp_" + "A" * 32 + "W8X9"}, {"text": "<已脱敏_API凭据>"}, "S006", "W8X9"),
    ({"text": "LTAI12345678Abcd8F92"}, {"text": "<云厂商AK_阿里云_LTAI****8F92>"}, "S004", "LTAI12345678Abcd8F92"),
]


@pytest.mark.parametrize("fields,expected,rid,secret", APPROVED)
def test_exact_formats_records_and_internal_roundtrip(runtime, fields, expected, rid, secret):
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields == expected
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["status"] == "FILTERED"
    assert record["hit_rules"][0]["rule_id"] == rid
    assert secret not in record["sanitized_context"]
    assert runtime.sanitizer.prepare_fields(expected, runtime.cache.snapshot(), allow_redacted=True).fields == expected
    for span in record["hit_spans"]:
        assert record["sanitized_context"][span["start"] : span["end"]].startswith("<")


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("fields,expected,rid,secret", APPROVED)
def test_safe_values_reach_execution_and_queue(runtime, mode, fields, expected, rid, secret):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    messages = [{"role": "user", "content": fields.get("text", "synthetic input")}]
    params = {"user_id": "document-synthetic", "infer": False}
    if "metadata" in fields:
        params["metadata"] = fields["metadata"]
    MemoryWriteService.add(memory, messages, params, mode=mode, task_manager=manager)
    kwargs = (manager.submit if mode == "async" else memory.add).call_args.kwargs
    assert kwargs["messages"][0]["content"] == expected.get("text", "synthetic input")
    if "metadata" in expected:
        assert kwargs["metadata"] == expected["metadata"]
    if secret not in ("0", "123"):
        assert secret not in json.dumps(kwargs, ensure_ascii=False)
    assert next(iter(runtime.store.records.values()))["status"] == "FILTERED"


@pytest.mark.parametrize("fields,expected,rid,secret", APPROVED)
def test_new_program_rules_obey_switch(runtime, fields, expected, rid, secret):
    runtime.cache.update([{"rule_id": rid, "status": 0}])
    if rid in ("S003", "S006") and "metadata" in fields:
        # Preserve the existing explicit-secret-field constraint when only its
        # rule is off; the product-wide switch still bypasses the whole module.
        with pytest.raises(SensitiveError):
            runtime.prepare_fields(fields, source="v1")
        return
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields == fields and prepared.observer is None


@pytest.mark.parametrize(
    "payload", ["qa_secret", "dXNlcjpwYXNz!tail", "dXNlcjpwYXNz=", "dXNlcjpwYXNz suffix", "YQ==", "A" * 16388]
)
def test_basic_invalid_or_ambiguous_values_are_blocked(runtime, payload):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"metadata": {"Authorization": "Basic " + payload}}, source="v1")
    row = next(iter(runtime.store.records.values()))
    assert row["status"] == "ERROR" and row["sanitized_context"] is None
    assert payload not in json.dumps(row, default=str)


def test_basic_colon_and_unicode_passwords_only_check_encoding(runtime):
    value = base64.b64encode("ops:中文:secret".encode()).decode()
    prepared = runtime.prepare_fields({"text": "Authorization: Basic " + value}, source="v1")
    assert prepared.fields["text"] == "Authorization: Basic <已脱敏_API凭据>"


def test_invalid_card_cannot_fall_back_to_a_partial_identity_mask(runtime):
    # This valid identity also has a bad Luhn checksum when used as a card.
    from ksc_mem0_server.sensitive.validators import luhn_ok

    value = "110101199003158814"
    assert not luhn_ok(value)
    prepared = runtime.prepare_fields({"text": "银行卡号：" + value}, source="v1")
    assert prepared.fields["text"] == "银行卡号：<已脱敏_银行卡>"


@pytest.mark.parametrize("payload", ["dXNlcjpwYXNz!tail", "dXNlcjpwYXNz=", "YQ==", "dXNlcjpwYXNz suffix"])
def test_basic_prose_never_accepts_a_valid_prefix_of_a_bad_payload(runtime, payload):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": "Authorization: Basic " + payload}, source="v1")


@pytest.mark.parametrize(
    "text",
    [
        'password="abc123',
        "password='ab'cd",
        "银行卡号：4111111111111111 2026",
        "手机号：13867890123 2026",
        "Driver={ODBC Driver};Server=host;PWD=demo",
    ],
)
def test_boundary_failures_remain_blocked(runtime, text):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": text}, source="v1")
