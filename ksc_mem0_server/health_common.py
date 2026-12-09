"""8001 旁路与 8000 主进程共享的 /health 响应逻辑,杜绝两端口行为漂移。

迁移自 mem0_3 health_common.py。feat 无 Prometheus metrics,set_health_status 降级为 no-op。
product_id 取自 PRODUCT_ID 环境变量,未设置回退 "default"。
"""

import os


def health_response():
    """liveness probe 统一响应:返回 healthy + product_id。

    feat 无 Prometheus Gauge,set_health_status 降级为 no-op(保持与主进程代码路径对称)。
    """
    return {"status": "healthy", "product_id": os.environ.get("PRODUCT_ID", "default")}
