"""Evaluate every verbatim table example, keeping excluded AI scope explicit."""

import json
import re
from pathlib import Path

from ksc_mem0_server.sensitive.errors import SensitiveError

EXAMPLES = json.loads((Path(__file__).parent / "fixtures/desktop_rule_examples.json").read_text())


def evaluate(runtime, case):
    original = re.sub(r"^【[^\n]*】\n", "", case["input"])
    try:
        value = json.loads(original)
    except json.JSONDecodeError:
        value = None
    structured = isinstance(value, dict)
    fields = {"metadata": value} if structured else {"text": original}
    excluded = case["rule"] in ("S009", "S010") or "AI预期" in case["verification"]
    result = {
        **case,
        "in_scope": not excluded,
        "scope_reason": "S009实现范围待用户确认"
        if case["rule"] == "S009"
        else "用户排除S010"
        if case["rule"] == "S010"
        else "用户排除AI检测"
        if excluded
        else "程序检测及格式验证",
    }
    try:
        prepared = runtime.prepare_fields(fields, source="v1", scope={"user_id": "document-synthetic"})
        output = prepared.fields["metadata"] if structured else prepared.fields["text"]

        def normalize(item):
            if isinstance(item, str):
                return re.sub(r"<[^<>\n]+>", "(敏感信息已过滤)", item)
            if isinstance(item, dict):
                return {k: normalize(v) for k, v in item.items()}
            if isinstance(item, list):
                return [normalize(v) for v in item]
            return item

        expected = json.loads(case["expected"]) if structured else case["expected"]
        # The rule document uses a generic semantic placeholder. Compare the
        # complete surrounding content, then assert exact typed markers separately.
        typed_markers = re.findall(r"<[^<>\n]+>", json.dumps(output, ensure_ascii=False))
        required_marker = {"S004": "<已脱敏_云厂商AK>", "S006": "<已脱敏_API凭据>"}.get(case["rule"])
        marker_policy = required_marker is None or all(marker == required_marker for marker in typed_markers)
        source_policy = marker_policy
        if case["rule"] == "S004":
            # Latest explicit user instruction overrides the original no-tail
            # clause. Preserve both verdicts instead of rewriting source examples.
            marker_policy = all(
                marker == "<已脱敏_云厂商AK>"
                or re.fullmatch(r"<云厂商AK_[^<>_]+_[A-Za-z0-9_./+=-]{4}\*{4}[A-Za-z0-9_./+=-]{4}>", marker)
                for marker in typed_markers
            )
        match = normalize(output) == expected and marker_policy
        override = match and not source_policy
        result.update(
            actual=output,
            matches_document=normalize(output) == expected and source_policy,
            matches_current_policy=match,
            literal_format_matches=(output == expected),
            typed_marker_policy_matches=marker_policy,
            source_policy_matches=source_policy,
            user_override="S004按后续用户指令保留厂商及首尾各4位" if override else None,
            status=(("PASS_OVERRIDE" if override else "PASS") if match else "FAIL")
            if not excluded
            else ("EXCLUDED_MATCH" if match else "EXCLUDED_DIFFERENT"),
        )
        return result
    except SensitiveError as error:
        return {
            **result,
            "actual": "reject",
            "http_status": error.status,
            "error_code": error.code,
            "matches_document": False,
            "status": "EXCLUDED_DIFFERENT" if excluded else "FAIL",
        }
