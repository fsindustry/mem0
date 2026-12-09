"""Offline format validators. No network calls or credential verification."""

import base64
import binascii
import json
import re
from datetime import date
from urllib.parse import unquote, urlsplit

from .redacted import PASSWORD_MARKER

# Only used after an explicit phone label/field establishes the protective scope.
# Keep recognized groups instead of joining arbitrary digits: 11 digits + a
# number, or 8 digits + a year, must not become an invented 12-digit phone.
SUSPECTED_PHONE_12 = re.compile(
    r"(?:(?:\+86|0086)[ \t-]?)?"
    r"(?:[0-9]{12}"
    r"|[0-9]{3}(?:[ \t]+|-)[0-9]{4}(?:[ \t]+|-)[0-9]{5}"
    r"|[0-9]{3}(?:[ \t]+|-)[0-9]{5}(?:[ \t]+|-)[0-9]{4}"
    r"|[0-9]{4}(?:[ \t]+|-)[0-9]{4}(?:[ \t]+|-)[0-9]{4})"
)


def bank_value_span(text, start, end, *, check_luhn=True):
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
    if check_luhn and not luhn_ok(digits):
        raise ValueError("SENSITIVE_AMBIGUOUS_BANK_VALUE")
    return start, end


def basic_payload_ok(value):
    """Bounded local encoding check; never authenticate or log decoded bytes."""
    if not value or len(value) > 16384:
        return False
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return False
    return b":" in decoded and base64.b64encode(decoded).decode("ascii") == value


API_CREDENTIAL_FIELD_PATTERN = r"\A(?:authorization|api_key|apikey|api-key|api_secret_key|api_secret|api_token|access_token|accesstoken|access-token|auth_token|authtoken|refresh_token|oauth_token|id_token|session_token|session_secret|session_key|authkey|client_secret|clientsecret|client-secret|consumer_secret|consumersecret|access_token_secret|secret_token|bot_access_token|slack_bot_token|slack_api_token|slack_token|slack_secret_token|heroku_api_key|pt_token|jekyll_github_token|homebrew_github_api_token|接口密钥|访问令牌|刷新令牌|会话令牌|客户端秘密|token)\Z"
PASSWORD_FIELD_PATTERN = r"\A(?:password|passwd|pwd|dbpasswd|db_password|database_password|login_password|irc_pass|密码|口令|登录密码|数据库密码)\Z"


def field_name_matches(pattern, key):
    # 仅用于别名匹配，不改写输入对象的 key。
    return re.fullmatch(pattern, key.strip().casefold()) is not None


PASSWORD_COUNTED_SUFFIX = re.compile(
    r"这(?P<count>[1-9][0-9]?|[一二两三四五六七八九]|[二三四五六七八九]?十[一二三四五六七八九]?)个(?:字符|字)"
)
# Only ASCII spaces/tabs are field separators. Anchor a whitespace run at its
# start so a long run without a following field cannot cause quadratic rescans.
PASSWORD_VALUE_SEPARATOR = re.compile(r"[\r\n]|[;；][ \t]*(?=[^\W\d_])|(?<![ \t])[ \t]+(?=[^\W\d_])")


def _following_password_field(text, start, patterns):
    while start < len(text) and text[start] in " \t":
        start += 1
    for pattern in patterns:
        match = pattern.match(text, start)
        if match and match.end() < len(text) and text[match.end()] not in "\r\n;；":
            return True
    return False


def _counted_password_suffix(text, start, end, *, allow_redacted):
    """A bounded literal-count suffix, not a general Chinese prose delimiter."""
    suffix = PASSWORD_COUNTED_SUFFIX.match(text, end + 1)
    if suffix is None:
        return False
    if suffix.end() < len(text) and not (
        text[suffix.end()].isspace() or text[suffix.end()] in ",;，。；、!?！？:：()（）)]}】"
    ):
        return False
    value = text[start + 1 : end]
    if allow_redacted and value == PASSWORD_MARKER:
        # The original value's count was checked before admission. Renderer
        # output has a different length; only this exact internal marker qualifies.
        return True
    if "\\" in value:
        # The surrounding prose does not identify an escape language. Do not
        # guess whether \n, Unicode escapes, etc. represent one or several chars.
        return False
    token = suffix.group("count")
    if token.isascii():
        count = int(token)
    else:
        digits = dict(zip("一二三四五六七八九", range(1, 10)))
        digits["两"] = 2
        if "十" in token:
            tens, units = token.split("十")
            count = digits.get(tens, 1) * 10 + digits.get(units, 0)
        else:
            count = digits[token]
    return len(value) == count


def password_value_span(text, start, *, allow_counted_suffix=False, allow_redacted=False, following_fields=()):
    """Parse a labeled value without accepting a partial quoted password.

    Quoted values use explicit escape-aware boundaries. An unquoted value
    conservatively occupies the rest of its line, including spaces/punctuation.
    S003 may supply compiled field labels to end an unquoted value at a
    semicolon or ASCII whitespace followed by another explicit field. Other
    callers keep line scope; non-ASCII whitespace is not a field separator.
    S003 may opt into verified Chinese count suffixes; shared credential callers
    retain the strict default. Exact renderer markers are trusted only internally.
    Returns (value_start, value_end, consumed_end), or None for an empty value.
    """
    if start >= len(text):
        return None
    quotes = {'"': '"', "'": "'", "“": "”", "‘": "’"}
    closing = quotes.get(text[start])
    if closing is None:
        if following_fields:
            end = len(text)
            # Visit delimiters once; never search the whole tail for each label.
            for separator in PASSWORD_VALUE_SEPARATOR.finditer(text, start):
                if separator.group() in "\r\n" or _following_password_field(text, separator.end(), following_fields):
                    end = separator.start()
                    break
        else:
            end = start
            while end < len(text) and text[end] not in "\r\n":
                end += 1
        value_end = end
        while value_end > start and text[value_end - 1] in " \t":
            value_end -= 1
        return (start, value_end, end) if value_end > start else None
    pos = start + 1
    while pos < len(text):
        if text[pos] == "\\":
            pos += 2
            continue
        if text[pos] == closing:
            if (
                closing
                in (
                    '"',
                    "'",
                )
                and pos + 1 < len(text)
                and not (text[pos + 1].isspace() or text[pos + 1] in ",;，。；、!?！？:：)]}）】")
            ):
                if not (
                    allow_counted_suffix and _counted_password_suffix(text, start, pos, allow_redacted=allow_redacted)
                ):
                    raise ValueError("unsupported password boundary")
            return (start + 1, pos, pos + 1) if pos > start + 1 else None
        pos += 1
    raise ValueError("unterminated password value")


PASSWORD_UI_PREFIX = re.compile(r"[ \t]*(?:登录页面文案|界面提示|页面提示)[：:][ \t]*\{?[ \t]*[\"']?")
PASSWORD_UI_LABEL = re.compile(r"(?i)(?:password|passwd|密码|口令)[\"']?[ \t]*[:：][ \t]*[\"'“‘]?")
PASSWORD_UI_TAIL = re.compile(r"[\"'”’]?[ \t]*\}?[ \t]*[。.!！]?[ \t]*")
PASSWORD_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
PASSWORD_ASSIGNMENT = re.compile(
    r"(?i)[ \t]*(?:export[ \t]+)?(?:password|passwd|pwd|dbpasswd|db_password|database_password|login_password|irc_pass)[ \t]*=[ \t]*\$\{[A-Za-z_][A-Za-z0-9_]*\}[ \t]*"
)


def password_is_explanation(text, head_start, value_start, value_end, *, line_start):
    """Only exclude narrow, explicit UI copy and a supported bare reference syntax.

    No template evaluation, default-value expansion, arbitrary prose inference,
    or 'example/test' exemption. Other candidates are conservatively protected.
    """
    value = text[value_start:value_end]
    if value in ("请输入密码", "请填写密码", "请输入口令", "请填写口令") and PASSWORD_UI_PREFIX.fullmatch(
        text, line_start, head_start
    ):
        # An explicit statement that the prompt itself is the password overrides
        # this exclusion: only a field/label assignment is allowed here.
        ends = [pos for pos in (text.find("\n", value_end), text.find("\r", value_end)) if pos >= 0]
        line_end = min(ends) if ends else len(text)
        return (
            PASSWORD_UI_LABEL.fullmatch(text, head_start, value_start) is not None
            and PASSWORD_UI_TAIL.fullmatch(text, value_end, line_end) is not None
        )
    # Recognize ONLY a whole-line bare key=${NAME} assignment. Single quoted
    # shell values, JSON values, defaults, and unknown template syntaxes are not
    # exempted. This parser does not execute or resolve the reference.
    if PASSWORD_REFERENCE.fullmatch(value) is None or (value_start and text[value_start - 1] in "\"'“‘"):
        return False
    line_end = value_end
    # A whole-line reference can have only trailing whitespace. Do not rescan
    # the rest of a multi-field line for every reference-shaped value.
    while line_end < len(text) and text[line_end] in " \t":
        line_end += 1
    if line_end < len(text) and text[line_end] not in "\r\n":
        return False
    return PASSWORD_ASSIGNMENT.fullmatch(text, line_start, line_end) is not None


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
