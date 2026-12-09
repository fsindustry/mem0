"""Recognize closed renderer outputs for snapshot validation only."""

import re

DB_PASSWORD_MARKER = "<已脱敏_数据库密码>"
PASSWORD_MARKER = "<已脱敏_密码口令>"
CREDENTIAL_MARKER = "<已脱敏_API凭据>"
CREDENTIAL_FIELD_MARKER = re.compile(r"(?:(?i:Bearer|Basic)[ \t]+)?" + re.escape(CREDENTIAL_MARKER))
PHONE_MARKER = re.compile(r"<手机号_1[3-9][0-9]\*{4}[0-9]{4}(?:_#[A-Za-z0-9_-]{1,32}:[0-9a-f]{16})?>")
# Extraction models may retain the phone mask while omitting its typed wrapper.
# This grammar is used only by internal snapshot validation, never HTTP ingress.
PHONE_DISPLAY_MASK = re.compile(r"1[3-9][0-9]\*{4}[0-9]{4}")
NUMBER_MARKERS = {"S007": ("<已脱敏_银行卡>", "<已脱敏_身份证>", "<已脱敏>"), "S008": ("<已脱敏_手机号>", "<已脱敏>")}
NUMBER_SUFFIX = re.compile(r"(?:[ \t]+|[,，][ \t]*)[+0-9]")


def bank_marker_pattern(banks):
    names = sorted(set(banks.values()) | {"未知银行"}, key=len, reverse=True)
    return re.compile(r"<银行卡_(?:" + "|".join(map(re.escape, names)) + r")_[0-9]{6}\*{6}[0-9]{4}>")


def identity_marker_pattern(districts):
    names = sorted(set(districts.values()) | {"未知地区"}, key=len, reverse=True)
    return re.compile(
        r"<身份证_地区:(?:" + "|".join(map(re.escape, names)) + r")_出生:[0-9]{4}年_性别:[男女]_尾号[0-9]{3}[0-9Xx]>"
    )


def number_marker_end(text, start, rule_id, *, bank_pattern=None, identity_pattern=None, whole=False):
    """Accept only a complete typed marker; reject suffixes hiding another value."""
    while start < len(text) and text[start] in " \t":
        start += 1
    quote = text[start] if not whole and start < len(text) and text[start] in "\"'" else None
    if quote:
        start += 1
    end = None
    for value in NUMBER_MARKERS[rule_id]:
        if text.startswith(value, start):
            end = start + len(value)
            break
    # S001 wins when an ID also passes S007's Luhn check on the same span.
    patterns = (PHONE_MARKER, PHONE_DISPLAY_MASK) if rule_id == "S008" else (bank_pattern, identity_pattern)
    for pattern in patterns:
        if end is None and pattern is not None:
            match = pattern.match(text, start)
            if match:
                end = match.end()
    if end is None:
        return None
    if whole:
        return end if not text[end:].strip(" \t") else None
    if quote:
        if end >= len(text) or text[end] != quote:
            return None
        end += 1
    if end < len(text) and text[end].isascii() and (text[end].isalnum() or text[end] in "+-_"):
        return None
    # A closing quote delimits the value, as it does in the raw number parser.
    # Unquoted compound values remain ambiguous; adjoining characters still fail.
    if not quote and NUMBER_SUFFIX.match(text, end):
        return None
    return end


def connection_validation_view(value):
    """Preserve character offsets while replacing only the exact DB mask token.

    The caller must verify every replacement lies inside a parsed password span.
    Unknown angle-bracket text remains untouched and fails ordinary URI checks.
    """
    spans = [(m.start(), m.end()) for m in re.finditer(re.escape(DB_PASSWORD_MARKER), value)]
    return value.replace(DB_PASSWORD_MARKER, "x" * len(DB_PASSWORD_MARKER)), spans
