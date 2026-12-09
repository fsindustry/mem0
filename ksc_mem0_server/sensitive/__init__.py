"""Ingress filtering with durable product configuration and cached matching rules."""

import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from ksc_mem0_server.runtime_settings import ProductConfigCache, ProductConfigStore

from .errors import SensitiveError
from .observer import SensitiveObservation
from .rule_cache import SensitiveRuleCache
from .rules import fingerprint
from .runtime_config import SensitiveRuntimeConfig
from .sanitizer import DEFAULT_INPUT_MAX_BYTES, SensitiveSanitizer
from .store import SensitiveStore

logger = logging.getLogger(__name__)
_RUNTIME = None

SOURCES = {
    "v1": "上下文生成记忆",
    "v3": "上下文生成记忆(异步)",
    "update": "更新记忆",
    "scene_update": "修改场景内容",
    "feedback": "场景反馈",
    "shared_rule_add": "新增共享规则",
    "shared_rule_edit": "修改共享规则",
    "shared_update": "修改共享记忆",
    "digest_generate": "手动生成场景",
    "digest_trigger": "重跑场景",
    "strategy_create": "新增提取策略",
    "strategy_update": "修改提取策略",
    "strategy_test": "测试提取策略",
    "space_create": "创建共享空间",
    "space_rename": "修改共享空间名称",
    "space_strategy": "修改共享提取策略",
}


@dataclass(frozen=True)
class PreparedFields:
    fields: dict
    observer: object = None


class SensitiveRuntime:
    def __init__(
        self,
        store,
        *,
        enabled=False,
        interval=30,
        dictionaries=None,
        hmac_key=None,
        hmac_version="v1",
        config_store=None,
        config_interval=30,
        input_max_bytes=DEFAULT_INPUT_MAX_BYTES,
        input_max_bytes_provider=None,
    ):
        if type(enabled) is not bool:
            raise ValueError("Sensitive filter switch must be boolean")
        self.store = store
        self.settings = ProductConfigCache(
            config_store if config_store is not None else ProductConfigStore(store.pool, store.product_id),
            {"SENSITIVE_FILTER_ENABLED": enabled},
            interval=config_interval,
        )
        self.config = SensitiveRuntimeConfig(self.settings)
        self.cache = SensitiveRuleCache(store, interval=interval, dictionaries=dictionaries)
        self.sanitizer = SensitiveSanitizer(
            self.cache.dictionaries,
            hmac_key=hmac_key,
            hmac_version=hmac_version,
            product_id=store.product_id,
            input_max_bytes=input_max_bytes,
            input_max_bytes_provider=input_max_bytes_provider,
        )

    def initialize(self):
        self.store.initialize()
        self.settings.initialize()
        self.cache.reload()

    def view(self):
        for _ in range(3):
            config = self.config.snapshot()
            if not config.status:
                return config, None
            snapshot = self.cache.snapshot()
            if self.config.snapshot() is config:
                return config, snapshot
        raise SensitiveError()

    def prepare_fields(self, fields, *, source, scope=None):
        request_id = str(uuid.uuid4())
        scope = scope or {}
        common = {
            "record_id": str(uuid.uuid4()),
            "request_id": request_id,
            "source": source,
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None),
            **{f"scope_{k}": scope.get(k) for k in ("user_id", "agent_id", "run_id", "space_id")},
        }
        started = time.monotonic()
        try:
            if source not in SOURCES:
                raise SensitiveError("SENSITIVE_PROCESSING_FAILED")
            config, snapshot = self.view()
            if snapshot is None or not snapshot.enabled:
                return PreparedFields(fields)
            result = self.sanitizer.prepare_fields(fields, snapshot)
            if not result.total_hits:
                return PreparedFields(result.fields)
            policy = fingerprint(
                {
                    "status": config.status,
                    "ruleset_version": snapshot.ruleset_version,
                    "rules_revision": snapshot.rules_revision,
                }
            )
            record = {
                **common,
                "status": "FILTERED",
                "sanitized_context": result.context,
                "hit_spans": result.spans,
                "hit_rules": result.hits,
                "total_hits": result.total_hits,
                "policy_rules": [
                    {"rule_id": r["rule_id"], "definition_version": r["definition_version"]} for r in snapshot.enabled
                ],
                "runtime_id": config.runtime_id,
                "config_revision": config.config_revision,
                "ruleset_version": snapshot.ruleset_version,
                "rules_revision": snapshot.rules_revision,
                "policy_version": policy,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
            try:
                self.store.insert_record(record)
            except Exception:
                raise SensitiveError("SENSITIVE_RECORD_UNAVAILABLE") from None
            return PreparedFields(result.fields, SensitiveObservation(self, record["record_id"], snapshot))
        except Exception as error:
            controlled = error if isinstance(error, SensitiveError) else SensitiveError("SENSITIVE_PROCESSING_FAILED")
            try:
                self.store.insert_record(
                    {
                        **common,
                        "status": "ERROR",
                        "sanitized_context": None,
                        "hit_spans": [],
                        "hit_rules": [],
                        "total_hits": 0,
                        "error_code": controlled.code,
                        "error": "Input was not accepted",
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                )
            except Exception:
                logger.warning("Sensitive error record unavailable: request_id=%s code=%s", request_id, controlled.code)
            raise SensitiveError(controlled.code, controlled.status, request_id=request_id) from None


def get_runtime(*, required=True):
    if _RUNTIME is None and required:
        raise SensitiveError()
    return _RUNTIME


def install_runtime(pool, product_id):
    global _RUNTIME
    enabled = os.environ.get("SENSITIVE_FILTER_ENABLED", "false").lower()
    if enabled not in ("true", "false"):
        raise ValueError("Invalid sensitive filter switch")
    secret = os.environ.get("SENSITIVE_HMAC_KEY")
    runtime = SensitiveRuntime(
        SensitiveStore(pool, product_id),
        enabled=enabled == "true",
        interval=float(os.environ.get("SENSITIVE_RULE_RELOAD_INTERVAL", "30")),
        config_interval=float(os.environ.get("CONFIG_RELOAD_INTERVAL", "30")),
        hmac_key=secret.encode() if secret else None,
        hmac_version=os.environ.get("SENSITIVE_HMAC_KEY_VERSION", "v1"),
    )
    runtime.initialize()
    _RUNTIME = runtime
    return runtime


def prepare_http(fields, *, source, scope=None):
    from fastapi import HTTPException

    try:
        return get_runtime().prepare_fields(fields, source=source, scope=scope)
    except SensitiveError as error:
        detail = error.code + (f"; request_id={error.request_id}" if error.request_id else "")
        raise HTTPException(error.status, detail) from None
