"""Run the query HTTP service independently from memory writes and model calls."""

from contextlib import asynccontextmanager
import os

from fastapi import FastAPI

from .api import router
from .runtime import standalone_pool, start_trace_runtime, stop_trace_runtime


@asynccontextmanager
async def lifespan(_app):
    """为独立查询服务初始化连接池和 Trace 运行时，退出时释放连接。

    Args:
        _app: FastAPI 传入的应用实例。

    Yields:
        应用可提供查询服务时让出控制权。
    """
    pool = standalone_pool()
    try:
        start_trace_runtime(pool, os.getenv("PRODUCT_ID", "default"), capture=False)
        yield
    finally:
        stop_trace_runtime()
        pool.close()


app = FastAPI(title="KcMem Trace Query", lifespan=lifespan)
app.include_router(router)
