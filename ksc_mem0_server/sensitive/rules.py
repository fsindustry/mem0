"""Versioned source definitions; SQL may only change runtime status."""

import hashlib
import json
from importlib.resources import files
from types import MappingProxyType

from .errors import InvalidRules
from .validators import API_CREDENTIAL_FIELD_PATTERN, PASSWORD_FIELD_PATTERN


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _validate_matcher_config(matchers):
    if not isinstance(matchers, list):
        raise InvalidRules()
    keys = set()
    for matcher in matchers:
        if not isinstance(matcher, dict) or "status" in matcher:
            raise InvalidRules()
        key = matcher.get("key")
        if not isinstance(key, str) or not key or key in keys:
            raise InvalidRules()
        keys.add(key)
        for name in ("pattern", "fullmatch_pattern", "field_pattern", "label_pattern", "explanation_pattern"):
            if matcher.get(name) is not None and not isinstance(matcher[name], str):
                raise InvalidRules()
        if matcher.get("scanner") == "labelled" and any(
            not matcher.get(name) for name in ("label_pattern", "explanation_pattern")
        ):
            raise InvalidRules()
        if any(name in matcher for name in ("generic_label_pattern", "generic_value_pattern")) and (
            matcher.get("scanner") != "labelled"
            or any(
                not isinstance(matcher.get(name), str) or not matcher[name]
                for name in ("generic_label_pattern", "generic_value_pattern")
            )
        ):
            raise InvalidRules()
        if any(name in matcher for name in ("issuer_label_pattern", "issuer_value_pattern", "issuer_aliases")):
            pattern = matcher.get("issuer_label_pattern")
            aliases = matcher.get("issuer_aliases")
            if (
                matcher.get("scanner") != "labelled"
                or not isinstance(pattern, str)
                or pattern.count("{bank_names}") != 1
                or not isinstance(matcher.get("issuer_value_pattern"), str)
                or not matcher["issuer_value_pattern"]
                or not isinstance(aliases, list)
                or not all(isinstance(name, str) and len(name.strip()) >= 2 for name in aliases)
            ):
                raise InvalidRules()
        prefixes = matcher.get("prefixes", [])
        if not isinstance(prefixes, list) or any(not isinstance(p, str) or not p for p in prefixes):
            raise InvalidRules()
        if matcher.get("fullmatch_pattern") and not prefixes:
            raise InvalidRules()


def definitions():
    source = files(__package__).joinpath("data/rules.json").read_text(encoding="utf-8")
    result = []
    for item in json.loads(source):
        if item["rule_id"] == "S006":
            for matcher in item["matchers"]:
                matcher["field_pattern"] = API_CREDENTIAL_FIELD_PATTERN
        if item["rule_id"] == "S003":
            for matcher in item["matchers"]:
                matcher["field_pattern"] = PASSWORD_FIELD_PATTERN
        _validate_matcher_config(item["matchers"])
        # Keep database definitions and row snapshots flat and immutable. The
        # matcher array is serialized once into TEXT, compiled only on reload.
        item["matchers"] = canonical(item["matchers"])
        definition = {k: v for k, v in item.items() if k not in ("status", "retired")}
        item["definition_version"] = fingerprint(definition)
        result.append(MappingProxyType(item))
    return tuple(result)


DEFINITIONS = definitions()
DEFINITION_MAP = MappingProxyType({r["rule_id"]: r for r in DEFINITIONS})


def matcher_definitions(row):
    """Decode the persisted TEXT configuration; never called in the match path."""
    try:
        result = json.loads(row["matchers"])
        if not isinstance(result, list) or any(not isinstance(m, dict) for m in result):
            raise ValueError()
        return result
    except (KeyError, TypeError, ValueError):
        raise InvalidRules() from None


def parent_rule_id(rule_id):
    """Historical record presentation only; management accepts parent IDs."""
    parent, _, _ = rule_id.partition(".")
    return parent if parent in ("S004", "S006") else rule_id


def record_rule_ids(rule_ids):
    """Include legacy child IDs when filtering records by a parent rule."""
    result = list(rule_ids)
    for rid in rule_ids:
        if rid == "S004":
            result.extend(f"S004.{i:02d}" for i in range(1, 7))
        elif rid == "S006":
            result.extend(f"S006.{i:02d}" for i in range(1, 12))
            result.append("S006.other")
    return tuple(dict.fromkeys(result))


def validate_rows(rows):
    current = {r["rule_id"]: r for r in rows if not r.get("retired")}
    if len(current) != len([r for r in rows if not r.get("retired")]) or current.keys() != DEFINITION_MAP.keys():
        raise InvalidRules()
    for rid, expected in DEFINITION_MAP.items():
        actual = current[rid]
        for key, value in expected.items():
            if key not in ("status", "retired") and actual.get(key) != value:
                raise InvalidRules()
        if actual.get("status") not in (0, 1) or (actual["status"] and not expected["executable"]):
            raise InvalidRules()
    return tuple(MappingProxyType(dict(r)) for r in sorted(rows, key=lambda r: r["rule_id"]))


def rules_revision(rows):
    return fingerprint(
        [
            {k: r[k] for k in ("rule_id", "definition_version", "status", "retired")}
            for r in sorted(rows, key=lambda r: r["rule_id"])
        ]
    )
