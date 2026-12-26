"""按一次删除请求归集已有存储调用的回执，供删除收尾 Span 查询。"""

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from .http import set_business_result
from .recorder import async_trace_step, current_trace

_receipt = ContextVar("memory_delete_receipt", default=None)


def observe_delete(kind, affected=None, *, failed=False):
    """追加一种清理操作的返回或异常。affected 缺失表示存储未返回影响数。"""
    receipt = _receipt.get()
    if receipt is None:
        return
    row = receipt.setdefault(kind, {"succeeded": 0, "failed": 0, "affected_count": 0})
    if failed:
        row["failed"] += 1
    else:
        row["succeeded"] += 1
        if type(affected) is not int or affected < 0:
            row["affected_count"] = None
        elif row["affected_count"] is not None:
            row["affected_count"] += affected


@contextmanager
def collect_delete():
    """在同一请求及其工作线程中收集回执。"""
    rows = {}
    token = _receipt.set(rows)
    try:
        yield rows
    finally:
        _receipt.reset(token)


def delete_result(rows, completed):
    count = rows.get("target", {}).get("affected_count")
    failed = not completed or any(row["failed"] for row in rows.values())
    status = "SUCCEEDED"
    if failed:
        progress = any(row["succeeded"] and row["affected_count"] != 0 for row in rows.values())
        status = "PARTIAL" if progress else "FAILED"
    children = rows.get("child_fact", {}).get("affected_count", 0)
    affected = count + children if count is not None and children is not None else None
    result = {"deleted_count": count, "affected_count": affected, "cleanup_status": status, "cleanup": rows}
    if failed:
        result["consistency"] = "partial" if status == "PARTIAL" else "unknown"
    return result


@asynccontextmanager
async def delete_receipt():
    """业务调用返回或抛错后记录清理结果，保持原返回值和异常。"""
    if current_trace() is None:
        yield
        return
    with collect_delete() as rows:
        completed = False
        try:
            yield
            completed = True
        finally:
            result = delete_result(rows, completed)
            set_business_result(**result)
            status = "SUCCEEDED" if result["cleanup_status"] == "SUCCEEDED" else "FAILED"
            async with async_trace_step("delete.settle", "delete.confirm_result") as (stage, span):
                span.finish(status, result=result)
                stage.finish(status, business_result=result)
