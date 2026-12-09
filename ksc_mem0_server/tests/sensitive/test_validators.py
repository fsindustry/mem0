"""Direct unit tests for offline validators. No runtime fixture required."""

import base64
import json
from datetime import date

import pytest
from ksc_mem0_server.sensitive.rules import canonical
from ksc_mem0_server.sensitive.validators import (
    API_CREDENTIAL_FIELD_PATTERN,
    bank_value_span,
    db_uri_password_spans,
    field_name_matches,
    github_app_token_check,
    id_ok,
    jdbc_sqlserver_password_spans,
    luhn_ok,
)

# --- bank_value_span --------------------------------------------------------


def test_bank_value_span_contiguous_digits():
    assert bank_value_span("4111111111111111", 0, 16) == (0, 16)


def test_bank_value_span_amex_grouped_shape():
    # "3782 822463 10005" is 17 chars (4 + space + 6 + space + 5).
    assert bank_value_span("3782 822463 10005", 0, 17) == (0, 17)


def test_bank_value_span_strips_leading_whitespace_and_offsets():
    assert bank_value_span("  4111111111111111", 0, 18) == (2, 18)


@pytest.mark.parametrize(
    "value",
    ["4111 1111 1111 1111 2026", "4111111111111111 2026", "4111111111111112", "4111--1111-1111-1111"],
)
def test_bank_value_span_rejects_ambiguous_or_invalid_luhn(value):
    with pytest.raises(ValueError):
        bank_value_span(value, 0, len(value))


def test_bank_value_span_empty_value_raises():
    with pytest.raises(ValueError):
        bank_value_span("   ", 0, 3)


# --- id_ok ------------------------------------------------------------------


def test_id_ok_accepts_documented_valid_id():
    assert id_ok("110101199003158814", date(2026, 11, 12))


@pytest.mark.parametrize(
    "value,reason",
    [
        ("110101900315881", "15-digit length"),
        ("110101199002308814", "Feb 30 invalid date"),
        ("110101209903158814", "future birth date"),
        ("110101199003158815", "bad checksum"),
        ("010101199003158814", "leading zero"),
    ],
)
def test_id_ok_rejects(value, reason):
    assert not id_ok(value, date(2026, 11, 12)), reason


# --- luhn_ok ----------------------------------------------------------------


@pytest.mark.parametrize("digits", ["4111111111111111", "378282246310005"])
def test_luhn_ok_valid(digits):
    assert luhn_ok(digits)


@pytest.mark.parametrize(
    "digits,reason",
    [
        ("4111111111111112", "bad checksum"),
        ("411111111111", "too short (12 digits)"),
        ("41111111111111111111", "too long (20 digits)"),
        ("411111111111111A", "non-digit"),
    ],
)
def test_luhn_ok_rejects(digits, reason):
    assert not luhn_ok(digits), reason


# --- field_name_matches -----------------------------------------------------


def test_field_name_matches_case_insensitive_and_stripped():
    assert field_name_matches(API_CREDENTIAL_FIELD_PATTERN, " API_KEY ")
    assert field_name_matches(API_CREDENTIAL_FIELD_PATTERN, "Api-Key")


def test_field_name_matches_rejects_partial_and_unknown():
    assert not field_name_matches(API_CREDENTIAL_FIELD_PATTERN, "my_api_key")
    assert not field_name_matches(API_CREDENTIAL_FIELD_PATTERN, "password")


# --- canonical --------------------------------------------------------------


def test_canonical_is_order_independent():
    assert canonical({"b": 1, "a": 2}) == canonical({"a": 2, "b": 1})


def test_canonical_rejects_non_finite_numbers():
    with pytest.raises(ValueError):
        canonical(float("nan"))
    with pytest.raises(ValueError):
        canonical(float("inf"))


# --- db_uri_password_spans --------------------------------------------------


def test_db_uri_userinfo_password_span():
    uri = "postgresql://admin:secret@localhost:5432/demo"
    spans = db_uri_password_spans(uri)
    assert len(spans) == 1
    assert uri[spans[0][0]:spans[0][1]] == "secret"


def test_db_uri_query_password_and_pwd_repeated():
    uri = "mysql://u:abc@localhost/db?password=def&pwd=ghi"
    spans = db_uri_password_spans(uri)
    captured = [uri[a:b] for a, b in spans]
    assert captured == ["abc", "def", "ghi"]


def test_db_uri_empty_password_not_captured():
    assert db_uri_password_spans("postgresql://u:@localhost/db") == []
    assert db_uri_password_spans("postgresql://localhost/db?password=") == []


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://u:p@h1,h2/db",  # multi-host
        "postgresql://u:p@localhost:99999/db",  # port out of range
        "postgresql://u:p@localhost:abc/db",  # invalid port
        "postgresql://u:p@localhost/db#frag",  # fragment
        "oracle://u:p@host/db",  # unsupported scheme
        "postgresqlu:p@localhost",  # not a full URI (no //)
        "postgresql://\x00u:p@host/db",  # control char
        "postgresql://u:p%zz@localhost/db",  # invalid percent encoding
        "postgresql://u:p@secret@localhost/db",  # ambiguous userinfo
    ],
)
def test_db_uri_rejects_unsupported_or_ambiguous(uri):
    with pytest.raises(ValueError):
        db_uri_password_spans(uri)


# --- jdbc_sqlserver_password_spans ------------------------------------------


def test_jdbc_sqlserver_no_semicolon_returns_empty():
    assert jdbc_sqlserver_password_spans("jdbc:sqlserver://localhost") == []


def test_jdbc_sqlserver_brace_escaping_and_multiple_passwords():
    spans = jdbc_sqlserver_password_spans(
        "jdbc:sqlserver://host;user=demo;password={demo;secret};pwd=second"
    )
    value = "jdbc:sqlserver://host;user=demo;password={demo;secret};pwd=second"
    captured = [value[a:b] for a, b in spans]
    assert captured == ["{demo;secret}", "second"]


def test_jdbc_sqlserver_empty_brace_and_empty_password_not_captured():
    assert jdbc_sqlserver_password_spans("jdbc:sqlserver://host;password={}") == []
    assert jdbc_sqlserver_password_spans("jdbc:sqlserver://host;password=") == []


@pytest.mark.parametrize(
    "uri",
    [
        "jdbc:sqlserver://host;password={open",  # unterminated brace
        "jdbc:sqlserver://host;password={x}y;next=1",  # invalid suffix after brace
        "jdbc:sqlserver://host;key",  # property without equals
        "jdbc:postgresql://host;password=x",  # wrong driver
    ],
)
def test_jdbc_sqlserver_rejects_malformed(uri):
    with pytest.raises(ValueError):
        jdbc_sqlserver_password_spans(uri)


# --- github_app_token_check -------------------------------------------------


def segment(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def test_github_legacy_token_valid():
    assert github_app_token_check("ghs_" + "A" * 36)


def test_github_legacy_token_too_short_rejected():
    assert not github_app_token_check("ghs_" + "A" * 35)


def test_github_jwt_valid_structure():
    token = f"ghs_1_{segment({})}.{segment({})}.c2ln"
    assert github_app_token_check(token)


def test_github_jwt_non_dict_header_rejected():
    bad = segment([1, 2, 3])  # decodes to a list, not a dict
    assert not github_app_token_check(f"ghs_1_{bad}.{bad}.c2ln")


def test_github_jwt_non_json_constant_rejected():
    bad = base64.urlsafe_b64encode(b'{"x": Infinity}').decode().rstrip("=")
    assert not github_app_token_check(f"ghs_1_{bad}.{bad}.c2ln")


def test_github_jwt_empty_signature_not_matched():
    assert not github_app_token_check("ghs_1_a.b.")
