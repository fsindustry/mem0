"""S004 display follows the user's vendor + first/last four mask policy."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from ksc_mem0_server.sensitive.sanitizer import SensitiveSanitizer
from ksc_mem0_server.services.memory_write import MemoryWriteService

CASES = [
    ("LTAI" + "0123456789ab" + "8F92", "阿里云"),
    ("LTAI" + "01234567" + "8F92", "阿里云"),
    ("LTAI" + "0123456789abcdef" + "8F92", "阿里云"),
    ("AKID" + "A1" * 14 + "8F92", "腾讯云"),
    ("ALTAK-" + "a" * 17 + "8F92", "百度云"),
    ("ALTAK" + "a" * 17 + "8F92", "百度云"),
    ("JDC_" + "AB" * 12 + "8F92", "京东云"),
    ("AKLT" + "A_9-" * 4 + "8F92", "金山云"),
    ("AKIA" + "AB12" * 3 + "8F92", "AWS"),
    ("ASIA" + "AB12" * 3 + "8F92", "AWS"),
]


@pytest.mark.parametrize("value,vendor", CASES)
@pytest.mark.parametrize("structured", [False, True])
def test_exact_vendor_mask_records_and_snapshot(runtime, value, vendor, structured):
    fields = {"metadata": {"access_key_id": value}} if structured else {"text": "AK：" + value + "。保留说明"}
    marker = f"<云厂商AK_{vendor}_{value[:4]}****{value[-4:]}>"
    expected = {"metadata": {"access_key_id": marker}} if structured else {"text": "AK：" + marker + "。保留说明"}
    prepared = runtime.prepare_fields(fields, source="v1")
    assert prepared.fields == expected
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["status"] == "FILTERED"
    assert [(h["rule_id"], h["hit_count"]) for h in record["hit_rules"]] == [("S004", 1)]
    assert value not in json.dumps(record, ensure_ascii=False, default=str)
    assert value[4:-4] not in record["sanitized_context"]
    for span in record["hit_spans"]:
        assert record["sanitized_context"][span["start"] : span["end"]] == marker
    assert runtime.sanitizer.prepare_fields(expected, runtime.cache.snapshot(), allow_redacted=True).fields == expected


@pytest.mark.parametrize("value,vendor", CASES)
@pytest.mark.parametrize("mode", ["sync", "async"])
def test_safe_mask_reaches_execution_and_queue(runtime, value, vendor, mode):
    memory = SimpleNamespace(add=MagicMock(return_value={"results": []}), _atomic_fact_enabled=False)
    manager = SimpleNamespace(submit=MagicMock(return_value="event"))
    MemoryWriteService.add(
        memory,
        [{"role": "user", "content": value}],
        {"user_id": "ak-synthetic", "infer": False},
        mode=mode,
        task_manager=manager,
    )
    kwargs = (manager.submit if mode == "async" else memory.add).call_args.kwargs
    assert kwargs["messages"][0]["content"] == f"<云厂商AK_{vendor}_{value[:4]}****{value[-4:]}>"
    assert value not in json.dumps(kwargs, ensure_ascii=False)


@pytest.mark.parametrize("value,vendor", CASES)
def test_missing_vendor_dictionary_never_guesses_a_name(runtime, value, vendor):
    result = SensitiveSanitizer().prepare_fields({"text": value}, runtime.cache.snapshot())
    assert result.fields["text"] == "<已脱敏_云厂商AK>"


@pytest.mark.parametrize("value,vendor", CASES)
def test_parent_switch_is_still_effective(runtime, value, vendor):
    runtime.cache.update([{"rule_id": "S004", "status": 0}])
    prepared = runtime.prepare_fields({"text": value}, source="v1")
    assert prepared.fields["text"] == value and prepared.observer is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Authorization: Bearer LTAI0123456789ab8F92", "Authorization: Bearer <已脱敏_API凭据>"),
        ('password="LTAI0123456789ab8F92"', 'password="<已脱敏_密码口令>"'),
        ('api_key="LTAI0123456789ab8F92"', 'api_key="<已脱敏_API凭据>"'),
        ("sk-proj-9a8b7c6d5e4f3g2h1i0j3x9A", "<已脱敏_API凭据>"),
    ],
)
def test_explicit_password_or_api_credential_context_keeps_its_full_replacement(runtime, text, expected):
    assert runtime.prepare_fields({"text": text}, source="v1").fields["text"] == expected


@pytest.mark.parametrize(
    "value", ["LTAI" + "A" * 11, "LTAI" + "A" * 21, "AKID" + "A" * 31, "AKID" + "A" * 33, "AKIA" + "a" * 16]
)
def test_full_candidate_format_validation_is_unchanged(runtime, value):
    result = runtime.prepare_fields({"text": value}, source="v1")
    assert result.fields["text"] == value and result.observer is None
