"""Deterministic ingress filtering with original-code-point spans and one render pass."""

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from datetime import date

from .errors import SensitiveError
from .rules import canonical
from .validators import (
    API_CREDENTIAL_FIELD_PATTERN,
    BANK_LABELS,
    PHONE_LABELS,
    bank_value_span,
    db_uri_password_spans,
    field_name_matches,
    github_app_token_check,
    id_ok,
    jdbc_sqlserver_password_spans,
)

MAX_BYTES = 4 * 1024 * 1024
TOKEN_START = re.compile(
    r"(?<![A-Za-z0-9_./+\-])(?:LTAI|AKID|ALTAK|JDC_|AKLT|AKIA|ASIA|AIza|ya29\.|amzn\.mws\.|github_pat_|gh[pousr]_)[A-Za-z0-9_./+=\-]*"
)
CONNECTION_START = re.compile(
    r"(?i)(?<![A-Za-z0-9+._-])(?:jdbc:)?(?:postgresql|postgres|mysql|mariadb|mssql|sqlserver|mongodb\+srv|mongodb|oracle|sql)://|jdbc:oracle:(?:thin|oci):"
)
PASSWORD_FIELD = re.compile(
    r"\A(?:password|passwd|dbpasswd|db_password|database_password|login_password|irc_pass|密码|口令|登录密码|数据库密码)\Z"
)
PRIORITY = {"S011": 0, "S001": 2, "S007": 3, "S008": 4}


@dataclass(frozen=True)
class FilterResult:
    fields: dict
    context: str
    spans: list
    hits: list
    total_hits: int


def truncate(text, spans, limit):
    end = min(limit, len(text))
    for span in spans:
        if span["start"] < end < span["end"]:
            end = span["start"]
    return text[:end], [s for s in spans if s["end"] <= end], end < len(text)


class SensitiveSanitizer:
    def __init__(self, dictionaries=None, *, hmac_key=None, hmac_version="v1", product_id="", clock=time.monotonic):
        self.dictionaries = dictionaries or {}
        self.clock = clock
        self.hmac_key, self.hmac_version, self.product_id = hmac_key, hmac_version, product_id
        if hmac_key is not None and len(hmac_key) < 32:
            raise ValueError("Sensitive HMAC key must contain at least 32 bytes")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", hmac_version):
            raise ValueError("Invalid sensitive HMAC key version")

    def _replacement(self, rid, value):
        if rid == "S011":
            return "<已脱敏_数据库密码>"
        if rid == "S008":
            digits = re.sub(r"[ \t-]", "", value)
            for prefix in ("+86", "0086"):
                if digits.startswith(prefix):
                    digits = digits[len(prefix) :]
                    break
            suffix = ""
            if self.hmac_key:
                message = canonical([self.hmac_version, self.product_id, digits]).encode()
                code = hmac.new(self.hmac_key, message, hashlib.sha256).hexdigest()[:16]
                suffix = f"_#{self.hmac_version}:{code}"
            return f"<手机号_{digits[:3]}****{digits[-4:]}{suffix}>"
        if rid == "S001":
            district = self.dictionaries.get("districts", {}).get(value[:6])
            if district:
                sex = "男" if int(value[16]) % 2 else "女"
                return f"<身份证_地区:{district}_出生:{value[6:10]}年_性别:{sex}_尾号{value[-4:]}>"
            return "<已脱敏_身份证>"
        if rid == "S007":
            digits = re.sub(r"[ \t-]", "", value)
            banks = self.dictionaries.get("banks", {})
            prefix = next((p for p in sorted(banks, key=len, reverse=True) if digits.startswith(p)), None)
            if prefix:
                return f"<银行卡_{banks[prefix]}_{digits[:6]}******{digits[-4:]}>"
            return "<已脱敏_银行卡>"
        if rid.startswith("S004."):
            vendor = self.dictionaries.get("vendors", {}).get(rid)
            return f"<云厂商AK_{vendor}_{value[:4]}****{value[-4:]}>" if vendor else "<已脱敏_云厂商AK>"
        prefix = "github_pat_" if value.startswith("github_pat_") else value[:4]
        return f"<API凭证_{prefix}****{value[-4:]}>"

    @staticmethod
    def _connection_end(text, start):
        quoted = start > 0 and text[start - 1] in "\"'"
        terminator = text[start - 1] if quoted else None
        braces = False
        jdbc = text[start : start + 17].lower().startswith("jdbc:sqlserver://")
        # JDBC property values may contain spaces, quotes and punctuation.
        # Without a wrapper, consume the entire line and let the driver parser
        # validate it. A URI may contain an apostrophe, so quotes cannot serve
        # as generic delimiters there either.
        delimiters = "\r\n" if jdbc else " \t\r\n"
        i = start
        while i < len(text):
            ch = text[i]
            if braces:
                if ch == "}":
                    if i + 1 < len(text) and text[i + 1] == "}":
                        i += 2
                        continue
                    braces = False
            elif ch == "{" and jdbc:
                braces = True
            elif ch == terminator:
                line_end = re.compile(r"[\r\n]").search(text, i + 1)
                tail = text[i + 1 : line_end.start() if line_end else len(text)]
                if tail.strip(" \t,;，。；<>)}]"):
                    # This may be a password character rather than the closing
                    # wrapper. Do not accept a truncated connection as valid.
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
                break
            elif not quoted and ch in delimiters:
                break
            i += 1
        if braces or (quoted and i == len(text)):
            raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
        return i

    @staticmethod
    def _number_value(text, start, rid):
        if start < len(text) and text[start] in "\"'":
            stop = text.find(text[start], start + 1)
            if stop < 0:
                raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
            return start + 1, stop
        match = re.compile(r"[+0-9 \t-]*").match(text, start)
        stop = match.end()
        if stop < len(text) and (text[stop].isascii() and (text[stop].isalnum() or text[stop] in "+-_")):
            raise SensitiveError(
                "SENSITIVE_AMBIGUOUS_BANK_VALUE" if rid == "S007" else "SENSITIVE_UNSUPPORTED_FIELD", 400
            )
        if re.compile(r"[,，][ \t]*[0-9]").match(text, stop):
            raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
        return start, stop

    @staticmethod
    def _validate_number(text, start, end, rid):
        if rid == "S007":
            try:
                return bank_value_span(text, start, end)
            except ValueError:
                raise SensitiveError("SENSITIVE_AMBIGUOUS_BANK_VALUE", 400) from None
        original = text[start:end]
        stripped = original.strip(" \t")
        offset = len(original) - len(original.lstrip(" \t"))
        if not re.fullmatch(r"(?:(?:\+86|0086)[ \t-]?)?1[3-9][0-9](?:[ \t-]?[0-9]{4}){2}", stripped):
            raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
        return start + offset, start + offset + len(stripped)

    def scan(self, text, snapshot, *, field_name=None, deadline=None):
        enabled = {r["rule_id"]: r for r in snapshot.enabled}
        edits = []

        def add(start, end, rid):
            if deadline is not None and self.clock() > deadline:
                raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
            edits.append(
                {"start": start, "end": end, "rid": rid, "replacement": self._replacement(rid, text[start:end])}
            )

        supported_secret = False
        if "S011" in enabled:
            # Recognize unsupported driver grammars only from their connection
            # parameter context, never from a lone natural-language password.
            for line in text.splitlines():
                odbc = re.search(r"(?i)(?<![\w])(?:driver|dsn)[ \t]*=", line) and re.search(
                    r"(?i)(?:^|;)[ \t]*(?:pwd|password)[ \t]*=[ \t]*[^; \t]", line
                )
                libpq = (
                    re.search(r"(?i)(?<!\S)(?:host|hostaddr)[ \t]*=", line)
                    and re.search(r"(?i)(?<!\S)(?:dbname|user)[ \t]*=", line)
                    and re.search(r"(?i)(?<!\S)password[ \t]*=[ \t]*[^ \t]", line)
                )
                if odbc or libpq:
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
            covered_end = -1
            for match in CONNECTION_START.finditer(text):
                if match.start() < covered_end:
                    continue
                end = self._connection_end(text, match.start())
                covered_end = end
                value = text[match.start() : end]
                try:
                    if value.lower().startswith("jdbc:sqlserver://"):
                        spans = jdbc_sqlserver_password_spans(value)
                    else:
                        spans = db_uri_password_spans(value)
                except ValueError:
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400) from None
                if any(
                    not any(a <= nested.start() < b for a, b in spans)
                    for nested in CONNECTION_START.finditer(value, match.end() - match.start())
                ):
                    # A line-sized JDBC candidate must not swallow a separate
                    # connection whose password was not handled by its parser.
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
                if not value.lower().startswith("jdbc:sqlserver://") and end < len(text) and text[end] in " \t":
                    location = value.split("://", 1)[1]
                    unfinished_authority = (
                        "@" not in location and ":" in location and not any(ch in location for ch in "/?")
                    )
                    if unfinished_authority or any(b == len(value) for _, b in spans):
                        # A numeric password prefix can look like a host:port;
                        # a final query password can continue after a raw space.
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
                for a, b in spans:
                    add(match.start() + a, match.start() + b, "S011")
                supported_secret |= bool(spans) and match.start() == 0 and end == len(text)
        fixed = [r for r in snapshot.enabled if r["fullmatch_pattern"]]
        for match in TOKEN_START.finditer(text):
            # A prose sentence can end in a dot. Do not strip letters, digits,
            # underscores or other token characters to manufacture a valid prefix.
            value = match.group().rstrip(".")
            token_end = match.start() + len(value)
            for row in fixed:
                rid = row["rule_id"]
                if snapshot.compiled[rid]["fullmatch_pattern"].fullmatch(value):
                    if rid == "S006.08" and not github_app_token_check(value):
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_CREDENTIAL", 400)
                    add(match.start(), token_end, rid)
                    supported_secret |= match.start() == 0 and token_end == len(text)
                    break
        if "S001" in enabled:
            for match in snapshot.compiled["S001"]["pattern"].finditer(text):
                if id_ok(match.group(), date.today()):
                    add(match.start(), match.end(), "S001")
        for rid, labels in (("S007", BANK_LABELS), ("S008", PHONE_LABELS)):
            if rid not in enabled:
                continue
            pattern = snapshot.compiled[rid].get("field_pattern")
            if field_name is not None and pattern and pattern.fullmatch(field_name.strip().casefold()):
                a, b = self._validate_number(text, 0, len(text), rid)
                add(a, b, rid)
            else:
                label = "|".join(re.escape(v) for v in sorted(labels, key=len, reverse=True))
                head = re.compile(r"(?:" + label + r")[\"\']?[ \t]*(?:(?:[:：]|是)[ \t]*|(?=[+0-9]))(?:是[ \t]*)?")
                for match in head.finditer(text):
                    a, b = self._number_value(text, match.end(), rid)
                    a, b = self._validate_number(text, a, b, rid)
                    add(a, b, rid)
        if (
            field_name
            and (
                PASSWORD_FIELD.fullmatch(field_name.strip().casefold())
                or field_name_matches(API_CREDENTIAL_FIELD_PATTERN, field_name)
            )
            and text
            and not supported_secret
        ):
            raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
        return edits

    @staticmethod
    def render(text, edits):
        groups = []
        for edit in sorted(edits, key=lambda e: (e["start"], -e["end"])):
            if groups and edit["start"] < groups[-1]["end"]:
                group = groups[-1]
                group["end"] = max(group["end"], edit["end"])
                group["edits"].append(edit)
            else:
                groups.append({"start": edit["start"], "end": edit["end"], "edits": [edit]})
        output, spans, cursor, length = [], [], 0, 0
        for group in groups:
            before = text[cursor : group["start"]]
            output.append(before)
            length += len(before)
            winner = min(group["edits"], key=lambda e: (PRIORITY.get(e["rid"], 1), -(e["end"] - e["start"])))
            # A partial overlap may contain values outside the winning candidate: mask the union in full.
            replacement = (
                winner["replacement"]
                if (winner["start"], winner["end"]) == (group["start"], group["end"])
                else "<已脱敏>"
            )
            output.append(replacement)
            spans.append(
                {
                    "start": length,
                    "end": length + len(replacement),
                    "rule_ids": sorted({e["rid"] for e in group["edits"]}),
                }
            )
            length += len(replacement)
            cursor = group["end"]
        output.append(text[cursor:])
        return "".join(output), spans

    def prepare_fields(self, fields, snapshot):
        deadline = self.clock() + 5.0
        if len(canonical(fields).encode()) > MAX_BYTES:
            raise SensitiveError("SENSITIVE_INPUT_TOO_LARGE", 413)
        sections, spans, counts = [], [], {}
        offset = 0

        def leaf(value, path, key=None):
            nonlocal offset
            if self.clock() > deadline:
                raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
            edits = self.scan(value, snapshot, field_name=key, deadline=deadline)
            safe, local = self.render(value, edits)
            header = f"[{path}]\n"
            if sections:
                offset += 2
            offset += len(header)
            for span in local:
                spans.append({**span, "start": span["start"] + offset, "end": span["end"] + offset})
            for edit in edits:
                counts[edit["rid"]] = counts.get(edit["rid"], 0) + 1
            sections.append(header + safe)
            offset += len(safe)
            return safe

        def walk(value, path, key=None, depth=0):
            if depth > 64:
                raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
            number_rule = next(
                (
                    rid
                    for rid in ("S007", "S008")
                    if key is not None
                    and rid in {r["rule_id"] for r in snapshot.enabled}
                    and field_name_matches(snapshot.compiled[rid]["field_pattern"].pattern, key)
                ),
                None,
            )
            if number_rule:
                if type(value) not in (str, int):
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
                return leaf(str(value), path, key)
            if key and (
                PASSWORD_FIELD.fullmatch(key.strip().casefold())
                or field_name_matches(API_CREDENTIAL_FIELD_PATTERN, key)
            ):
                if value not in (None, "") and not isinstance(value, str):
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
            if isinstance(value, str):
                return leaf(value, path, key)
            if isinstance(value, dict):
                output = {}
                for name in sorted(value):
                    if not isinstance(name, str) or self.scan(name, snapshot):
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
                    output[name] = walk(value[name], f"{path}[{json.dumps(name, ensure_ascii=False)}]", name, depth + 1)
                return output
            if isinstance(value, list):
                return [walk(v, f"{path}[{i}]", None, depth + 1) for i, v in enumerate(value)]
            return value

        result = {}
        for name, value in fields.items():
            if name == "messages":
                result[name] = [
                    {**m, "content": leaf(m["content"], f"messages[{i}].content")} for i, m in enumerate(value)
                ]
            else:
                result[name] = walk(value, name)
        context = "\n\n".join(sections)
        if self.clock() > deadline:
            raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
        if max(len(canonical(result).encode()), len(context.encode())) > MAX_BYTES:
            raise SensitiveError("SENSITIVE_INPUT_TOO_LARGE", 413)
        by_id = {r["rule_id"]: r for r in snapshot.rows}
        hits = [
            {
                "rule_id": rid,
                "name": by_id[rid]["name"],
                "definition_version": by_id[rid]["definition_version"],
                "hit_count": count,
            }
            for rid, count in sorted(counts.items())
        ]
        return FilterResult(result, context, spans, hits, sum(counts.values()))
