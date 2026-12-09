"""Independent switch combinations and existing rule ownership/overlap contracts."""

from itertools import product

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError

CASES = {
    "S001": ("身份证110101199003158814", "身份证<身份证_地区:北京市东城区_出生:1990年_性别:男_尾号8814>"),
    "S003": ("pwd=OnlySynthetic123", "pwd=<已脱敏_密码口令>"),
    "S004": ("LTAI" + "A" * 16, "<云厂商AK_阿里云_LTAI****AAAA>"),
    "S006": ("api_key=OpaqueOnly123", "api_key=<已脱敏_API凭据>"),
    "S007": ("银行卡号=378282246310005", "银行卡号=<银行卡_未知银行_378282******0005>"),
    "S008": ("手机号为18912345678", "手机号为<手机号_189****5678>"),
    "S011": ("mysql://u:OnlySynthetic123@host/db", "mysql://u:<已脱敏_数据库密码>@host/db"),
}


@pytest.mark.parametrize("states", list(product((False, True), repeat=7)), ids=lambda s: "".join(map(str, map(int, s))))
def test_all_128_switch_combinations_for_separate_fields(runtime, states):
    runtime.cache.update([{"rule_id": rid, "status": int(state)} for rid, state in zip(CASES, states)])
    messages = [{"role": "user", "content": raw} for raw, _ in CASES.values()]
    expected = [safe if state else raw for state, (raw, safe) in zip(states, CASES.values())]
    result = runtime.prepare_fields({"messages": messages}, source="v3")
    assert [m["content"] for m in result.fields["messages"]] == expected
    assert [m["content"] for m in messages] == [raw for raw, _ in CASES.values()]
    if not any(states):
        assert result.observer is None and not runtime.store.records
    else:
        record = runtime.store.get_record(result.observer.record_id)
        assert {r["rule_id"]: r["hit_count"] for r in record["hit_rules"]} == {
            rid: 1 for rid, state in zip(CASES, states) if state
        }
        assert record["total_hits"] == sum(states)


def set_pair(runtime, first, second, first_enabled, second_enabled):
    runtime.cache.update([{"rule_id": first, "status": int(first_enabled)},
                          {"rule_id": second, "status": int(second_enabled)}])


@pytest.mark.parametrize("password_enabled", [False, True])
@pytest.mark.parametrize("connection_enabled", [False, True])
def test_s003_s011_connection_ownership_is_unchanged(runtime, password_enabled, connection_enabled):
    set_pair(runtime, "S003", "S011", password_enabled, connection_enabled)
    raw, safe = CASES["S011"]
    result = runtime.prepare_fields({"text": raw}, source="v1")
    assert result.fields["text"] == (safe if connection_enabled else raw)
    if connection_enabled:
        record = runtime.store.get_record(result.observer.record_id)
        assert {r["rule_id"] for r in record["hit_rules"]} == {"S011"}
    else:
        assert result.observer is None


@pytest.mark.parametrize("cloud_enabled", [False, True])
@pytest.mark.parametrize("credential_enabled", [False, True])
def test_s004_s006_same_value_records_both_hits_and_keeps_full_credential_priority(
    runtime, cloud_enabled, credential_enabled
):
    set_pair(runtime, "S004", "S006", cloud_enabled, credential_enabled)
    raw = "api_key=" + CASES["S004"][0]
    expected = ("api_key=<已脱敏_API凭据>" if credential_enabled else
                "api_key=" + CASES["S004"][1] if cloud_enabled else raw)
    result = runtime.prepare_fields({"text": raw}, source="v1")
    assert result.fields["text"] == expected
    if cloud_enabled or credential_enabled:
        record = runtime.store.get_record(result.observer.record_id)
        assert {r["rule_id"] for r in record["hit_rules"]} == (
            ({"S004"} if cloud_enabled else set()) | ({"S006"} if credential_enabled else set())
        )
        assert len(record["hit_spans"]) == 1


@pytest.mark.parametrize("password_enabled", [False, True])
@pytest.mark.parametrize("credential_enabled", [False, True])
def test_s003_s006_partial_overlap_keeps_existing_union_replacement(runtime, password_enabled, credential_enabled):
    set_pair(runtime, "S003", "S006", password_enabled, credential_enabled)
    raw = "api_key=abc password=second"
    expected = {
        (False, False): raw,
        (True, False): "api_key=abc password=<已脱敏_密码口令>",
        (False, True): "api_key=<已脱敏_API凭据>",
        (True, True): "api_key=<已脱敏>",
    }[password_enabled, credential_enabled]
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == expected


@pytest.mark.parametrize("identity_enabled", [False, True])
@pytest.mark.parametrize("bank_enabled", [False, True])
def test_s001_s007_valid_shared_number_keeps_identity_display_priority(runtime, identity_enabled, bank_enabled):
    set_pair(runtime, "S001", "S007", identity_enabled, bank_enabled)
    value = "110101199003150054"  # Valid ID and Luhn; exactly the same matched span.
    raw = "银行卡号：" + value
    if identity_enabled:
        expected = "银行卡号：<身份证_地区:北京市东城区_出生:1990年_性别:男_尾号0054>"
    elif bank_enabled:
        expected = "银行卡号：<银行卡_未知银行_110101******0054>"
    else:
        expected = raw
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == expected


@pytest.mark.parametrize("identity_enabled", [False, True])
def test_s007_bad_checksum_full_replacement_does_not_expose_an_overlapping_id(runtime, identity_enabled):
    set_pair(runtime, "S001", "S007", identity_enabled, True)
    raw = "银行卡号：110101199003158814"  # Valid ID, but not a valid Luhn card.
    assert runtime.prepare_fields({"text": raw}, source="v1").fields["text"] == "银行卡号：<已脱敏_银行卡>"


@pytest.mark.parametrize("cloud_enabled", [False, True])
@pytest.mark.parametrize("credential_enabled", [False, True])
def test_structured_secret_field_constraints_are_not_plaintext_switch_passthrough(
    runtime, cloud_enabled, credential_enabled
):
    set_pair(runtime, "S004", "S006", cloud_enabled, credential_enabled)
    fields = {"metadata": {"api_key": CASES["S004"][0]}}
    if not cloud_enabled and not credential_enabled:
        # Other rules remain enabled: the existing explicit-secret-field guard applies.
        with pytest.raises(SensitiveError) as error:
            runtime.prepare_fields(fields, source="v1")
        assert error.value.code == "SENSITIVE_UNSUPPORTED_FIELD"
    else:
        result = runtime.prepare_fields(fields, source="v1")
        expected = "<已脱敏_API凭据>" if credential_enabled else CASES["S004"][1]
        assert result.fields["metadata"]["api_key"] == expected


@pytest.mark.parametrize("separator", [";", " ", "\t"])
@pytest.mark.parametrize("rule", ["S001", "S004", "S006", "S011"])
def test_other_rule_patterns_do_not_implicitly_expand_password_field_boundaries(runtime, separator, rule):
    raw = "pwd=abc" + separator + CASES[rule][0]
    result = runtime.prepare_fields({"text": raw}, source="v1")
    assert result.fields["text"] == "pwd=<已脱敏_密码口令>"
