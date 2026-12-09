"""Deterministic ingress filtering with original-code-point spans and one render pass."""

import hashlib
import hmac
import re
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date

from .errors import SensitiveError
from .redacted import (
    CREDENTIAL_FIELD_MARKER,
    CREDENTIAL_MARKER,
    DB_PASSWORD_MARKER,
    PASSWORD_MARKER,
    bank_marker_pattern,
    connection_validation_view,
    identity_marker_pattern,
    number_marker_end,
)
from .rules import canonical
from .validators import (
    API_CREDENTIAL_FIELD_PATTERN,
    PASSWORD_FIELD_PATTERN,
    SUSPECTED_PHONE_12,
    bank_value_span,
    basic_payload_ok,
    db_uri_password_spans,
    field_name_matches,
    github_app_token_check,
    id_ok,
    jdbc_sqlserver_password_spans,
    luhn_ok,
    password_is_explanation,
    password_value_span,
)

DEFAULT_INPUT_MAX_BYTES = 4 * 1024 * 1024
CONNECTION_START = re.compile(
    r"(?i)(?<![A-Za-z0-9+._-])(?:jdbc:)?(?:postgresql|postgres|mysql|mariadb|mssql|sqlserver|mongodb\+srv|mongodb|oracle|sql)://|jdbc:oracle:(?:thin|oci):"
)
PRIORITY = {"S003": 0, "S011": 0, "S001": 2, "S007": 3, "S008": 4}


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
    def __init__(
        self,
        dictionaries=None,
        *,
        hmac_key=None,
        hmac_version="v1",
        product_id="",
        input_max_bytes=DEFAULT_INPUT_MAX_BYTES,
        input_max_bytes_provider=None,
        clock=time.monotonic,
    ):
        if type(input_max_bytes) is not int or input_max_bytes < 1:
            raise ValueError("Sensitive input size limit must be a positive integer")
        self.dictionaries = dictionaries or {}
        self._bank_marker_pattern = bank_marker_pattern(
            {**self.dictionaries.get("banks", {}), **self.dictionaries.get("bank_lengths", {})}
        )
        self._bank_prefixes = tuple(
            sorted(
                set(self.dictionaries.get("banks", {}))
                | {key.partition(":")[0] for key in self.dictionaries.get("bank_lengths", {})},
                key=lambda key: (-len(key), key),
            )
        )
        self._identity_marker_pattern = identity_marker_pattern(self.dictionaries.get("districts", {}))
        self.clock = clock
        self._input_max_bytes = input_max_bytes
        self._input_max_bytes_provider = input_max_bytes_provider
        self.hmac_key, self.hmac_version, self.product_id = hmac_key, hmac_version, product_id
        if hmac_key is not None and len(hmac_key) < 32:
            raise ValueError("Sensitive HMAC key must contain at least 32 bytes")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", hmac_version):
            raise ValueError("Invalid sensitive HMAC key version")

    @property
    def input_max_bytes(self):
        if self._input_max_bytes_provider is not None:
            return self._input_max_bytes_provider()
        return self._input_max_bytes

    def _replacement(self, rid, value, matcher=None):
        if rid == "S003":
            return PASSWORD_MARKER
        if rid == "S006":
            # All credentials are replaced in full, including fixed formats.
            return CREDENTIAL_MARKER
        if rid == "S011":
            return "<已脱敏_数据库密码>"
        if rid == "S008":
            digits = re.sub(r"[ \t-]", "", value)
            for prefix in ("+86", "0086"):
                if digits.startswith(prefix):
                    digits = digits[len(prefix) :]
                    break
            if re.fullmatch(r"1[3-9][0-9]{9}", digits) is None:
                return "<已脱敏_手机号>"
            suffix = ""
            if self.hmac_key:
                message = canonical([self.hmac_version, self.product_id, digits]).encode()
                code = hmac.new(self.hmac_key, message, hashlib.sha256).hexdigest()[:16]
                suffix = f"_#{self.hmac_version}:{code}"
            return f"<手机号_{digits[:3]}****{digits[-4:]}{suffix}>"
        if rid == "S001":
            district = self.dictionaries.get("districts", {}).get(value[:6]) or "未知地区"
            sex = "男" if int(value[16]) % 2 else "女"
            return f"<身份证_地区:{district}_出生:{value[6:10]}年_性别:{sex}_尾号{value[-4:]}>"
        if rid == "S007":
            digits = re.sub(r"[ \t-]", "", value)
            if not luhn_ok(digits):
                return "<已脱敏_银行卡>"
            banks = self.dictionaries.get("banks", {})
            lengths = self.dictionaries.get("bank_lengths", {})
            prefix = next((p for p in self._bank_prefixes if digits.startswith(p)), None)
            if prefix:
                bank = lengths.get(f"{prefix}:{len(digits)}") or banks.get(prefix) or "未知银行"
            else:
                bank = "未知银行"
            return f"<银行卡_{bank}_{digits[:6]}******{digits[-4:]}>"
        if rid == "S004":
            vendor = self.dictionaries.get("vendors", {}).get(matcher.get("key") if matcher else None)
            if vendor:
                return f"<云厂商AK_{vendor}_{value[:4]}****{value[-4:]}>"
            return "<已脱敏_云厂商AK>"
        raise SensitiveError("SENSITIVE_PROCESSING_FAILED")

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
                # A recognized card label establishes the protective scope.
                # Keep boundary validation, but a failed checksum is not a leak exemption.
                return bank_value_span(text, start, end, check_luhn=False)
            except ValueError:
                raise SensitiveError("SENSITIVE_AMBIGUOUS_BANK_VALUE", 400) from None
        original = text[start:end]
        stripped = original.strip(" \t")
        offset = len(original) - len(original.lstrip(" \t"))
        if not re.fullmatch(
            r"(?:(?:\+86|0086)[ \t-]?)?1[3-9][0-9](?:[ \t-]?[0-9]{4}){2}", stripped
        ) and not SUSPECTED_PHONE_12.fullmatch(stripped):
            raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
        return start + offset, start + offset + len(stripped)

    def scan(self, text, snapshot, *, field_name=None, deadline=None, allow_redacted=False):
        enabled = {r["rule_id"]: r for r in snapshot.enabled}
        edits = []
        seen = set()

        def add(start, end, rid, matcher=None):
            if deadline is not None and self.clock() > deadline:
                raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
            key = (rid, start, end)
            if key in seen:
                return
            seen.add(key)
            edits.append(
                {
                    "start": start,
                    "end": end,
                    "rid": rid,
                    "replacement": self._replacement(rid, text[start:end], matcher),
                    "force_full": rid == "S007" and not luhn_ok(re.sub(r"[ \t-]", "", text[start:end])),
                }
            )

        # A field name is only a candidate, not proof of a trusted source/path.
        # There is no approved-source registry here. Unknown candidate values
        # therefore take the conservative filtering fallback, never an AI verdict.
        if "S003" in enabled and field_name is not None and text:
            for matcher in snapshot.compiled["S003"]:
                if matcher["field_pattern"].fullmatch(field_name.strip().casefold()):
                    add(0, len(text), "S003", matcher)
                    return edits

        supported_secret = bool(allow_redacted and "S006" in enabled and CREDENTIAL_FIELD_MARKER.fullmatch(text))
        if "S006" in enabled and field_name and field_name_matches(API_CREDENTIAL_FIELD_PATTERN, field_name) and text:
            if supported_secret:
                return edits
            if field_name.strip().casefold() != "authorization":
                # Explicit credential fields need not have a known vendor format.
                add(0, len(text), "S006")
                return edits
            basic = re.fullmatch(r"(?i)Basic[ \t]+(?P<value>\S+)", text)
            if basic:
                if not basic_payload_ok(basic.group("value")):
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CREDENTIAL", 400)
                add(*basic.span("value"), "S006")
                return edits
        connection_ranges = []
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
                connection_ranges.append((match.start(), end))
                covered_end = end
                value = text[match.start() : end]
                validation_value, markers = connection_validation_view(value) if allow_redacted else (value, [])
                try:
                    if value.lower().startswith("jdbc:sqlserver://"):
                        spans = jdbc_sqlserver_password_spans(validation_value)
                    else:
                        spans = db_uri_password_spans(validation_value)
                except ValueError:
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400) from None
                password_starts = [a for a, _ in spans]
                for a, b in markers:
                    index = bisect_right(password_starts, a) - 1
                    if index < 0 or b > spans[index][1]:
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
                masked_passwords = {(a, b) for a, b in spans if allow_redacted and value[a:b] == DB_PASSWORD_MARKER}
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
                    if unfinished_authority or any(
                        b == len(value) and (a, b) not in masked_passwords for a, b in spans
                    ):
                        # A numeric password prefix can look like a host:port;
                        # a final query password can continue after a raw space.
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_CONNECTION", 400)
                for a, b in spans:
                    if (a, b) not in masked_passwords:
                        add(match.start() + a, match.start() + b, "S011")
                supported_secret |= bool(spans) and match.start() == 0 and end == len(text)
        elif "S003" in enabled:
            # Do not partially reinterpret URI/JDBC properties when S011 is off.
            # Such connections are outside S003's plain labeled-value grammar.
            for match in CONNECTION_START.finditer(text):
                if connection_ranges and match.start() < connection_ranges[-1][1]:
                    continue
                ends = [pos for pos in (text.find("\r", match.start()), text.find("\n", match.start())) if pos >= 0]
                connection_ranges.append((match.start(), min(ends) if ends else len(text)))
        if "S003" in enabled:
            connection_starts = [a for a, _ in connection_ranges]
            # Field grammar is independent of switches; each following value
            # still uses its own rule's enabled state and existing validator.
            following_fields = tuple(m["pattern"] for m in snapshot.compiled["S003"]) + tuple(
                m["label_pattern"] for rid in ("S007", "S008") for m in snapshot.compiled.get(rid, ())
            )
            for matcher in snapshot.compiled["S003"]:
                covered_end = -1
                line_start = scanned_to = 0
                for match in matcher["pattern"].finditer(text):
                    idx = bisect_right(connection_starts, match.start()) - 1
                    if match.start() < covered_end or (idx >= 0 and match.start() < connection_ranges[idx][1]):
                        continue
                    if deadline is not None and self.clock() > deadline:
                        raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
                    # Search disjoint ranges rather than rescanning a long line
                    # from the beginning for every quoted candidate.
                    line_start = max(
                        line_start,
                        text.rfind("\n", scanned_to, match.start()) + 1,
                        text.rfind("\r", scanned_to, match.start()) + 1,
                    )
                    scanned_to = match.start()
                    try:
                        span = password_value_span(
                            text, match.end(), allow_counted_suffix=True, allow_redacted=allow_redacted,
                            following_fields=following_fields,
                        )
                    except ValueError:
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400) from None
                    if span is not None:
                        start, end, covered_end = span
                        if not password_is_explanation(text, match.start(), start, end, line_start=line_start):
                            add(start, end, "S003", matcher)
        if "S006" in enabled:
            for matcher in snapshot.compiled["S006"]:
                if matcher["scanner"] == "credential_context":
                    # Earlier scanners may cover a credential label inside a
                    # Bearer/Basic value. Merge their ranges once, then advance
                    # alongside finditer instead of searching all previous edits.
                    ranges = []
                    for start, end in sorted((e["start"], e["end"]) for e in edits if e["rid"] == "S006"):
                        if ranges and start <= ranges[-1][1]:
                            ranges[-1] = (ranges[-1][0], max(end, ranges[-1][1]))
                        else:
                            ranges.append((start, end))
                    index, covered_end = 0, -1
                    for match in matcher["pattern"].finditer(text):
                        while index < len(ranges) and ranges[index][1] <= match.start():
                            index += 1
                        if match.start() < covered_end or (
                            index < len(ranges) and ranges[index][0] <= match.start() < ranges[index][1]
                        ):
                            continue
                        try:
                            span = password_value_span(text, match.end())
                        except ValueError:
                            raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400) from None
                        if span is not None:
                            add(span[0], span[1], "S006", matcher)
                            covered_end = span[1]
                    continue
                if matcher["scanner"] not in ("bearer_context", "basic_context"):
                    continue
                for match in matcher["pattern"].finditer(text):
                    start, end = match.span("value")
                    # Leave a sentence-ending period outside the credential,
                    # consistently with the fixed-format candidate scanner.
                    end = start + len(text[start:end].rstrip("."))
                    if end > start:
                        if matcher["scanner"] == "basic_context" and not basic_payload_ok(text[start:end]):
                            raise SensitiveError("SENSITIVE_UNSUPPORTED_CREDENTIAL", 400)
                        if matcher["scanner"] == "basic_context" and text[end : end + 1] in (" ", "\t"):
                            tail = text[end:].splitlines()[0]
                            if tail.strip(" \t,;，。；.!！？?)）]}\"'"):
                                raise SensitiveError("SENSITIVE_UNSUPPORTED_CREDENTIAL", 400)
                        add(start, end, "S006", matcher)
                        supported_secret |= match.start() == 0 and end == len(text)
        fixed = {rid: tuple(m for m in snapshot.compiled[rid] if m.get("fullmatch_pattern")) for rid in enabled}
        for match in snapshot.token_start.finditer(text):
            # A prose sentence can end in a dot. Do not strip letters, digits,
            # underscores or other token characters to manufacture a valid prefix.
            value = match.group().rstrip(".")
            token_end = match.start() + len(value)
            for rid, matchers in fixed.items():
                for matcher in matchers:
                    if matcher["fullmatch_pattern"].fullmatch(value):
                        if matcher["validator"] == "github_app_token" and not github_app_token_check(value):
                            raise SensitiveError("SENSITIVE_UNSUPPORTED_CREDENTIAL", 400)
                        add(match.start(), token_end, rid, matcher)
                        supported_secret |= match.start() == 0 and token_end == len(text)
                        break  # Only internal alternatives short-circuit; other rules still run.
        if "S001" in enabled:
            for match in snapshot.compiled["S001"][0]["pattern"].finditer(text):
                if id_ok(match.group(), date.today()):
                    add(match.start(), match.end(), "S001")
        for rid in ("S007", "S008"):
            if rid not in enabled:
                continue
            matcher = snapshot.compiled[rid][0]
            pattern = matcher.get("field_pattern")
            if field_name is not None and pattern and pattern.fullmatch(field_name.strip().casefold()):
                if allow_redacted and number_marker_end(
                    text,
                    0,
                    rid,
                    bank_pattern=self._bank_marker_pattern,
                    identity_pattern=self._identity_marker_pattern,
                    whole=True,
                ):
                    continue
                a, b = self._validate_number(text, 0, len(text), rid)
                add(a, b, rid)
            else:
                labels = [(matcher["label_pattern"], None)]
                if rid == "S007" and matcher.get("issuer_label_pattern"):
                    labels.append((matcher["issuer_label_pattern"], matcher["issuer_value_pattern"]))
                if rid == "S007" and matcher.get("generic_label_pattern"):
                    labels.append((matcher["generic_label_pattern"], matcher["generic_value_pattern"]))
                for label_pattern, candidate_pattern in labels:
                    for match in label_pattern.finditer(text):
                        if allow_redacted and number_marker_end(
                            text,
                            match.end(),
                            rid,
                            bank_pattern=self._bank_marker_pattern,
                            identity_pattern=self._identity_marker_pattern,
                        ):
                            continue
                        # Issuer names and generic account labels also introduce
                        # short codes or prose. Only long numeric candidates (or forged
                        # bank markers that must fail validation) enter this path.
                        if candidate_pattern and not candidate_pattern.match(text, match.end()):
                            continue
                        # Only complete, explicit format descriptions are excluded.
                        # Structured number fields and suspected numeric values still
                        # require full boundary validation, including trailing years.
                        if matcher["explanation_pattern"].match(text, match.end()):
                            continue
                        a, b = self._number_value(text, match.end(), rid)
                        a, b = self._validate_number(text, a, b, rid)
                        add(a, b, rid)
        if (
            field_name
            and (
                field_name_matches(PASSWORD_FIELD_PATTERN, field_name)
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
            winner = min(
                group["edits"],
                key=lambda e: (not e.get("force_full", False), PRIORITY.get(e["rid"], 1), -(e["end"] - e["start"])),
            )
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

    def prepare_fields(self, fields, snapshot, *, allow_redacted=False):
        # Capture once: a reload during filtering must not change this request's limit.
        input_max_bytes = self.input_max_bytes
        deadline = self.clock() + 5.0
        if len(canonical(fields).encode()) > input_max_bytes:
            raise SensitiveError("SENSITIVE_INPUT_TOO_LARGE", 413)
        sections, spans, counts = [], [], {}
        offset = 0

        def leaf(value, key=None):
            nonlocal offset
            if self.clock() > deadline:
                raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
            edits = self.scan(value, snapshot, field_name=key, deadline=deadline, allow_redacted=allow_redacted)
            safe, local = self.render(value, edits)
            if sections:
                offset += 2
            for span in local:
                spans.append({**span, "start": span["start"] + offset, "end": span["end"] + offset})
            for edit in edits:
                counts[edit["rid"]] = counts.get(edit["rid"], 0) + 1
            sections.append(safe)
            offset += len(safe)
            return safe

        def walk(value, key=None, depth=0):
            if depth > 64:
                raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
            number_rule = next(
                (
                    rid
                    for rid in ("S007", "S008")
                    if key is not None
                    and rid in {r["rule_id"] for r in snapshot.enabled}
                    and field_name_matches(snapshot.compiled[rid][0]["field_pattern"].pattern, key)
                ),
                None,
            )
            if number_rule:
                if type(value) not in (str, int):
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
                return leaf(str(value), key)
            secret_rule = next(
                (
                    rid
                    for rid, pattern in (("S003", PASSWORD_FIELD_PATTERN), ("S006", API_CREDENTIAL_FIELD_PATTERN))
                    if key and rid in snapshot.compiled and field_name_matches(pattern, key)
                ),
                None,
            )
            if secret_rule:
                if type(value) in (int, float) and any(r["rule_id"] == secret_rule for r in snapshot.enabled):
                    try:
                        return leaf(canonical(value), key)
                    except ValueError:
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400) from None
                if value not in (None, "") and not isinstance(value, str):
                    raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
            if isinstance(value, str):
                return leaf(value, key)
            if isinstance(value, dict):
                output = {}
                for name in sorted(value):
                    if not isinstance(name, str) or self.scan(name, snapshot, allow_redacted=allow_redacted):
                        raise SensitiveError("SENSITIVE_UNSUPPORTED_FIELD", 400)
                    output[name] = walk(value[name], name, depth + 1)
                return output
            if isinstance(value, list):
                return [walk(v, None, depth + 1) for v in value]
            return value

        result = {}
        for name, value in fields.items():
            if name == "messages":
                result[name] = [{**m, "content": leaf(m["content"])} for m in value]
            else:
                result[name] = walk(value)
        context = "\n\n".join(sections)
        if self.clock() > deadline:
            raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
        if max(len(canonical(result).encode()), len(context.encode())) > input_max_bytes:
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
