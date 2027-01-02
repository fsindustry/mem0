"""FastAPI 应用工厂 + lifespan。

lifespan:启动时初始化应用库;启动失败补偿 scanner;关闭时释放资源。
"""

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.middleware.cors import CORSMiddleware

from .api.main import api_router
from .config import get_settings
from .db import init_app_db
from .extraction import ExtractionRerunner, FailureCompensationScanner
from .runtime import get_registry
from .tasks import GLOBAL_TASK_QUEUE, PublisherWorker, TaskConsumer

logger = logging.getLogger(__name__)

_stop_event = threading.Event()
_scanner: FailureCompensationScanner | None = None
_consumer: TaskConsumer | None = None
_publisher_worker: PublisherWorker | None = None


def _rerun(runtime, failure: dict) -> dict:
    """失败补偿 rerun 回调:按 strategy_type 路由到对应子系统的重跑。

    返回 dict {"success":bool,"dependency":Optional[str],"error":...,"facts_persisted":int}:
      - profile/summary 策略触发对应 runtime.review(无 dependency 区分)。
      - fact 触发 ExtractionRerunner 重跑 episode 的 eventlog 抽取,返回含 dependency(供
        scanner 区分依赖故障延期 vs 普通失败重试)。
    """
    stype = failure.get("strategy_type", "fact")
    user_id = failure.get("user_id") or ""
    try:
        if stype == "profile":
            runtime.profile_runtime.review(user_id, failure.get("strategy_id", "default"))
            return {"success": True, "error": None, "facts_persisted": 0}
        if stype == "summary":
            runtime.summary_runtime.review(user_id, failure.get("run_id", "default"))
            return {"success": True, "error": None, "facts_persisted": 0}
        # fact:重建 ctx 重跑 episode 的 eventlog 抽取,落库丢失的 atomic facts
        rerunner = ExtractionRerunner(lambda: runtime.facts)
        return rerunner.rerun(failure)
    except Exception as e:
        logger.exception("rerun failed for failure %s", failure.get("id"))
        return {"success": False, "error": str(e), "facts_persisted": 0}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_app_db()
    logger.info("App DB initialized")
    # token_metrics:进程级 hooks 安装(recorder 通过 contextvars product_id 路由到各 product writer)
    _install_token_metrics_hooks()
    global _scanner, _consumer, _publisher_worker
    _scanner = FailureCompensationScanner(_stop_event, get_registry(), _rerun, interval=30.0)
    _scanner.start()
    logger.info("Compensation scanner started")
    # 异步任务管线:consumer 从 GLOBAL_TASK_QUEUE 取任务路由到 handler;publisher worker
    # 周期遍历各 product 调 publishers.publish_round 入队(profile/summary/shared_space/digests)。
    _consumer = TaskConsumer(_stop_event, GLOBAL_TASK_QUEUE, get_registry(), concurrency=4)
    _consumer.start()
    _publisher_worker = PublisherWorker(_stop_event, get_registry(), interval=30.0)
    _publisher_worker.start()
    logger.info("Task consumer + publisher worker started")
    yield
    _stop_event.set()
    try:
        if _scanner is not None:
            _scanner.join(timeout=5)
        if _consumer is not None:
            _consumer.join(timeout=5)
        if _publisher_worker is not None:
            _publisher_worker.join(timeout=5)
        get_registry().close_all()
        _uninstall_token_metrics_hooks()
    except Exception:
        logger.warning("shutdown cleanup failed", exc_info=True)


def _install_token_metrics_hooks() -> None:
    """安装进程级 usage recorder,通过 contextvars product_id 路由到对应 product 的 writer。"""
    import os

    if os.environ.get("TOKEN_METRICS_ENABLED", "true").lower() not in ("1", "true", "yes", "on"):
        return
    from mem0.llms.usage_hook import set_usage_recorder
    from .token_metrics.context import is_collect_enabled, current_product_id
    from .token_metrics.hooks import build_event

    def _routed_recorder(call_kind, payload):
        if not is_collect_enabled():
            return
        event = build_event(call_kind, payload)
        if event is None:
            return
        pid = current_product_id()
        if pid is None:
            return
        runtime = get_registry().get(pid)
        if runtime is not None and runtime.token_metrics_writer is not None:
            runtime.token_metrics_writer.enqueue(event)

    set_usage_recorder(_routed_recorder)
    logger.info("token_metrics hooks installed")


def _uninstall_token_metrics_hooks() -> None:
    from mem0.llms.usage_hook import clear_usage_recorder

    clear_usage_recorder()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="ksc-mem0 PG memory service",
        version="0.1.0",
        description="全 PostgreSQL、按 product_id 分库的多租户记忆服务(基于 mem0 SDK)。",
        lifespan=lifespan,
    )
    # CORS:开发期 Vite dev server(5173)跨域访问 API;生产同源不触发。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router)
    # trace 查询路由(默认禁用,TRACE_ENABLED=true 时 ProductRuntime 启动 trace runtime)
    try:
        from .trace.api import router as trace_router

        app.include_router(trace_router)
    except Exception:
        logger.debug("trace router not installed", exc_info=True)
    # token_metrics 中间件:request_id + api_key_fp contextvars 注入
    try:
        from .token_metrics.middleware import TokenMetricsContextMiddleware

        app.add_middleware(TokenMetricsContextMiddleware)
    except Exception:
        logger.debug("token_metrics middleware not installed", exc_info=True)
    # trace HTTP 中间件:记录业务请求 trace root(默认禁用,TRACE_ENABLED=true 时生效)
    try:
        from .trace.http import TraceHTTPMiddleware

        app.add_middleware(TraceHTTPMiddleware)
    except Exception:
        logger.debug("trace middleware not installed", exc_info=True)

    @app.get("/health", tags=["Health"])
    def health():
        from .health_common import health_response

        return health_response()

    @app.get("/ready", tags=["Health"])
    def ready():
        return {"ready": True}

    # 内置 Dashboard:前端构建产物存在时,FastAPI catch-all 托管 SPA。
    # catch-all 须在所有 API 路由(/v1/*、/memories、/search、/health、/ready)之后注册,
    # 已注册路由优先匹配不会被吞;对 API 前缀路径显式 404 防止未知 API 返回 HTML。
    if s.dashboard_enabled:
        # dashboard_static_dir 可以是相对路径(相对 ksc_mem0_server 包目录)或绝对路径。
        static_dir_setting = Path(s.dashboard_static_dir)
        if static_dir_setting.is_absolute():
            static_path = static_dir_setting
        else:
            static_path = Path(__file__).parent / static_dir_setting
        if static_path.is_dir():
            index_html = static_path / "index.html"

            @app.get("/{full_path:path}", include_in_schema=False)
            async def spa_fallback(full_path: str):
                # 未知 API 路径返回 404 JSON,不被 SPA 吞掉
                if full_path.startswith("v1/") or full_path in ("memories", "search", "health", "ready"):
                    raise HTTPException(status_code=404, detail="Not Found")
                # 静态资源(/assets/xxx.js、favicon 等)
                candidate = static_path / full_path
                if full_path and candidate.is_file():
                    return FileResponse(candidate)
                # 前端路由(如 /page/memories)→ index.html,React Router 接管
                return FileResponse(index_html)

    return app
