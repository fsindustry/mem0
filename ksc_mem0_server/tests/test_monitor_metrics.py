"""大件5 monitor 指标 PG 集成测试:store upsert/query/rollup + storage collector。

真 PG(product_pool),验证 monitor_metrics 表 DDL + ON CONFLICT upsert + 按粒度查询 + 补 0。
"""

from datetime import datetime, timedelta, timezone

from ksc_mem0_server.monitor.store import MonitorMetricsStore


def _utc(dt):
    return dt.replace(tzinfo=timezone.utc)


def test_monitor_store_upsert_and_query(product_pool):
    """upsert(ON CONFLICT 更新 value)+ 按粒度查询。"""
    store = MonitorMetricsStore(product_pool, "p1")
    store._ensure_table()
    base = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
    # 写两个 10 分钟桶的 token_input_tokens
    store.write_rows([
        (base, "token_input_tokens", "", '{"model_type":"chat","model_name":"gpt-4"}', 100),
        (base + timedelta(minutes=10), "token_input_tokens", "", '{"model_type":"chat","model_name":"gpt-4"}', 200),
    ])
    # upsert 同主键更新 value
    store.write_rows([
        (base, "token_input_tokens", "", '{"model_type":"chat","model_name":"gpt-4"}', 150),
    ])
    # 查 1h 粒度(两桶合并)
    grouped = store.query(
        metric_names=["token_input_tokens"],
        start=base,
        end=base + timedelta(hours=1),
        granularity="1h",
        agg="sum",
    )
    assert len(grouped) == 1
    (_, _), values = list(grouped.items())[0]
    # 150(upsert 后)+ 200 = 350
    total = sum(int(v[1]) for v in values)
    assert total == 350


def test_monitor_store_rollup_fills_zeros(product_pool):
    """_rollup 补 0:窗口内无数据的桶补 0。"""
    store = MonitorMetricsStore(product_pool, "p1")
    store._ensure_table()
    base = datetime(2026, 12, 9, 11, 0, 0, tzinfo=timezone.utc)
    store.write_rows([
        (base, "storage_usage", "", "{}", 1000),
    ])
    # 查 10m 粒度,窗口 1 小时(6 桶),只有第一桶有值,其余补 0
    grouped = store.query(
        metric_names=["storage_usage"],
        start=base,
        end=base + timedelta(hours=1),
        granularity="10m",
        agg="last",
    )
    assert len(grouped) == 1
    (_, _), values = list(grouped.items())[0]
    # 6 个桶(10m 粒度 × 1h = 6),补 0
    assert len(values) == 6
    # 第一桶有值 1000
    assert int(values[0][1]) == 1000


def test_monitor_store_tag_round_trip(product_pool):
    """tag JSON 序列化往返。"""
    from ksc_mem0_server.monitor.store import _tag_from_str, _tag_to_str

    tag = {"operation": "addMemory", "model_type": "chat"}
    s = _tag_to_str(tag)
    assert _tag_from_str(s) == tag
