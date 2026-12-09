"""Explicit marker-validation helpers and observation of actual generated content."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.sanitizer import SensitiveSanitizer
from ksc_mem0_server.services.memory_write import MemoryWriteService

PHONE = "<手机号_138****8000>"
BANK = "<已脱敏_银行卡>"
DB = "<已脱敏_数据库密码>"
RULE_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "scripts/sensitive/live_rule_cases.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", [case for case in RULE_CASES if case["rule_id"]], ids=lambda case: case["id"])
@pytest.mark.parametrize("enriched", [False, True], ids=["default", "dictionary-hmac"])
def test_all_rule_corpus_outputs_survive_snapshot_validation(runtime, case, enriched):
    sanitizer = (
        SensitiveSanitizer(
            dictionaries={
                "districts": {"110101": "北京市东城区"},
                "banks": {"411111": "测试银行(一)"},
                "vendors": {"S004.06": "AWS"},
            },
            hmac_key=b"x" * 32,
        )
        if enriched
        else runtime.sanitizer
    )
    policy = runtime.cache.snapshot()
    fields = {"metadata": {case["field"]: case["text"]}} if "field" in case else {"text": case["text"]}
    result = sanitizer.prepare_fields(fields, policy)
    assert case["rule_id"] in {hit["rule_id"] for hit in result.hits}
    text = result.fields.get("text", json.dumps(result.fields.get("metadata"), ensure_ascii=False))
    assert sanitizer.prepare_fields({"text": text}, policy, allow_redacted=True).fields["text"] == text


@pytest.mark.parametrize("districts", [{}, {"110101": "测试地区(一)"}])
def test_identity_winner_in_bank_overlap_remains_valid_in_snapshots(runtime, districts):
    sanitizer = SensitiveSanitizer(dictionaries={"districts": districts})
    policy = runtime.cache.snapshot()
    result = sanitizer.prepare_fields({"text": "银行卡号：110101199003150054"}, policy)
    assert {hit["rule_id"] for hit in result.hits} == {"S001", "S007"}
    safe = result.fields["text"]
    assert "身份证" in safe and "110101199003150054" not in safe
    assert sanitizer.prepare_fields({"text": safe}, policy, allow_redacted=True).fields["text"] == safe


@pytest.mark.parametrize("label,number", [("手机号", "13800138000"), ("银行卡号", "4111111111111111")])
@pytest.mark.parametrize("separator", [" ", "，"])
def test_closed_quoted_number_boundary_matches_ingress(runtime, label, number, separator):
    text = f'{label}："{number}"{separator}13912345678；{label}：{number}'
    safe = runtime.sanitizer.prepare_fields({"text": text}, runtime.cache.snapshot()).fields["text"]
    assert number not in safe
    assert snapshot(runtime, safe) == safe


def snapshot(runtime, text):
    return runtime.sanitizer.prepare_fields({"text": text}, runtime.cache.snapshot(), allow_redacted=True).fields[
        "text"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "手机号：13800138000",
        '联系电话："13800138000"',
        "银行卡号：4111111111111111",
        '银行卡号："4111 1111 1111 1111"',
        "密码：synthetic",
        "mysql://u:OriginalSecret@host/db",
        "mysql://host/db?password=QuerySecret&pwd=SecondSecret",
        "jdbc:sqlserver://host;password={space;secret};pwd=SecondSecret",
        "身份证110101199003158814",
        "LTAI" + "A" * 16,
        "ghp_" + "A" * 36,
    ],
)
def test_renderer_output_survives_snapshot_validation(runtime, text):
    safe = runtime.sanitizer.prepare_fields({"text": text}, runtime.cache.snapshot()).fields["text"]
    assert safe != text
    assert snapshot(runtime, safe) == safe


@pytest.mark.parametrize(
    "text",
    [
        f"手机号：{PHONE}",
        f'联系电话："{PHONE}"',
        f"银行卡号：{BANK}",
        "手机号：<手机号_138****8000_#v1:0123456789abcdef>",
        f"mysql://u:{DB}@host/db",
        f"mysql://host/db?password={DB} 配置说明",
        f"jdbc:sqlserver://host;password={DB};encrypt=true",
    ],
)
def test_snapshot_accepts_only_complete_supported_marker_forms(runtime, text):
    assert snapshot(runtime, text) == text


@pytest.mark.parametrize(
    "text,expected",
    [
        (f"手机号：{PHONE}，新手机号：13912345678", f"手机号：{PHONE}，新手机号：<手机号_139****5678>"),
        (
            f"银行卡号：{BANK}；银行卡号：4111111111111111",
            f"银行卡号：{BANK}；银行卡号：<银行卡_未知银行_411111******1111>",
        ),
        (f"mysql://u:{DB}@host/db?password=NewSecret", f"mysql://u:{DB}@host/db?password={DB}"),
        (f"mysql://u:prefix{DB}suffix@host/db", f"mysql://u:{DB}@host/db"),
        (f"jdbc:sqlserver://host;password={DB};pwd=NewSecret", f"jdbc:sqlserver://host;password={DB};pwd={DB}"),
        (f"手机号：{PHONE}\nAPI凭据：ghp_" + "A" * 36, f"手机号：{PHONE}\nAPI凭据：<已脱敏_API凭据>"),
    ],
)
def test_existing_masks_do_not_skip_new_sensitive_values(runtime, text, expected):
    assert snapshot(runtime, text) == expected


@pytest.mark.parametrize(
    "text",
    [
        f"手机号：{PHONE}13800138000",
        f"手机号：{PHONE} 13800138000",
        f'手机号："{PHONE}"13800138000',
        "手机号：<手机号_secret_original>",
        "手机号：<手机号_138****8000_#v1:NOT_A_VALID_DIGEST>",
        f"手机号：{BANK}",
        "手机号：<已脱敏_身份证>",
        "银行卡号：<银行卡_未知_411111******1111>",
        "银行卡号：<身份证_地区:未知_出生:1990年_性别:男_尾号0054>",
        "银行卡号：<已脱敏_身份证>110101199003150054",
        f"mysql://{DB}@host/db",
        f"mysql://u:x@{DB}/db",
        f"mysql://host/db/{DB}",
        "mysql://u:<未知标签>@host/db",
        f"postgresql://u:{DB}@host/db#fragment",
        f"mysql://u:{DB}@host/db?password=%ZZ",
        f"Driver=unknown;PWD={DB}",
    ],
)
def test_unknown_masks_bad_suffixes_and_invalid_connections_still_reject(runtime, text):
    with pytest.raises(SensitiveError):
        snapshot(runtime, text)


@pytest.mark.parametrize(
    "text", [f"手机号：{PHONE}", f"银行卡号：{BANK}", "银行卡号：<已脱敏_身份证>", f"mysql://u:{DB}@host/db"]
)
def test_ordinary_ingress_does_not_enable_snapshot_marker_exceptions(runtime, text):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": text}, source="v1")


def test_hmac_and_configured_bank_renderer_outputs(runtime):
    sanitizer = SensitiveSanitizer(dictionaries={"banks": {"411111": "测试银行(一)"}}, hmac_key=b"x" * 32)
    policy = runtime.cache.snapshot()
    raw = "手机号：13800138000；银行卡号：4111111111111111"
    safe = sanitizer.prepare_fields({"text": raw}, policy).fields["text"]
    assert "_#v1:" in safe and "<银行卡_测试银行(一)_411111******1111>" in safe
    assert sanitizer.prepare_fields({"text": safe}, policy, allow_redacted=True).fields["text"] == safe


@pytest.mark.parametrize("text", ["手机号：138****0123", '联系电话："138****0123"', "我的手机号是138****0123。"])
def test_model_phone_display_masks_are_accepted_only_in_internal_snapshots(runtime, text):
    assert snapshot(runtime, text) == text
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"text": text}, source="v1")


@pytest.mark.parametrize(
    "value",
    [
        "128****0123",
        "138***0123",
        "138*****0123",
        "138****123",
        "138****01234",
        "138****0123suffix",
        "138****012313867890123",
        "138****0123 13867890123",
        "138****0123，13867890123",
    ],
)
def test_model_phone_mask_exceptions_do_not_accept_invalid_masks_or_uncovered_number_suffixes(runtime, value):
    with pytest.raises(SensitiveError):
        snapshot(runtime, "手机号：" + value)


def test_model_phone_display_mask_does_not_skip_a_new_sensitive_number(runtime):
    assert snapshot(runtime, "手机号：138****0123；新手机号：13912345678") == (
        "手机号：138****0123；新手机号：<手机号_139****5678>"
    )


def test_model_phone_display_mask_in_a_field_requires_a_complete_value(runtime):
    fields = {"metadata": {"phone_number": "138****0123"}}
    assert runtime.sanitizer.prepare_fields(fields, runtime.cache.snapshot(), allow_redacted=True).fields == fields
    with pytest.raises(SensitiveError):
        runtime.sanitizer.prepare_fields(
            {"metadata": {"phone_number": "138****0123 suffix"}}, runtime.cache.snapshot(), allow_redacted=True
        )


@pytest.mark.parametrize("rule,field,value", [("S008", "phone_number", PHONE), ("S007", "card_number", BANK)])
def test_snapshot_marker_in_a_number_field_must_occupy_the_whole_value(runtime, rule, field, value):
    policy = runtime.cache.snapshot()
    fields = {"metadata": {field: " " + value + " "}}
    assert runtime.sanitizer.prepare_fields(fields, policy, allow_redacted=True).fields == fields
    with pytest.raises(SensitiveError):
        runtime.sanitizer.prepare_fields({"metadata": {field: value + "1234"}}, policy, allow_redacted=True)


@pytest.mark.parametrize(
    "content",
    [
        "这是长文本😀。" * 100 + "\n手机号：13800138000\n完整末尾✅",
        "数据库：mysql://u:OnlyForTest@host/db",
        "银行卡号：4111111111111111",
    ],
)
def test_admission_then_persisted_result_observation_produces_a_safe_snapshot(runtime, content):
    def add(**kwargs):
        return {"results": [{"id": "persisted", "memory": kwargs["messages"][0]["content"]}]}

    memory = SimpleNamespace(add=add, _atomic_fact_enabled=False)
    result = MemoryWriteService.add(memory, [{"role": "user", "content": content}], {"user_id": "test", "infer": False})
    assert len(runtime.store.records) == 1
    record = next(iter(runtime.store.records.values()))
    target = record["related_targets"][0]
    assert target["preview"] == result["results"][0]["memory"] and target["preview"] != content
    assert target["preview_status"] == "available" and target["preview_truncated"] is False
    assert "13800138000" not in json.dumps(record, default=str)
    assert "OnlyForTest" not in json.dumps(record, default=str)


@pytest.mark.parametrize("policy_available", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "用户用于报销的交通银行卡号为交通银行622260******6789。",
        "银行卡号：622260******6789；按原样保存后文。",
        "手机号：138****0123",
        "手机号：13800138000",
        "密码：OnlyForTest!",
        "mysql://u:OnlyForTest@host/db",
        "",
    ],
)
def test_observer_copies_actual_content_without_calling_sanitizer(
    runtime, monkeypatch, caplog, policy_available, text
):
    from unittest.mock import MagicMock

    prepared = runtime.prepare_fields({"text": "手机号：13800138000"}, source="v1")
    if not policy_available:
        prepared.observer.policy = None
    sanitizer = MagicMock(side_effect=RuntimeError("must not filter an already-generated result"))
    monkeypatch.setattr(runtime.sanitizer, "prepare_fields", sanitizer)
    prepared.observer.targets([{"memory_id": "target", "memory_type": "fact", "text": text}])
    target = runtime.store.get_record(prepared.observer.record_id)["related_targets"][0]
    assert target["memory_id"] == "target" and target["preview"] == text
    assert target["preview_status"] == "available" and target["preview_truncated"] is False
    sanitizer.assert_not_called()
    assert not caplog.text


def test_observation_write_errors_do_not_log_content_or_escape(runtime, monkeypatch, caplog):
    prepared = runtime.prepare_fields({"text": "手机号：13800138000"}, source="v1")

    def fail(*args, **kwargs):
        raise RuntimeError("private-original-secret")

    monkeypatch.setattr(runtime.store, "observe", fail)
    prepared.observer.targets([{"memory_id": "target", "memory_type": "fact", "text": "private-original-secret"}])
    assert runtime.store.get_record(prepared.observer.record_id).get("related_targets", []) == []
    assert "Sensitive association unavailable" in caplog.text and "private-original-secret" not in caplog.text
