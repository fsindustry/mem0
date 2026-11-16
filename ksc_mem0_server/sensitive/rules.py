"""Versioned source definitions; SQL may only change runtime status."""

import hashlib
import json
from importlib.resources import files
from types import MappingProxyType

from .errors import InvalidRules
from .validators import API_CREDENTIAL_FIELD_PATTERN


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def definitions():
    source = files(__package__).joinpath("data/rules.json").read_text(encoding="utf-8")
    result = []
    for item in json.loads(source):
        if item["rule_id"].startswith("S006."):
            item["field_pattern"] = API_CREDENTIAL_FIELD_PATTERN
        definition = {k: v for k, v in item.items() if k not in ("status", "retired")}
        item["definition_version"] = fingerprint(definition)
        result.append(MappingProxyType(item))
    return tuple(result)


DEFINITIONS = definitions()
DEFINITION_MAP = MappingProxyType({r["rule_id"]: r for r in DEFINITIONS})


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
