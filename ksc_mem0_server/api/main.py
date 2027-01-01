"""路由聚合:把各业务子路由挂到 api_router 上。"""

from fastapi import APIRouter

from .digests import router as digests_router
from .extraction import router as extraction_router
from .memories import router as memories_router
from .products import router as products_router
from .profile import router as profile_router
from .shared_spaces import router as shared_spaces_router
from .strategies import router as strategies_router
from .summary import router as summary_router
from ..sensitive.api import router as sensitive_router
from .metrics import router as metrics_router
from .stats import router as stats_router
from .token_metrics import router as token_metrics_router
from .sessions import router as sessions_router
from .config import router as config_router

api_router = APIRouter()
api_router.include_router(memories_router)
api_router.include_router(products_router)
api_router.include_router(strategies_router)
api_router.include_router(profile_router)
api_router.include_router(summary_router)
api_router.include_router(extraction_router)
api_router.include_router(digests_router)
api_router.include_router(shared_spaces_router)
api_router.include_router(sensitive_router)
api_router.include_router(token_metrics_router)
api_router.include_router(metrics_router)
api_router.include_router(stats_router)
api_router.include_router(sessions_router)
api_router.include_router(config_router)

__all__ = ["api_router"]
