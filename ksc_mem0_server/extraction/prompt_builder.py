"""
KSC Mem0 Extensions — prompt builders for two-step extraction.

Generates user-side prompts for:
  - Episode extraction  (pairs with EPISODE_EXTRACTION_PROMPT)
  - EventLog extraction (pairs with EVENTLOG_EXTRACTION_PROMPT)
"""

import json
from datetime import datetime, timezone


PAST_MESSAGE_TRUNCATION_LIMIT = 300


def _truncate_content(text, limit=PAST_MESSAGE_TRUNCATION_LIMIT):
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def _format_conversation_history(messages):
    if not messages:
        return ""
    result = ""
    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("message") or msg.get("content", "")
        if role and content:
            result += f"{role}: {_truncate_content(content)}\n"
    return result


def _serialize_memories(memories):
    return json.dumps(memories or [], ensure_ascii=False)


def _format_new_messages(new_messages):
    return json.dumps([] if new_messages is None else new_messages, ensure_ascii=False)


def _resolve_dates(current_date=None, observation_date=None):
    """Resolve current/observation date strings, defaulting to now (second-precision, no tz suffix).

    默认值使用 ``YYYY-MM-DD HH:MM:SS``；调用方传入的字符串原样透传。
    默认取系统本地时区当前时间（``astimezone()`` 无参，与共享空间 ``_fmt`` 同口径，
    由容器 ``TZ`` 决定），与 prompts 中相对时间解析口径一致——LLM 据此解析
    "yesterday/last week" 等相对时间，需与用户本地日期对齐。
    """
    if current_date is None:
        current_date = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    if observation_date is None:
        observation_date = current_date
    return current_date, observation_date


def _build_user_prompt(sections, *, custom_instructions=None, use_input_language=False):
    if custom_instructions:
        sections.append(f"## custom_instructions\n{custom_instructions}")

    if use_input_language:
        sections.append(
            "## 输出语言\n"
            "根据上方“新消息”中 user 发言的主导语言书写 text/title——英文输入则英文输出，中文输入则中文输出。\n"
            "绝不可因本提示词的语言而切换输出语言。JSON 字段名、枚举值、ISO 时间戳保持英文。\n"
            "例：英文用户 → \"User (Melanie) ran a charity race for mental health\"；中文用户 → \"用户（Melanie）参加了一场心理健康慈善跑\""
        )

    sections.append("# Output:")
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Episode Builder (Step 1: Conversation → Narrative)
# ---------------------------------------------------------------------------

def generate_episode_extraction_prompt(
    new_messages=None,
    *,
    last_k_messages=None,
    observation_date=None,
    current_date=None,
    custom_instructions=None,
    use_input_language=False,
    session_summary="",
):
    """Build the user prompt for Episode (narrative) extraction.

    Pairs with EPISODE_EXTRACTION_PROMPT system prompt.

    session_summary: 本会话至今的归纳性摘要（full_text 分组格式，来自 summary collection
    的 default 策略）。非空时作为 ## Session Summary section 注入，让事实提取具备会话级
    连贯性（知悉已讨论主题，减少重复提取/遗漏关联）。空串（首次会话或尚未生成摘要）时不加
    该 section，prompt 保持原样。
    """
    current_date, observation_date = _resolve_dates(current_date, observation_date)

    sections = []
    sections.append(f"## New Messages\n{_format_new_messages(new_messages)}")
    history = json.dumps(_format_conversation_history(last_k_messages), ensure_ascii=False)
    sections.append(f"## Last k Messages\n{history}")
    if session_summary:
        sections.append(f"## Session Summary\n{json.dumps(session_summary, ensure_ascii=False)}")
    sections.append(f"## Observation Date\n{observation_date}")
    sections.append(f"## Current Date\n{current_date}")

    return _build_user_prompt(
        sections,
        custom_instructions=custom_instructions,
        use_input_language=use_input_language,
    )


# ---------------------------------------------------------------------------
# EventLog Builder (Step 2: Narrative → Atomic Facts)
# ---------------------------------------------------------------------------

def generate_eventlog_extraction_prompt(
    episode_content=None,
    episode_id=None,
    existing_memories=None,
    *,
    observation_date=None,
    current_date=None,
    custom_instructions=None,
    use_input_language=False,
):
    """Build the user prompt for EventLog (atomic fact) extraction.

    Pairs with EVENTLOG_EXTRACTION_PROMPT system prompt.
    """
    current_date, observation_date = _resolve_dates(current_date, observation_date)

    sections = []
    sections.append(f"## Episode Content\n{json.dumps(episode_content or '', ensure_ascii=False)}")
    sections.append(f"## Episode ID\n{episode_id or ''}")
    sections.append(f"## Existing Memories\n{_serialize_memories(existing_memories)}")
    sections.append(f"## Observation Date\n{observation_date}")
    sections.append(f"## Current Date\n{current_date}")

    return _build_user_prompt(
        sections,
        custom_instructions=custom_instructions,
        use_input_language=use_input_language,
    )
