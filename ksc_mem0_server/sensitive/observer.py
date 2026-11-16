"""Optional association only. No exception from here may change input retry accounting."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

from .sanitizer import truncate

logger = logging.getLogger(__name__)
CURRENT_SENSITIVE = ContextVar("sensitive_observer", default=None)


class SensitiveObservation:
    def __init__(self, runtime, record_id, policy=None):
        self.runtime, self.record_id, self.policy = runtime, record_id, policy

    def bind(self, cursor, **ids):
        # Admission binding is required and intentionally does not swallow errors.
        self.runtime.store.bind(cursor, self.record_id, **ids)

    def targets(self, targets):
        try:
            safe = []
            for target in targets:
                item = {
                    "memory_id": str(target["memory_id"]),
                    "memory_type": target["memory_type"],
                    "preview": None,
                    "preview_status": "unavailable",
                    "preview_truncated": False,
                }
                if self.policy is not None and isinstance(target.get("text"), str):
                    try:
                        result = self.runtime.sanitizer.prepare_fields({"text": target["text"]}, self.policy)
                        # Field spans include a header; obtain local spans by rendering directly.
                        text = result.fields["text"]
                        header = len("[text]\n")
                        spans = [{**s, "start": s["start"] - header, "end": s["end"] - header} for s in result.spans]
                        preview, _, shortened = truncate(text, spans, 256)
                        item.update(preview=preview, preview_status="available", preview_truncated=shortened)
                    except Exception:
                        pass  # Always retain known IDs even when preview cannot be safely built.
                safe.append(item)
            self.runtime.store.observe(self.record_id, safe)
        except Exception:
            logger.warning("Sensitive association unavailable: record_id=%s", self.record_id)

    def result(self, value, default_type="raw"):
        try:
            values = value.get("results", []) if isinstance(value, dict) else value if isinstance(value, list) else []
            targets = [
                {
                    "memory_id": item["id"],
                    "memory_type": item.get("memory_type")
                    or ("fact" if default_type == "episode" and index > 0 else default_type),
                    "text": item.get("memory", item.get("text")),
                }
                for index, item in enumerate(values)
                if isinstance(item, dict) and item.get("id")
            ]
            self.targets(targets)
        except Exception:
            logger.warning("Sensitive result observation unavailable: record_id=%s", self.record_id)


def current_observation():
    return CURRENT_SENSITIVE.get()


def observe_targets(targets, observer=None):
    try:
        current = observer or current_observation()
        if current is not None:
            current.targets(targets)
    except Exception:
        logger.warning("Sensitive observation unavailable")


@contextmanager
def observation_scope(observer):
    token = CURRENT_SENSITIVE.set(observer)
    try:
        yield
    finally:
        CURRENT_SENSITIVE.reset(token)


@contextmanager
def restore_observation(field, identity):
    observer = None
    try:
        from . import get_runtime

        runtime = get_runtime(required=False)
        if runtime is not None:
            record = runtime.store.find_binding(field, identity)
            if record:
                policy = None
                try:
                    snapshot = runtime.cache.snapshot()
                    wanted = {r["rule_id"]: r["definition_version"] for r in record.get("policy_rules") or []}
                    available = {r["rule_id"]: r["definition_version"] for r in snapshot.rows}
                    if (
                        wanted
                        and record.get("ruleset_version") == snapshot.ruleset_version
                        and all(available.get(k) == v for k, v in wanted.items())
                    ):
                        rows = tuple({**r, "status": int(r["rule_id"] in wanted)} for r in snapshot.rows)
                        policy = replace(snapshot, rows=rows)
                except Exception:
                    pass
                observer = SensitiveObservation(runtime, record["record_id"], policy)
    except Exception:
        logger.warning("Sensitive association context unavailable")
    with observation_scope(observer):
        yield observer
