"""Authenticated management endpoints; responses contain no raw input or SQL errors."""

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from ksc_mem0_server.auth import get_runtime as require_product_auth
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from . import SOURCES
from .errors import CommitUnknown, SensitiveConfigCommitUnknown, SensitiveError
from .record_rules import public_record
from .rules import fingerprint, rules_revision, validate_rows
from .sanitizer import truncate

router = APIRouter(prefix="/v1/sensitive", tags=["Sensitive"])

MEMORY_STATUS_LABELS = {"available": "正常", "missing": "已删除", "unavailable": "异常"}
MEMORY_TYPE_LABELS = {
    "episode": "富文本",
    "fact": "原子事实",
    "raw": "原始记忆",
    "profile": "用户画像",
    "summary": "会话摘要",
    "memscene": "场景记忆",
    "feedback": "场景反馈",
    "shared": "共享记忆",
    "shared_rule": "共享规则",
}

RECORD_TIME_FORMAT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?)?"
)
RECORD_TIME_DESCRIPTION = (
    "格式 YYYY-MM-DD HH:mm:ss(也可用T分隔);无时区按UTC,可带Z或±HH:MM时区;兼容仅日期YYYY-MM-DD。"
)


def record_time_boundary(value, *, end=False):
    if value is None:
        return None
    if RECORD_TIME_FORMAT.fullmatch(value) is None:
        raise ValueError()
    date_only = len(value) == 10
    parsed = (
        datetime.combine(date.fromisoformat(value), datetime.min.time())
        if date_only
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    # PG 存储 naive UTC TIMESTAMP(3)。不用主机本地时区。
    parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    # 保留 inclusive 日期并包含整个指定的最后一秒(含小数记录),用 DAO 的 exclusive 上界实现。
    if end:
        parsed += timedelta(days=1) if date_only else timedelta(seconds=1)
    return parsed


class SwitchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: StrictInt


class RuleUpdate(SwitchRequest):
    rule_id: str = Field(description="父规则 ID(S004/S006 等);内部子匹配项不单独启停。")


async def invoke(function, *args, **kwargs):
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except CommitUnknown:
        raise HTTPException(
            503,
            {
                "code": "SENSITIVE_RULE_COMMIT_UNCERTAIN",
                "outcome": "unknown",
                "message": "Rule commit outcome unknown; reload to verify",
            },
        ) from None
    except SensitiveConfigCommitUnknown:
        raise HTTPException(
            503,
            {
                "code": "SENSITIVE_CONFIG_COMMIT_UNCERTAIN",
                "outcome": "unknown",
                "message": "Configuration commit outcome unknown; reload to verify",
            },
        ) from None
    except SensitiveError as error:
        raise HTTPException(error.status, error.code) from None
    except Exception:
        raise HTTPException(503, "Sensitive service unavailable") from None


def runtime(product_runtime):
    """per-product SensitiveRuntime(来自 ProductRuntime.sensitive,替代全局 _RUNTIME 单例)。"""
    return product_runtime.sensitive


@router.get("/config/", summary="Get sensitive filter switch")
async def get_config(product_runtime=Depends(require_product_auth)):
    """Read the persisted product switch; effective_* describes this process's matching cache."""
    current = runtime(product_runtime)
    return {**(await invoke(current.config.read)), "ruleset_version": current.cache.ruleset_version}


@router.put("/config/", summary="Update sensitive filter switch")
async def update_config(body: SwitchRequest, product_runtime=Depends(require_product_auth)):
    """Commit the product switch before refreshing this process; other instances poll the DB."""
    current = runtime(product_runtime)
    return await invoke(current.config.update, body.status)


def list_rule_snapshot(product_runtime):
    current = runtime(product_runtime)
    # Both reads share a database transaction. Management responses must not
    # depend on this process's potentially older business-matching caches.
    with current.store.transaction() as cur:
        config_entry = current.settings.store.load(current.settings.defaults, cur)["SENSITIVE_FILTER_ENABLED"]
        config = current.config.from_entry(config_entry)
        rows = validate_rows(current.store.load_rules(cur))
    revision = rules_revision(rows)
    try:
        cached = current.cache.snapshot()
        cache = {
            **current.cache.describe(cached),
            "rules_revision": cached.rules_revision,
            "in_sync": cached.rules_revision == revision,
        }
    except SensitiveError:
        cache = {"in_sync": False, "last_reload_error": "SENSITIVE_POLICY_UNAVAILABLE"}
    return {
        "read_source": "database",
        "ruleset_version": current.cache.ruleset_version,
        "rules_revision": revision,
        "policy_version": fingerprint(
            {
                "status": config.status,
                "ruleset_version": current.cache.ruleset_version,
                "rules_revision": revision,
            }
        ),
        "runtime_id": config.runtime_id,
        "config_revision": config.config_revision,
        "cache": cache,
        "results": [
            {
                "rule_id": r["rule_id"],
                "parent_id": r["parent_id"],
                "name": r["name"],
                "type": r["group_level"],
                "status": r["status"],
                "kind": r["kind"],
                "executable": bool(r["executable"]),
                "coverage": r["coverage"],
                "description": r["description"],
            }
            for r in rows
            if not r["retired"]
        ],
    }


@router.get("/rules/", summary="List sensitive rules")
async def list_rules(product_runtime=Depends(require_product_auth)):
    """Read rules and switch from the DB; cache is diagnostic only, not the result source."""
    return await invoke(list_rule_snapshot, product_runtime)


@router.get("/rules/{rule_id}/", summary="Get a sensitive rule")
async def get_rule(rule_id: str, product_runtime=Depends(require_product_auth)):
    """Read one rule from the DB, including disabled rules; unknown IDs return 404."""
    result = await invoke(list_rule_snapshot, product_runtime)
    row = next((row for row in result.pop("results") if row["rule_id"] == rule_id), None)
    if row is None:
        raise HTTPException(404, "Sensitive rule not found")
    return {**result, "rule": row}


@router.put("/rules/", summary="Update sensitive rules status")
async def update_rules(body: list[RuleUpdate], product_runtime=Depends(require_product_auth)):
    return await invoke(runtime(product_runtime).cache.update, [r.model_dump() for r in body])


@router.post("/cache/reload/", summary="Reload sensitive rules cache")
async def reload_cache(product_runtime=Depends(require_product_auth)):
    current = runtime(product_runtime)
    await invoke(current.settings.reload)
    result = await invoke(current.cache.reload)
    return {
        **result,
        "runtime_id": current.config.snapshot().runtime_id,
        "config_revision": current.config.snapshot().config_revision,
    }


def enum_query(value, allowed):
    if value is None:
        return ()
    parts = value.split(",")
    if not parts or any(not p or p not in allowed for p in parts):
        raise SensitiveError("SENSITIVE_INVALID_QUERY", 400)
    return tuple(dict.fromkeys(parts))


def record_filters(start_date, end_date, status, source, rule_id):
    try:
        start = record_time_boundary(start_date)
        end = record_time_boundary(end_date, end=True)
        if start is not None and end is not None and start >= end:
            raise ValueError()
    except (ValueError, OverflowError):
        raise SensitiveError("SENSITIVE_INVALID_DATE", 400) from None
    rules = rule_id.split(",") if rule_id is not None else []
    if any(re.fullmatch(r"S[0-9]{3}", r) is None for r in rules):
        raise SensitiveError("SENSITIVE_INVALID_RULE_ID", 400)
    return {
        "start": start,
        "end": end,
        "statuses": enum_query(status, {"FILTERED", "DESENSITIZING", "ERROR"}),
        "sources": enum_query(source, SOURCES),
        "rules": tuple(dict.fromkeys(rules)),
    }


def format_record(record, *, detail=False, product_runtime=None):
    record = public_record(record)
    result = {
        k: v
        for k, v in record.items()
        if not k.startswith("_") and k not in ("product_id", "sanitized_context", "related_targets", "policy_rules")
    }
    if isinstance(result.get("created_at"), datetime):
        result["created_at"] = result["created_at"].replace(tzinfo=timezone.utc).isoformat()
    result["source_label"] = SOURCES.get(record["source"], record["source"])
    result["hit_rules"] = record.get("hit_rules") or []
    spans = record.get("hit_spans") or []
    context = record.get("sanitized_context")
    if detail:
        result["sanitized_context"] = context
        result["hit_spans"] = spans
        result["related_memories"] = []
        for target in record.get("related_targets") or []:
            memory_status = target_availability(target, record, product_runtime)
            preview = target.get("preview") if memory_status == "available" else None
            result["related_memories"].append(
                {
                    "memory_id": target["memory_id"],
                    "memory_type": target["memory_type"],
                    "memory_type_label": MEMORY_TYPE_LABELS.get(target["memory_type"], "未知类型"),
                    "memory_status": memory_status,
                    "memory_status_label": MEMORY_STATUS_LABELS[memory_status],
                    "memory_content": preview,
                    "memory_content_truncated": bool(target.get("preview_truncated")) if preview is not None else False,
                    "preview_status": "available" if preview is not None else "unavailable",
                }
            )
    else:
        summary, visible, shortened = truncate(context or "", spans, 1024)
        result.update(
            context_summary=summary if context is not None else None,
            hit_spans=visible,
            context_truncated=shortened or record.get("_context_truncated", False),
            related_memories_count=record.get("_target_count", len(record.get("related_targets") or [])),
        )
    return result


def target_availability(target, record, product_runtime):
    # Resolve existence only; never put live target text into the response.
    try:
        kind, identity = target["memory_type"], target["memory_id"]
        if kind in ("episode", "fact", "raw"):
            value, _ = product_runtime.facts._resolve_store(identity)
        elif kind == "profile":
            value = product_runtime.profile_store.get(identity)
        elif kind == "summary":
            value = product_runtime.summary_store.get(identity)
        elif kind == "memscene":
            value = product_runtime.memscene_store.get(identity)
        elif kind == "shared":
            value = product_runtime.shared_vector_store.get(identity)
        elif kind == "shared_rule":
            value = product_runtime.shared_space_store.get_rule(record["scope_space_id"], identity)
        elif kind == "feedback":
            # This store deliberately hides read failures as [], so absence is unverifiable.
            values = product_runtime.digests_feedback_store.list(
                "user" if record.get("scope_user_id") else "agent",
                record.get("scope_user_id") or record.get("scope_agent_id"),
            )
            return "available" if any(r["feedback_id"] == identity for r in values) else "unavailable"
        else:
            return "unavailable"
        return "available" if value is not None else "missing"
    except Exception:
        return "unavailable"


@router.get("/records/", summary="List sensitive records")
async def list_records(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    start_date: Optional[str] = Query(None, description=RECORD_TIME_DESCRIPTION + "起点包含指定时刻。"),
    end_date: Optional[str] = Query(None, description=RECORD_TIME_DESCRIPTION + "终点包含整天或指定的完整一秒。"),
    status: Optional[str] = None,
    source: Optional[str] = None,
    rule_id: Optional[str] = Query(None, description="父规则 ID(S004/S006 等),逗号分隔多个。"),
    product_runtime=Depends(require_product_auth),
):
    def load():
        options = record_filters(start_date, end_date, status, source, rule_id)
        total, rows = runtime(product_runtime).store.list_records(page=page, page_size=page_size, **options)
        return {"total": total, "page": page, "page_size": page_size, "items": [format_record(r, product_runtime=product_runtime) for r in rows]}

    return await invoke(load)


@router.get("/records/{record_id}/", summary="Get a sensitive record")
async def get_record(record_id: str, product_runtime=Depends(require_product_auth)):
    def load():
        record = runtime(product_runtime).store.get_record(record_id)
        if record is None:
            raise SensitiveError("SENSITIVE_RECORD_NOT_FOUND", 404)
        return format_record(record, detail=True, product_runtime=product_runtime)

    return await invoke(load)
