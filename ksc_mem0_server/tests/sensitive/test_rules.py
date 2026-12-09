"""Versioned rule definitions and row validation."""

import copy
import json
from importlib.resources import files
from types import SimpleNamespace

import pytest
from ksc_mem0_server.sensitive.errors import InvalidRules
from ksc_mem0_server.sensitive.rules import (
    DEFINITION_MAP,
    DEFINITIONS,
    _validate_matcher_config,
    canonical,
    definitions,
    fingerprint,
    rules_revision,
    validate_rows,
)


def rows():
    return [dict(r) for r in DEFINITIONS]


def test_definitions_match_definition_map_keys():
    assert {r["rule_id"] for r in DEFINITIONS} == set(DEFINITION_MAP)


def test_definitions_are_immutable_mapping_proxy():
    for item in DEFINITIONS:
        assert type(item).__name__ == "mappingproxy"


def test_validate_rows_accepts_current_definitions():
    validated = validate_rows(rows())
    assert [r["rule_id"] for r in validated] == sorted(r["rule_id"] for r in DEFINITIONS)


def test_validate_rows_rejects_missing_rule():
    data = [r for r in rows() if r["rule_id"] != "S001"]
    with pytest.raises(InvalidRules):
        validate_rows(data)


def test_validate_rows_rejects_duplicate_rule_id():
    data = rows()
    data.append(copy.deepcopy(data[0]))
    with pytest.raises(InvalidRules):
        validate_rows(data)


def test_validate_rows_rejects_tampered_capability():
    data = rows()
    next(r for r in data if r["rule_id"] == "S003")["executable"] = 0
    with pytest.raises(InvalidRules):
        validate_rows(data)


def test_validate_rows_rejects_invalid_status():
    data = rows()
    next(r for r in data if r["rule_id"] == "S001")["status"] = 2
    with pytest.raises(InvalidRules):
        validate_rows(data)


def test_validate_rows_rejects_changed_definition_field():
    data = rows()
    next(r for r in data if r["rule_id"] == "S001")["name"] = "tampered"
    with pytest.raises(InvalidRules):
        validate_rows(data)


def test_fingerprint_deterministic_and_order_independent():
    assert fingerprint({"a": 1, "b": 2}) == fingerprint({"b": 2, "a": 1})
    assert fingerprint({"a": 1}) != fingerprint({"a": 2})


def test_rules_revision_changes_with_status():
    before = rules_revision(rows())
    data = rows()
    next(r for r in data if r["rule_id"] == "S008")["status"] = 0
    after = rules_revision(data)
    assert before != after


def test_rules_revision_stable_for_same_rows():
    assert rules_revision(rows()) == rules_revision(rows())


def test_definitions_injects_api_credential_field_pattern_for_s006():
    s006 = next(d for d in definitions() if d["rule_id"] == "S006")
    assert all(m["field_pattern"] for m in json.loads(s006["matchers"]))
    # Non-S006 rules keep their json field_pattern (null for fixed rules).
    s001 = next(d for d in definitions() if d["rule_id"] == "S001")
    assert json.loads(s001["matchers"])[0]["field_pattern"] is None


def test_canonical_rejects_nan_via_rules_module():
    with pytest.raises(ValueError):
        canonical({"x": float("nan")})


@pytest.mark.parametrize("field", ["label_pattern", "explanation_pattern"])
@pytest.mark.parametrize("value", [None, "", 123])
def test_labelled_scanner_requires_complete_pattern_configuration(field, value):
    matcher = json.loads(DEFINITION_MAP["S007"]["matchers"])[0]
    matcher[field] = value
    with pytest.raises(InvalidRules):
        _validate_matcher_config([matcher])


@pytest.mark.parametrize("rid", ["S007", "S008"])
@pytest.mark.parametrize("field", ["label_pattern", "explanation_pattern"])
def test_label_and_explanation_changes_affect_definition_version(monkeypatch, rid, field):
    from ksc_mem0_server.sensitive import rules

    source = json.loads(files("ksc_mem0_server.sensitive").joinpath("data/rules.json").read_text(encoding="utf-8"))
    target = next(row for row in source if row["rule_id"] == rid)
    # Change actual recognition semantics, not just a descriptive version label.
    target["matchers"][0][field] = r"(?!)"
    resource = SimpleNamespace(read_text=lambda **kwargs: json.dumps(source, ensure_ascii=False))
    monkeypatch.setattr(rules, "files", lambda *args: SimpleNamespace(joinpath=lambda *args: resource))
    changed = {row["rule_id"]: row for row in definitions()}
    assert changed[rid]["definition_version"] != DEFINITION_MAP[rid]["definition_version"]
    other = "S008" if rid == "S007" else "S007"
    assert changed[other]["definition_version"] == DEFINITION_MAP[other]["definition_version"]
