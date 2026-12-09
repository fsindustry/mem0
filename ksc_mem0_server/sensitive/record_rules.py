"""Project historical child-rule hits onto public parent IDs without rewriting records."""

from .rules import DEFINITION_MAP, parent_rule_id


def public_record(record):
    grouped = {}
    for hit in record.get("hit_rules") or []:
        rid = parent_rule_id(hit["rule_id"])
        if rid not in grouped:
            grouped[rid] = {
                "rule_id": rid,
                "name": DEFINITION_MAP[rid]["name"] if rid in DEFINITION_MAP else hit.get("name"),
                "hit_count": 0,
                "definition_version": hit.get("definition_version"),
            }
        item = grouped[rid]
        item["hit_count"] += hit.get("hit_count", 0)
        if rid != hit["rule_id"] or "legacy_definition_versions" in item:
            # Old matcher versions are not versions of the new composite rule.
            item["definition_version"] = None
            versions = item.setdefault("legacy_definition_versions", [])
            if hit.get("definition_version") and hit["definition_version"] not in versions:
                versions.append(hit["definition_version"])
    spans = [
        {**span, "rule_ids": sorted({parent_rule_id(rid) for rid in span.get("rule_ids", [])})}
        for span in record.get("hit_spans") or []
    ]
    return {**record, "hit_rules": list(grouped.values()), "hit_spans": spans}
