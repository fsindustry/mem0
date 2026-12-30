"""监控指标聚合子系统（PG 版）。

- 单表 `monitor_metrics_{pid}`：10min 粒度，只存 `X-Traffic-Source=agentkit`
  流量（写入时过滤）。
- `traffic_agent_id` 独立列参与主键：空串为未传 Agent 的行，真实 ID 为 Agent 行。
- 查询接口 token / access / storage 统一从 store 读时序；不带 Agent 时现场聚合，
  带 Agent 时直接按列过滤。

- `store`       PG 指标行表的读写入口（建表 / upsert / 按粒度上卷查询）
- `collectors`  后台写入链路（token 聚合 / storage 采集）
- `access`      access 指标内存桶聚合器（Timer 自触发 flush 落盘）
"""

from .store import MonitorMetricsStore

__all__ = ["MonitorMetricsStore"]
