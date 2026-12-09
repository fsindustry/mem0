"""Small adapters for write routes that do not use memory.add."""

from fastapi import HTTPException
from pydantic import ValidationError

from . import prepare_http
from . import SensitiveError


def digest_scope(owner_type, owner_id):
    return {"user_id": owner_id} if str(owner_type) in ("user", "users") else {"agent_id": owner_id}


def filter_model(model, fields, *, source, scope, runtime=None):
    # Nested configuration models must reach the sanitizer as dictionaries,
    # while identifiers and other unselected request fields remain untouched.
    # Preserve omission: for example, enabling a space without a new prompt
    # intentionally reuses its stored prompt; explicit null has other semantics.
    payload = model.model_dump(exclude_unset=True)
    values = {k: payload[k] for k in fields if payload.get(k) is not None}
    if runtime is not None:
        # per-product:用注入的 ProductRuntime.sensitive,避免全局 _RUNTIME 单例串库。
        try:
            prepared = runtime.sensitive.prepare_fields(values, source=source, scope=scope)
        except SensitiveError as error:
            detail = error.code + (f"; request_id={error.request_id}" if error.request_id else "")
            raise HTTPException(error.status, detail) from None
    else:
        prepared = prepare_http(values, source=source, scope=scope)
    try:
        # Re-apply existing length/format constraints to expanded replacement text.
        safe = type(model).model_validate({**payload, **prepared.fields})
    except ValidationError:
        raise HTTPException(400, "SENSITIVE_UNSUPPORTED_FIELD: filtered value violates field constraints") from None
    return safe, prepared.observer


def bind_task(observer, task_id):
    """Optional queue association; never turns a successful enqueue into an error."""
    if observer is not None:
        try:
            with observer.runtime.store.transaction() as cur:
                observer.runtime.store.bind(cur, observer.record_id, task_id=task_id)
        except Exception:
            import logging

            logging.getLogger(__name__).warning("Sensitive task association unavailable")
