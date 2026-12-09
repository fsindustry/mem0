"""监控指标聚合子系统（PG 版）。

一张指标行表 `monitor_metrics_{pid}`：10min 粒度，只存 `X-Traffic-Source=agentkit`
流量的聚合值（写入时过滤）。三个查询接口 token / access / storage 统一从此表读时序。

- `store`       PG 指标行表的读写入口（建表 / upsert / 按粒度上卷查询）
- `collectors`  两条写入链路的后台 worker（token 聚合 / storage 采集）
- `access`      access 指标内存桶聚合器（Timer 自触发 flush 落盘）
"""

from .store import MonitorMetricsStore

__all__ = ["MonitorMetricsStore"]
