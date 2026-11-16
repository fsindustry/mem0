import base64
import json
from datetime import date

import pytest
from ksc_mem0_server.sensitive.errors import SensitiveError
from ksc_mem0_server.sensitive.sanitizer import MAX_BYTES, SensitiveSanitizer, truncate
from ksc_mem0_server.sensitive.validators import github_app_token_check, id_ok, luhn_ok

pytest_plugins = ("ksc_mem0_server.tests.sensitive_conftest",)


def process(runtime, text):
    result = runtime.prepare_fields({"messages": [{"role": "user", "content": text}]}, source="v1")
    return result, result.fields["messages"][0]["content"]


@pytest.mark.parametrize(
    "value,rule",
    [
        ("110101199003158814", "S001"),
        ("LTAI" + "A" * 16, "S004.01"),
        ("AKID" + "A" * 32, "S004.02"),
        ("ALTAK-" + "A" * 21, "S004.03"),
        ("JDC_" + "A" * 28, "S004.04"),
        ("AKLT" + "A" * 20, "S004.05"),
        ("AKIA" + "A" * 16, "S004.06"),
        ("ASIA" + "A" * 16, "S004.06"),
        ("AIza" + "A" * 35, "S006.01"),
        ("ya29." + "A" * 24, "S006.02"),
        ("amzn.mws." + "a" * 8 + "-" + "-".join(["a" * 4] * 3) + "-" + "a" * 12, "S006.03"),
        ("github_pat_" + "A" * 40, "S006.04"),
        *[
            (prefix + "A" * 36, f"S006.0{n}")
            for prefix, n in [("ghp_", 5), ("gho_", 6), ("ghu_", 7), ("ghs_", 8), ("ghr_", 9)]
        ],
    ],
)
def test_all_fixed_rules_remove_entire_original_and_record_spans(runtime, value, rule):
    prepared, text = process(runtime, "😀 " + value + " !")
    assert value not in text
    record = runtime.store.get_record(prepared.observer.record_id)
    assert record["hit_rules"][0]["rule_id"] == rule
    assert value not in json.dumps(record, default=str, ensure_ascii=False)
    for span in record["hit_spans"]:
        assert record["sanitized_context"][span["start"] : span["end"]].startswith("<")


@pytest.mark.parametrize(
    "raw,masked",
    [
        ("手机号：+86 138-0013-8000。", "<手机号_138****8000>"),
        ("手机号码是 0086 138-0013-8000。", "<手机号_138****8000>"),
        ("我的手机号是 13812345678。", "<手机号_138****5678>"),
        ('联系电话："13812345678"', "<手机号_138****5678>"),
    ],
)
def test_phone_labels_and_original_offsets(runtime, raw, masked):
    prepared, text = process(runtime, raw)
    assert masked in text
    assert "+86" not in text and "0086" not in text
    assert prepared.observer is not None


@pytest.mark.parametrize("raw", ["13812345678", "联系我请拨打+86 138-0013-8000", "622588021589346789"])
def test_unlabelled_digits_are_outside_declared_scope(runtime, raw):
    prepared, text = process(runtime, raw)
    assert text == raw and prepared.observer is None and not runtime.store.records


@pytest.mark.parametrize(
    "value", ["4111111111111111", "4111 1111 1111 1111", "4111-1111-1111-1111", "3782 822463 10005"]
)
def test_supported_bank_groups(runtime, value):
    _, text = process(runtime, f"银行卡号：{value}。")
    assert value not in text and "<已脱敏_银行卡>" in text


@pytest.mark.parametrize(
    "value",
    [
        "4111 1111 1111 1111 5555 5555 5555 4444",
        "4111111111111111 2026",
        "4111 1111 1111 1111 2026",
        "4111--1111-1111-1111",
        "4111111111111112",
    ],
)
def test_ambiguous_bank_values_reject_before_admission(runtime, value):
    with pytest.raises(SensitiveError) as error:
        process(runtime, f"银行卡号：{value}")
    assert error.value.code == "SENSITIVE_AMBIGUOUS_BANK_VALUE"
    record = next(iter(runtime.store.records.values()))
    assert record["status"] == "ERROR" and record["sanitized_context"] is None
    assert value not in json.dumps(record, default=str)


@pytest.mark.parametrize(
    "uri,secrets",
    [
        ("postgresql://admin:demo%40secret@localhost:5432/demo", ["demo%40secret"]),
        ("mysql://u:abc@localhost/db?password=def&pwd=ghi", ["abc", "def", "ghi"]),
        ("jdbc:sqlserver://localhost;user=demo;password={demo;secret};pwd=second", ["{demo;secret}", "second"]),
        ("jdbc:sqlserver://localhost;password={brace}}quote};pwd=tail", ["{brace}}quote}", "tail"]),
    ],
)
def test_complete_connection_parser_redacts_all_passwords(runtime, uri, secrets):
    _, text = process(runtime, uri)
    for secret in secrets:
        assert secret not in text
    assert text.count("<已脱敏_数据库密码>") == len(secrets)


@pytest.mark.parametrize(
    "value,password",
    [
        ("postgresql://user:123'secret@localhost:5432/db", "123'secret"),
        ("mysql://host/db?password=alpha'beta&ssl=true", "alpha'beta"),
        ("postgresql://user:123，secret@localhost:5432/db", "123，secret"),
        ("jdbc:sqlserver://localhost;password=alpha beta;encrypt=true", "alpha beta"),
        ("jdbc:sqlserver://localhost;password=alpha'beta;encrypt=true", "alpha'beta"),
        ('jdbc:sqlserver://localhost;password=alpha"beta;encrypt=true', 'alpha"beta'),
        ("jdbc:sqlserver://localhost;password=alpha，beta。gamma", "alpha，beta。gamma"),
        ("jdbc:sqlserver://localhost;password={alpha' beta};encrypt=true", "{alpha' beta}"),
        ("jdbc:sqlserver://localhost;password=mysql://u:p@host/db", "mysql://u:p@host/db"),
    ],
)
def test_connection_boundaries_never_redact_only_a_password_prefix(runtime, value, password):
    prepared, text = process(runtime, value)
    assert text == value.replace(password, "<已脱敏_数据库密码>")
    record = runtime.store.get_record(prepared.observer.record_id)
    assert password not in json.dumps(record, ensure_ascii=False, default=str)
    assert record["hit_rules"][0]["rule_id"] == "S011"


@pytest.mark.parametrize(
    "value",
    [
        '"postgresql://u:secret@host/db"',
        "'postgresql://u:secret@host/db'",
        '{"dsn": "postgresql://u:secret@host/db"}',
        '"jdbc:sqlserver://host;password=secret with spaces;encrypt=true"',
        '"jdbc:sqlserver://host;password={secret\' with spaces};encrypt=true"',
        "jdbc:sqlserver://host;password=secret;encrypt=true\nplain text",
        "postgresql://u:secret@host/db mysql://u:second@host/db",
    ],
)
def test_wrapped_connections_and_separate_lines_preserve_the_complete_password(runtime, value):
    _, text = process(runtime, value)
    assert "secret" not in text and "second" not in text
    assert "<已脱敏_数据库密码>" in text


@pytest.mark.parametrize(
    "value",
    [
        "'postgresql://user:123'secret@localhost:5432/db'",
        "'jdbc:sqlserver://localhost;password=alpha' beta;encrypt=true'",
        "'jdbc:sqlserver://localhost;password=alpha', beta'",
        "'postgresql://host/db?password=alpha', beta'",
        "postgresql://user:123 secret@localhost:5432/db",
        'postgresql://user:123"secret@localhost:5432/db',
        '"postgresql://user:123 secret@localhost:5432/db"',
        "postgresql://host/db?password=alpha beta&ssl=true",
        "jdbc:sqlserver://host;password=first;encrypt=true mysql://u:second@host/db",
        '"postgresql://u:first@host/db" "mysql://u:second@host/db"',
    ],
)
def test_ambiguous_connection_boundaries_reject_without_saving_raw_input(runtime, value):
    with pytest.raises(SensitiveError) as error:
        process(runtime, value)
    assert error.value.code == "SENSITIVE_UNSUPPORTED_CONNECTION"
    record = next(iter(runtime.store.records.values()))
    assert record["status"] == "ERROR" and record["sanitized_context"] is None
    assert value not in json.dumps(record, default=str)


def test_uri_with_a_complete_path_and_port_can_be_followed_by_prose(runtime):
    prepared, text = process(runtime, "postgresql://host:5432/db is the database")
    assert text == "postgresql://host:5432/db is the database" and prepared.observer is None


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://u:abc@secret@localhost/db",
        "postgresql://u:a%zz@localhost/db",
        "jdbc:oracle:thin:user/pass@host:123/db",
        "jdbc:sqlserver://host;password={open",
        "postgresql://u:p@localhost/db#fragment",
    ],
)
def test_ambiguous_or_unsupported_connection_rejected(runtime, uri):
    with pytest.raises(SensitiveError) as error:
        process(runtime, uri)
    assert error.value.code == "SENSITIVE_UNSUPPORTED_CONNECTION"


def test_metadata_recursion_integer_phone_alias_and_no_input_mutation(runtime):
    fields = {
        "metadata": {"nested": [{"phone_number": 13812345678}], "API_KEY": "ghp_" + "A" * 36},
        "prompt": "手机号：13812345678",
    }
    before = json.dumps(fields)
    prepared = runtime.prepare_fields(fields, source="v3")
    assert json.dumps(fields) == before
    assert prepared.fields["metadata"]["nested"][0]["phone_number"] == "<手机号_138****5678>"
    assert prepared.fields["metadata"]["API_KEY"].startswith("<API凭证_")
    assert prepared.fields["prompt"] == "手机号：<手机号_138****5678>"


@pytest.mark.parametrize(
    "metadata",
    [
        {"password": "plain secret"},
        {"api_key": "sk-proj-unknown"},
        {"phone_number": 1.3},
        {"phone_number": {}},
        {"phone_number": True},
        {"phone_number": [13812345678]},
        {"token": {"value": "unknown"}},
        {"ghp_" + "A" * 36: "value"},
    ],
)
def test_explicit_unsupported_fields_and_secret_keys_reject(runtime, metadata):
    with pytest.raises(SensitiveError):
        runtime.prepare_fields({"metadata": metadata}, source="v1")


def test_disabled_rule_removes_its_field_constraints(runtime):
    runtime.cache.update([{"rule_id": "S008", "status": 0}])
    prepared = runtime.prepare_fields({"metadata": {"phone_number": {"anything": 1}}}, source="v1")
    assert prepared.fields["metadata"]["phone_number"] == {"anything": 1}


def test_switch_off_and_all_rules_disabled_skip_without_creating_records(runtime):
    runtime.config.update(0)
    assert process(runtime, "手机号：13812345678")[1] == "手机号：13812345678"
    runtime.config.update(1)
    runtime.cache.update([{"rule_id": r["rule_id"], "status": 0} for r in runtime.cache.snapshot().enabled])
    assert process(runtime, "手机号：13812345678")[0].observer is None
    assert not runtime.store.records


def test_record_failure_never_accepts_business_input_or_leaks_error(runtime):
    runtime.store.fail_records = True
    with pytest.raises(SensitiveError) as error:
        process(runtime, "手机号：13812345678")
    assert error.value.code == "SENSITIVE_RECORD_UNAVAILABLE"
    assert "private" not in str(error.value)


def test_input_and_expanded_output_capacity_are_independent(runtime):
    with pytest.raises(SensitiveError) as error:
        process(runtime, "x" * MAX_BYTES)
    assert error.value.status == 413
    sanitizer = SensitiveSanitizer()
    snapshot = runtime.cache.snapshot()
    # Small original, many short phones expanded to long labels.
    with pytest.raises(SensitiveError) as error:
        sanitizer.prepare_fields({"text": ("手机号：13812345678。") * 160000}, snapshot)
    assert error.value.status == 413


def test_hmac_product_isolation_and_dictionary_fallback(runtime):
    snapshot = runtime.cache.snapshot()
    a = SensitiveSanitizer(hmac_key=b"A" * 32, product_id="a")
    b = SensitiveSanitizer(hmac_key=b"A" * 32, product_id="b")
    fields = {"text": "手机号：+86 138-0013-8000"}
    left = a.prepare_fields(fields, snapshot).fields["text"]
    right = b.prepare_fields(fields, snapshot).fields["text"]
    assert left != right and "#v1:" in left
    assert left == a.prepare_fields({"text": "手机号：13800138000"}, snapshot).fields["text"]
    enriched = SensitiveSanitizer({"districts": {"110101": "北京市东城区"}, "banks": {"622588": "招商银行"}})
    assert "北京市东城区" in enriched.prepare_fields({"text": "110101199003158814"}, snapshot).fields["text"]
    assert (
        "招商银行"
        in enriched.prepare_fields({"metadata": {"bank_card": "622588021589346789"}}, snapshot).fields["metadata"][
            "bank_card"
        ]
    )


def test_repeated_unicode_spans_and_summary_boundaries(runtime):
    prepared, _ = process(runtime, "😀手机号：13812345678。手机号：13812345678")
    row = runtime.store.get_record(prepared.observer.record_id)
    assert len(row["hit_spans"]) == 2
    for span in row["hit_spans"]:
        assert row["sanitized_context"][span["start"] : span["end"]] == "<手机号_138****5678>"
    cutoff = row["hit_spans"][0]["start"] + 3
    short, spans, truncated = truncate(row["sanitized_context"], row["hit_spans"], cutoff)
    assert len(short) == row["hit_spans"][0]["start"] and spans == [] and truncated


def test_overlapping_union_masks_uncovered_value_without_reusing_partial_mask():
    edits = [
        {"start": 0, "end": 5, "rid": "S001", "replacement": "<one>"},
        {"start": 3, "end": 8, "rid": "S008", "replacement": "<two>"},
    ]
    text, spans = SensitiveSanitizer.render("abcdefghijk", edits)
    assert text == "<已脱敏>ijk" and spans[0]["rule_ids"] == ["S001", "S008"]


@pytest.mark.parametrize("tail", ["A" * 35, "A" * 36 + "_", "A" * 37])
def test_credential_does_not_redact_a_valid_prefix_of_invalid_longer_token(runtime, tail):
    value = "ghp_" + tail
    prepared, text = process(runtime, value)
    assert text == value and prepared.observer is None


def test_jwt_old_new_and_exactly_40_char_branch(runtime):
    def segment(x):
        return base64.urlsafe_b64encode(json.dumps(x).encode()).decode().rstrip("=")
    good = f"ghs_1_{segment({})}.{segment({})}.c2ln"
    assert github_app_token_check(good)
    assert process(runtime, good)[0].observer is not None
    bad = "ghs_1_QQ.QQ." + "a" * 28
    assert len(bad) == 40 and not github_app_token_check(bad)
    with pytest.raises(SensitiveError) as e:
        process(runtime, bad)
    assert e.value.code == "SENSITIVE_UNSUPPORTED_CREDENTIAL"


def test_standard_validator_negative_cases():
    assert id_ok("110101199003158814", date(2026, 11, 12))
    assert not id_ok("11010119900315881X", date(2026, 11, 12))
    assert not id_ok("110101209903158814", date(2026, 11, 12))
    assert luhn_ok("4111111111111111") and not luhn_ok("4111111111111112")


def test_processing_budget_rejects_without_returning_partial_fields(runtime):
    ticks = iter([0.0, 6.0])
    sanitizer = SensitiveSanitizer(clock=lambda: next(ticks))
    with pytest.raises(SensitiveError) as error:
        sanitizer.prepare_fields({"text": "手机号：13812345678"}, runtime.cache.snapshot())
    assert error.value.code == "SENSITIVE_PROCESSING_FAILED"


@pytest.mark.parametrize("value", ["ghp_" + "A" * 36, "AKIA" + "A" * 16, "AIza" + "A" * 35])
def test_prose_sentence_period_does_not_hide_a_valid_credential(runtime, value):
    _, text = process(runtime, "credential: " + value + ".")
    assert value not in text and text.endswith(">.")


def test_explicit_credential_field_still_requires_the_whole_value(runtime):
    with pytest.raises(SensitiveError) as error:
        runtime.prepare_fields({"metadata": {"api_key": "ghp_" + "A" * 36 + "."}}, source="v1")
    assert error.value.code == "SENSITIVE_UNSUPPORTED_FIELD"


@pytest.mark.parametrize(
    "value",
    [
        "Driver={ODBC Driver 18 for SQL Server};Server=host;UID=u;PWD=example",
        "DSN=sample;user=u;password=example",
        "host=localhost dbname=example user=u password=example",
        "password='example' user=u hostaddr=127.0.0.1",
    ],
)
def test_recognized_unsupported_driver_grammars_reject(runtime, value):
    with pytest.raises(SensitiveError) as error:
        process(runtime, value)
    assert error.value.code == "SENSITIVE_UNSUPPORTED_CONNECTION"


def test_lone_password_assignment_does_not_claim_semantic_detection(runtime):
    prepared, text = process(runtime, "password=example")
    assert text == "password=example" and prepared.observer is None
