"""Offline format validators. No network calls or credential verification."""

import base64
import binascii
import json
import re
from datetime import date
from urllib.parse import unquote, urlsplit


def bank_value_span(text, start, end):
    """输入是 scanner 已确定的一次完整值边界，不是全正文候选搜索。"""
    original = text[start:end]
    value = original.strip(" \t")
    start += len(original) - len(original.lstrip(" \t"))
    end = start + len(value)
    if not value:
        raise ValueError("SENSITIVE_AMBIGUOUS_BANK_VALUE")
    if re.fullmatch(r"[0-9]{13,19}", value):
        digits = value
    else:
        # 分组必须明确，不能把“连续卡号 + 空格 + 年份”拼成新卡号。
        if not re.fullmatch(r"[0-9]+(?:(?:[ \t]+|-)[0-9]+)+", value):
            raise ValueError("SENSITIVE_AMBIGUOUS_BANK_VALUE")
        groups = re.split(r"[ \t]+|-", value)
        lengths = tuple(map(len, groups))
        regular = 4 <= len(groups) <= 5 and all(n == 4 for n in lengths[:-1]) and 1 <= lengths[-1] <= 4
        digits = "".join(groups)
        if (not regular and lengths != (4, 6, 5)) or not 13 <= len(digits) <= 19:
            raise ValueError("SENSITIVE_AMBIGUOUS_BANK_VALUE")
    if not luhn_ok(digits):
        raise ValueError("SENSITIVE_AMBIGUOUS_BANK_VALUE")
    return start, end


API_CREDENTIAL_FIELD_PATTERN = r"\A(?:api_key|apikey|api-key|api_secret_key|api_secret|api_token|access_token|accesstoken|access-token|auth_token|authtoken|refresh_token|oauth_token|id_token|session_token|session_secret|session_key|authkey|client_secret|clientsecret|client-secret|consumer_secret|consumersecret|access_token_secret|secret_token|bot_access_token|slack_bot_token|slack_api_token|slack_token|slack_secret_token|heroku_api_key|pt_token|jekyll_github_token|homebrew_github_api_token|接口密钥|访问令牌|刷新令牌|会话令牌|客户端秘密|token)\Z"
PHONE_LABELS = ("手机号码", "联系电话", "注册手机", "手机号")
BANK_LABELS = ("银行卡号", "支付卡号", "工资卡号", "银行卡")


def field_name_matches(pattern, key):
    # 仅用于别名匹配，不改写输入对象的 key。
    return re.fullmatch(pattern, key.strip().casefold()) is not None


def id_ok(value: str, today: date) -> bool:
    if re.fullmatch(r"[1-9][0-9]{16}[0-9Xx]", value) is None:
        return False
    try:
        born = date(int(value[6:10]), int(value[10:12]), int(value[12:14]))
    except ValueError:
        return False
    if born > today:
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    expected = "10X98765432"[sum(int(x) * w for x, w in zip(value[:17], weights)) % 11]
    return value[-1].upper() == expected


def luhn_ok(digits: str) -> bool:
    if re.fullmatch(r"[0-9]{13,19}", digits) is None:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def db_uri_password_spans(value: str) -> list[tuple[int, int]]:
    """Already extracted full URI, supported schemes only; no network or execution.
    Covers userinfo and repeated query password/pwd parameters.
    Not a complete JDBC/Oracle/ODBC/libpq grammar."""
    stripped = value[5:] if value.lower().startswith("jdbc:") else value
    offset = 5 if value.lower().startswith("jdbc:") else 0
    if any(ch.isspace() or ord(ch) < 32 or ch in '\\"<>' for ch in stripped):
        raise ValueError("unsupported URI character")
    if re.search(r"%(?![0-9A-Fa-f]{2})", stripped):
        raise ValueError("invalid percent encoding")
    p = urlsplit(stripped)
    if "#" in stripped:
        raise ValueError("unsupported URI fragment or unencoded password delimiter")
    if not p.netloc:
        raise ValueError("missing authority")
    try:
        if "," in p.netloc:
            raise ValueError("multi-host URI needs driver adapter")
        _ = p.port
    except ValueError as exc:
        raise ValueError("unsupported or ambiguous authority") from exc
    if p.scheme.lower() not in {
        "postgresql",
        "postgres",
        "mysql",
        "mariadb",
        "mongodb",
        "mongodb+srv",
        "mssql",
        "sqlserver",
    }:
        raise ValueError("unsupported URI grammar")
    if not stripped.lower().startswith(p.scheme.lower() + "://"):
        raise ValueError("not a full URI")
    start = offset + len(p.scheme) + 3
    end = start + len(p.netloc)
    spans = []
    if "@" in p.netloc:
        if p.netloc.count("@") != 1:
            raise ValueError("ambiguous userinfo")
        userinfo = p.netloc.rsplit("@", 1)[0]
        if ":" in userinfo:
            delim = userinfo.index(":")
            if delim + 1 < len(userinfo):
                spans.append((start + delim + 1, start + len(userinfo)))
    q = value.find("?", end)
    if q >= 0:
        frag = value.find("#", q)
        stop = len(value) if frag < 0 else frag
        cursor = q + 1
        for item in value[q + 1 : stop].split("&"):
            if "=" in item:
                name, raw = item.split("=", 1)
                if unquote(name).lower() in {"password", "pwd"} and raw != "":
                    spans.append((cursor + len(name) + 1, cursor + len(item)))
            cursor += len(item) + 1
    return spans


def jdbc_sqlserver_password_spans(value: str) -> list[tuple[int, int]]:
    """Offline reference for semicolon properties with {...} quoting / }} escaping.
    Input is one full already-extracted Microsoft SQL Server JDBC connection string."""
    prefix = "jdbc:sqlserver://"
    if not value.lower().startswith(prefix):
        raise ValueError("not supported JDBC sqlserver syntax")
    first = value.find(";", len(prefix))
    if first < 0:
        return []
    spans = []
    i = first + 1
    n = len(value)
    while i < n:
        if value[i] == ";":
            i += 1
            continue
        kstart = i
        while i < n and value[i] not in "=;":
            i += 1
        if i == n or value[i] != "=":
            raise ValueError("invalid property")
        name = value[kstart:i].strip().lower()
        i += 1
        start = i
        if i < n and value[i] == "{":
            i += 1
            closed = False
            while i < n:
                if value[i] == "}":
                    if i + 1 < n and value[i + 1] == "}":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("unterminated brace")
            while i < n and value[i] in " \t":
                i += 1
            if i < n and value[i] != ";":
                raise ValueError("invalid suffix")
        else:
            while i < n and value[i] != ";":
                i += 1
        end = i
        raw = value[start:end]
        empty = raw == "" or (raw.startswith("{") and raw.rstrip(" \t") == "{}")
        if name in {"password", "pwd"} and not empty:
            spans.append((start, end))
        if i < n:
            i += 1
    return spans


LEGACY_GHS_PATTERN = re.compile(r"ghs_[A-Za-z0-9]{36}")
JWT_GHS_PATTERN = re.compile(
    r"ghs_(?P<app_id>[0-9]+)_"
    r"(?P<header>[A-Za-z0-9_-]+)\."
    r"(?P<payload>[A-Za-z0-9_-]+)\."
    r"(?P<signature>[A-Za-z0-9_-]+)"
)


def github_app_token_check(value: str) -> bool:
    """只返回确定的结构校验结果；调用者按下表区分未匹配与结构拒绝。"""
    if LEGACY_GHS_PATTERN.fullmatch(value):
        return True
    match = JWT_GHS_PATTERN.fullmatch(value)
    if match is None:
        return False

    def reject_non_json_constant(_value):
        raise ValueError("non-JSON numeric constant")

    for name in ("header", "payload"):
        segment = match.group(name)  # APPID 不参与 Base64url 解码
        padded = segment + "=" * (-len(segment) % 4)
        try:
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
            obj = json.loads(decoded.decode("utf-8"), parse_constant=reject_non_json_constant)
        except (ValueError, binascii.Error):
            return False
        if not isinstance(obj, dict):
            return False
    # fullmatch 已要求签名段非空且仅含 Base64url 字符；不代表签名已验证。
    return True
