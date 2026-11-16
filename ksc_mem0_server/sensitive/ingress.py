"""Small adapters for write routes that do not use memory.add."""

from fastapi import HTTPException
from pydantic import ValidationError

from . import prepare_http


def digest_scope(owner_type, owner_id):
    return {"user_id": owner_id} if str(owner_type) in ("user", "users") else {"agent_id": owner_id}


def filter_model(model, fields, *, source, scope):
    values = {k: getattr(model, k) for k in fields if getattr(model, k) is not None}
    prepared = prepare_http(values, source=source, scope=scope)
    try:
        # Re-apply existing length/format constraints to expanded replacement text.
        safe = type(model).model_validate({**model.model_dump(), **prepared.fields})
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
