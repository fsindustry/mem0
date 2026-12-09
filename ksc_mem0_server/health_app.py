"""旁路健康检查进程:独立端口承载 /health,不与业务请求竞争 worker。

迁移自 mem0_3 health_app.py。主进程 uvicorn workers=1 时,业务请求阻塞 event loop
会拖慢 /health,导致 K8s liveness probe 误判。本 app 极轻量(无 DB/lifespan 重活),
由独立 uvicorn 监听单独端口(默认 8001,由 MEM0_HEALTH_PORT 控制),确保 /health
始终快速响应。

设计约束:
- 不 import ksc_mem0_server.api.main —— 那会触发主 app 全部模块级副作用。本 app 只依赖 fastapi。
- /health 响应与主进程完全一致(同一 health_response,杜绝两端口漂移)。
- 关闭文档端点(docs/redoc/openapi),减少攻击面。
"""

from fastapi import FastAPI

from ksc_mem0_server.health_common import health_response

app = FastAPI(
    title="ksc-mem0-server health",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/health", tags=["Health"])
async def health_check():
    """健康检查端点(用于 K8s liveness probe)。与主进程 /health 同源。"""
    return health_response()
