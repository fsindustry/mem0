"""Search 请求入参处理。

三个检索端点共用本模块。主入口 ``prepare_search_query`` 按序组合若干 ``(query) -> query`` 的处理
stage；后续 feature 在此追加一个 stage + 一行组合即可，无需改端点调用点。首版只含
一个 stage：token 预算截断，避免超长 query 原样灌进 embedding API（计费 + 耗时，
profile/summary 路径还绕过了 SDK 的 trim 校验）。

token 估算采用 char_weighted 口径（CJK≈1、其他≈0.5、ASCII≈0.3）。为避免拉起重依赖链，
本模块自包含 ``_char_weight``（仅标准库），便于在最小依赖环境做纯逻辑单测。

token 上限按三级优先解析：``SEARCH_QUERY_MAX_TOKENS`` 显式配置 > 按
``EMBEDDER_MODEL`` 从模型上下文窗口映射表查 > 缺省 32768。每次调用现读 ``os.environ``，
热加载。
"""

import logging
import os
import unicodedata

logger = logging.getLogger(__name__)

_DEFAULT_MAX_QUERY_TOKENS = 32768

_EMBEDDER_CONTEXT_WINDOW = {
    "text-embedding-ada-002": 8191,
}

_EMBEDDER_CONTEXT_FAMILY = (
    ("qwen3-embedding", 32768),
    ("text-embedding-3", 8191),
)


def _resolve_context_window(model: str) -> int | None:
    if not model:
        return None
    name = model.strip().lower()
    if name in _EMBEDDER_CONTEXT_WINDOW:
        return _EMBEDDER_CONTEXT_WINDOW[name]
    for prefix, ctx in sorted(_EMBEDDER_CONTEXT_FAMILY, key=lambda kv: len(kv[0]), reverse=True):
        if name.startswith(prefix):
            return ctx
    return None


def _char_weight(text: str) -> float:
    if text.isascii():
        return 0.3
    if unicodedata.east_asian_width(text) in ("W", "F"):
        return 1.0
    return 0.5


def estimate_query_tokens(query: str) -> int:
    if not query:
        return 0
    return max(1, round(sum(_char_weight(ch) for ch in query)))


def _max_query_tokens() -> int:
    raw = os.environ.get("SEARCH_QUERY_MAX_TOKENS")
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning("SEARCH_QUERY_MAX_TOKENS 非法 (%r)，回退默认 %d", raw, _DEFAULT_MAX_QUERY_TOKENS)
            return _DEFAULT_MAX_QUERY_TOKENS
        if value > 0:
            return value
        logger.warning("SEARCH_QUERY_MAX_TOKENS 非正 (%d)，回退默认 %d", value, _DEFAULT_MAX_QUERY_TOKENS)
        return _DEFAULT_MAX_QUERY_TOKENS
    resolved = _resolve_context_window(os.environ.get("EMBEDDER_MODEL", ""))
    if resolved is not None:
        return resolved
    return _DEFAULT_MAX_QUERY_TOKENS


def truncate_query_tokens(query: str, max_tokens: int) -> str:
    if not query:
        return query
    budget = 0.0
    for i, ch in enumerate(query):
        budget += _char_weight(ch)
        if round(budget) > max_tokens:
            truncated = query[:i]
            logger.info("[search_query] query 超限截断 max_tokens=%d -> %d chars", max_tokens, len(truncated))
            return truncated
    return query


def prepare_search_query(query: str) -> str:
    """检索端点的统一入参处理入口。按序组合各 query 处理 stage。"""
    return truncate_query_tokens(query, _max_query_tokens())
