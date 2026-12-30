"""X-KSC-AgentId / traffic_agent_id 专项测试（PG 版）。

覆盖：
1. 上下文传播与归一化（与业务 agent_id 完全独立）。
2. HTTP 中间件读取 X-KSC-AgentId。
3. 明细表落库字段与按 Agent 查询（走明细表，不扩预聚合主键）。
4. monitor_metrics 聚合打标、未筛选时折叠、筛选时精确过滤。
5. Token 查询接口筛选参数透传。
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from ksc_mem0_server.monitor.access import AccessMetricsBuffer
from ksc_mem0_server.monitor.store import (
    MonitorMetricsStore,
    _tag_from_str,
    _tag_to_str,
)
from ksc_mem0_server.token_metrics.context import (
    current_traffic_agent_id,
    normalize_traffic_agent_id,
    traffic_agent_scope,
)
from ksc_mem0_server.token_metrics.records import TokenUsageEvent, _base_fields
from ksc_mem0_server.token_metrics.store import TokenMetricsStore


# ---------------------------------------------------------------------------
# 纯上下文测试（无需 PG）
# ---------------------------------------------------------------------------


class TrafficAgentContextTests(unittest.TestCase):
    def test_default_empty(self):
        self.assertEqual(current_traffic_agent_id(), "")

    def test_scope_sets_and_restores(self):
        with traffic_agent_scope("  agent-1  "):
            self.assertEqual(current_traffic_agent_id(), "agent-1")
        self.assertEqual(current_traffic_agent_id(), "")

    def test_none_keeps_outer(self):
        with traffic_agent_scope("agent-1"):
            with traffic_agent_scope(None):
                self.assertEqual(current_traffic_agent_id(), "agent-1")

    def test_normalize_truncates_to_128(self):
        self.assertEqual(normalize_traffic_agent_id(None), "")
        self.assertEqual(normalize_traffic_agent_id("  a1  "), "a1")
        self.assertEqual(len(normalize_traffic_agent_id("x" * 300)), 128)

    def test_independent_from_business_agent_id(self):
        from ksc_mem0_server.token_metrics.context import current_agent_id, entity_scope

        with entity_scope("user-1", "business-agent", "run-1"), traffic_agent_scope("caller-agent"):
            self.assertEqual(current_agent_id(), "business-agent")
            self.assertEqual(current_traffic_agent_id(), "caller-agent")


class TrafficAgentHeaderTests(unittest.TestCase):
    def _client(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        from ksc_mem0_server.token_metrics.middleware import TokenMetricsContextMiddleware

        def probe(request):
            return JSONResponse({"traffic_agent_id": current_traffic_agent_id()})

        app = Starlette(routes=[Route("/probe", probe)])
        app.add_middleware(TokenMetricsContextMiddleware)
        return TestClient(app)

    def test_header_injected_and_stripped(self):
        response = self._client().get("/probe", headers={"X-KSC-AgentId": "  agent-1  "})
        self.assertEqual(response.json()["traffic_agent_id"], "agent-1")

    def test_header_absent_is_empty(self):
        response = self._client().get("/probe")
        self.assertEqual(response.json()["traffic_agent_id"], "")

    def test_header_name_case_insensitive(self):
        response = self._client().get("/probe", headers={"x-ksc-agentid": "agent-2"})
        self.assertEqual(response.json()["traffic_agent_id"], "agent-2")


class TrafficAgentRecordTests(unittest.TestCase):
    def test_base_fields_carry_traffic_agent_id(self):
        from ksc_mem0_server.token_metrics.context import entity_scope

        with entity_scope("user-1", "business-agent", "run-1"), traffic_agent_scope("caller-agent"):
            fields = _base_fields(call_kind="chat", provider="p", model="m", latency_ms=None)
        self.assertEqual(fields["agent_id"], "business-agent")
        self.assertEqual(fields["traffic_agent_id"], "caller-agent")

    def test_event_and_row_include_traffic_agent_id(self):
        event = TokenUsageEvent(
            call_kind="chat",
            provider="p",
            model="m",
            traffic_agent_id="caller-agent",
        )
        self.assertEqual(event.to_row()["traffic_agent_id"], "caller-agent")


# ---------------------------------------------------------------------------
# Store DDL/列结构测试（无需 PG，只检查常量）
# ---------------------------------------------------------------------------


class TrafficAgentStoreStructureTests(unittest.TestCase):
    def test_detail_ddl_has_column_and_index(self):
        from ksc_mem0_server.token_metrics.store import _DETAIL_DDL, _DETAIL_INDEXES

        self.assertIn("traffic_agent_id", _DETAIL_DDL)
        idx_sql = " ".join(_DETAIL_INDEXES)
        self.assertIn("traffic_agent_time", idx_sql)

    def test_detail_columns_include_traffic_agent_id(self):
        from ksc_mem0_server.token_metrics.store import _DETAIL_COLUMNS

        self.assertIn("traffic_agent_id", _DETAIL_COLUMNS)


# ---------------------------------------------------------------------------
# monitor_metrics store 单元测试（mock，无需 PG）
# ---------------------------------------------------------------------------


class TrafficAgentMonitorTests(unittest.TestCase):
    def test_collapse_preserves_old_series(self):
        ts = datetime(2026, 11, 2, 0, 0)  # noqa: DTZ001 - 模拟数据库 naive 值
        tag_a = _tag_to_str({"model_type": "llm", "model_name": "gpt-4o", "traffic_agent_id": "a1"})
        tag_b = _tag_to_str({"model_type": "llm", "model_name": "gpt-4o", "traffic_agent_id": "a2"})
        rows = [
            (ts, "token_input_tokens", tag_a, 10),
            (ts, "token_input_tokens", tag_b, 5),
        ]

        collapsed = MonitorMetricsStore._collapse_traffic_agent_rows(rows)
        self.assertEqual(len(collapsed), 2)
        self.assertTrue(all(_tag_from_str(r[2]) == {"model_type": "llm", "model_name": "gpt-4o"} for r in collapsed))

    def test_query_agent_filter_reads_same_table(self):
        with patch("ksc_mem0_server.monitor.store.normalize_table_suffix", lambda x: x):
            store = MonitorMetricsStore.__new__(MonitorMetricsStore)
            store.table = "monitor_metrics_t1"
        ts = datetime(2026, 11, 2, 0, 0)  # noqa: DTZ001 - 模拟数据库 naive 值
        store._fetch = MagicMock(
            return_value=[
                (ts, "token_input_tokens", "a1", _tag_to_str({"model_type": "llm", "model_name": "gpt-4o"}), 10),
            ]
        )
        store.query(
            ["token_input_tokens"],
            datetime(2026, 11, 2, tzinfo=timezone.utc),
            datetime(2026, 11, 2, 1, tzinfo=timezone.utc),
            "10m",
            traffic_agent_ids=["a1"],
        )
        sql, params = store._fetch.call_args.args
        self.assertIn(f'FROM "{store.table}"', sql)
        self.assertIn("traffic_agent_id IN (%s)", sql)
        self.assertEqual(params[-1], "a1")

    def test_query_without_filter_reads_aggregate_table(self):
        with patch("ksc_mem0_server.monitor.store.normalize_table_suffix", lambda x: x):
            store = MonitorMetricsStore.__new__(MonitorMetricsStore)
            store.table = "monitor_metrics_t1"
        store._fetch = MagicMock(return_value=[])
        store.query(
            ["token_input_tokens"],
            datetime(2026, 11, 2, tzinfo=timezone.utc),
            datetime(2026, 11, 2, 1, tzinfo=timezone.utc),
            "10m",
        )
        sql, _ = store._fetch.call_args.args
        self.assertIn(f'FROM "{store.table}"', sql)
        self.assertIn("GROUP BY sampled_at, metric_name, tag", sql)
        self.assertNotIn("traffic_agent_id = ''", sql)

    def test_query_accepts_single_agent_string(self):
        with patch("ksc_mem0_server.monitor.store.normalize_table_suffix", lambda x: x):
            store = MonitorMetricsStore.__new__(MonitorMetricsStore)
            store.table = "monitor_metrics_t1"
        store._fetch = MagicMock(return_value=[])
        store.query(
            ["token_input_tokens"],
            datetime(2026, 11, 2, tzinfo=timezone.utc),
            datetime(2026, 11, 2, 1, tzinfo=timezone.utc),
            "10m",
            traffic_agent_ids="a1",
        )
        sql, params = store._fetch.call_args.args
        self.assertIn("traffic_agent_id IN (%s)", sql)
        self.assertEqual(params[-1], "a1")

    def test_write_rows_validates_row_shape(self):
        with patch("ksc_mem0_server.monitor.store.normalize_table_suffix", lambda x: x):
            store = MonitorMetricsStore.__new__(MonitorMetricsStore)
            store.table = "monitor_metrics_t1"
            store._pool = MagicMock()
        ts = datetime(2026, 11, 2, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            store.write_rows([(ts, "token_input_tokens", "a1", 10)])


# ---------------------------------------------------------------------------
# Collector 测试（mock，无需 PG）
# ---------------------------------------------------------------------------


class TrafficAgentCollectorTests(unittest.TestCase):
    def test_collector_groups_token_by_agent(self):
        from ksc_mem0_server.monitor.collectors import TokenMetricsCollector

        bucket = datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc)
        fake_token_store = MagicMock()
        fake_token_store._fetch.return_value = [
            (bucket, "chat", "gpt-4o", "a1", 100, 50, 0, 0),
            (bucket, "chat", "gpt-4o", "a2", 10, 5, 0, 0),
        ]
        collector = TokenMetricsCollector(MagicMock(), fake_token_store)
        rows = collector._aggregate(bucket, bucket + timedelta(minutes=10), "token_usage_test")
        agents = {r[2] for r in rows}
        self.assertEqual(agents, {"a1", "a2"})
        self.assertTrue(all("traffic_agent_id" not in _tag_from_str(r[3]) for r in rows))
        input_by_agent = {
            r[2]: r[4] for r in rows if r[1] == "token_input_tokens"
        }
        self.assertEqual(input_by_agent, {"a1": 100, "a2": 10})


# ---------------------------------------------------------------------------
# AccessMetricsBuffer 测试（mock，无需 PG）
# ---------------------------------------------------------------------------


class TrafficAgentAccessBufferTests(unittest.TestCase):
    def test_access_buffer_separates_agents_and_tags_output(self):
        buf = AccessMetricsBuffer()
        store = MagicMock()
        buf.set_store(lambda: store)
        with patch("ksc_mem0_server.monitor.access.threading.Timer") as mock_timer:
            mock_timer.return_value = MagicMock()
            buf.record("addMemory", "agentkit", 100.0, 200, traffic_agent_id="a1")
            buf.record("addMemory", "agentkit", 20.0, 200, traffic_agent_id="a2")
        self.assertEqual(set(buf._buckets["create"]), {"a1", "a2"})
        bucket = next(iter(buf._buckets["create"]["a1"]))
        buf._flush_bucket("create", "a1", bucket)
        a2_bucket = next(iter(buf._buckets["create"]["a2"]))
        buf._flush_bucket("create", "a2", a2_bucket)
        rows_a1 = store.write_rows.call_args_list[0].args[0]
        rows_a2 = store.write_rows.call_args_list[1].args[0]
        self.assertTrue(all(r[2] == "a1" for r in rows_a1))
        self.assertTrue(all(r[2] == "a2" for r in rows_a2))
        self.assertTrue(all("traffic_agent_id" not in _tag_from_str(r[3]) for r in rows_a1 + rows_a2))
        buf.stop()


# ---------------------------------------------------------------------------
# API 层测试（mock，无需 PG）
# ---------------------------------------------------------------------------


class TrafficAgentApiTests(unittest.TestCase):
    def test_split_filter_normalizes_and_dedupes(self):
        from ksc_mem0_server.api.token_metrics import _split_traffic_agent_ids

        self.assertEqual(_split_traffic_agent_ids([" a1, a2 ", "a1"]), ["a1", "a2"])
        self.assertEqual(_split_traffic_agent_ids(None), [])

    def test_metrics_filter_accepts_csv_string(self):
        from ksc_mem0_server.api.token_metrics import MetricsFilter, _split_traffic_agent_ids

        body = MetricsFilter(traffic_agent_id="a1, a2")
        self.assertEqual(_split_traffic_agent_ids(body.traffic_agent_id), ["a1", "a2"])

    def test_access_without_agent_adds_p95_warning(self):
        from ksc_mem0_server.api import metrics as api_metrics

        params = api_metrics.MetricsQueryParams(
            datetime(2026, 11, 2, tzinfo=timezone.utc),
            datetime(2026, 11, 2, 1, tzinfo=timezone.utc),
            "1h",
        )
        store = MagicMock()
        store.query.return_value = {}
        with patch.object(api_metrics, "_get_store", return_value=store):
            result = api_metrics.metrics_access(
                params=params, traffic_agent_id=None, runtime=MagicMock()
            )
        self.assertTrue(any("ACCESS_P95_APPROXIMATED" in item for item in result["warnings"]))

    def test_access_with_agent_has_no_p95_warning(self):
        from ksc_mem0_server.api import metrics as api_metrics

        params = api_metrics.MetricsQueryParams(
            datetime(2026, 11, 2, tzinfo=timezone.utc),
            datetime(2026, 11, 2, 1, tzinfo=timezone.utc),
            "1h",
        )
        store = MagicMock()
        store.query.return_value = {}
        with patch.object(api_metrics, "_get_store", return_value=store):
            result = api_metrics.metrics_access(
                params=params, traffic_agent_id="a1", runtime=MagicMock()
            )
        self.assertEqual(result["warnings"], [])

    def test_summary_passes_agent_filter(self):
        from ksc_mem0_server.api import token_metrics as api

        class _Store:
            def __init__(self):
                self.kwargs = None

            def summary(self, start, end, tags=None, kinds=None, traffic_agent_ids=None):
                self.kwargs = traffic_agent_ids
                return {"chat": {"cache_hit_tokens": 0, "cache_miss_tokens": 0, "output_tokens": 0, "call_count": 0}}

        store = _Store()
        runtime = MagicMock()
        runtime.token_metrics_store = store
        runtime.facts.config = MagicMock()
        with patch.object(api, "_get_store", return_value=store):
            import asyncio

            asyncio.run(
                api.token_metrics_summary(
                    body=api.MetricsFilter(range="1h", traffic_agent_id=["caller-agent"]),
                    runtime=runtime,
                )
            )
        self.assertEqual(store.kwargs, ["caller-agent"])


# ---------------------------------------------------------------------------
# PG 集成测试（需要 product_pool fixture）
# ---------------------------------------------------------------------------


def test_token_store_writes_and_queries_traffic_agent_id(product_pool):
    """明细表写入 traffic_agent_id 并按 Agent 查询。"""
    store = TokenMetricsStore(product_pool, "ta1")
    base = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    event = TokenUsageEvent(
        call_kind="chat",
        provider="p",
        model="m",
        input_tokens=100,
        output_tokens=50,
        traffic_source="agentkit",
        traffic_agent_id="caller-agent",
        occurred_at=base,
        request_id="req-1",
    )
    store.write_batch([event])
    # summary 按 Agent 筛选（走明细表）
    result = store.summary(
        base - timedelta(minutes=1),
        base + timedelta(minutes=1),
        traffic_agent_ids=["caller-agent"],
    )
    assert result.get("chat", {}).get("call_count") == 1
    # 不存在的 Agent 筛选应返回空
    result_empty = store.summary(
        base - timedelta(minutes=1),
        base + timedelta(minutes=1),
        traffic_agent_ids=["nonexistent"],
    )
    assert result_empty == {}
    # call_detail 应返回 traffic_agent_id
    detail = store.call_detail("req-1")
    assert detail is not None
    assert detail["traffic_agent_id"] == "caller-agent"


def test_monitor_store_agent_filter(product_pool):
    """monitor_metrics 按 Agent 写入 + 筛选查询。"""
    store = MonitorMetricsStore(product_pool, "ta2")
    store._ensure_table()
    base = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    tag = _tag_to_str({"model_type": "llm", "model_name": "gpt-4o"})
    # 写两个 Agent 的行
    store.write_rows([
        (base, "token_input_tokens", "a1", tag, 100),
        (base, "token_input_tokens", "a2", tag, 200),
    ])
    # 按 a1 筛选
    grouped = store.query(
        metric_names=["token_input_tokens"],
        start=base,
        end=base + timedelta(hours=1),
        granularity="10m",
        agg="sum",
        traffic_agent_ids=["a1"],
    )
    assert len(grouped) == 1
    (_, tag_str), values = list(grouped.items())[0]
    total = sum(int(v[1]) for v in values)
    assert total == 100
    # tag 中应携带 traffic_agent_id
    assert _tag_from_str(tag_str).get("traffic_agent_id") == "a1"
    # 不带 Agent 筛选：现场聚合
    grouped_all = store.query(
        metric_names=["token_input_tokens"],
        start=base,
        end=base + timedelta(hours=1),
        granularity="10m",
        agg="sum",
    )
    assert len(grouped_all) == 1
    (_, _), values_all = list(grouped_all.items())[0]
    total_all = sum(int(v[1]) for v in values_all)
    assert total_all == 300


def test_list_calls_returns_total_and_items_without_window_distinct_error(product_pool):
    """list_calls 不再使用 COUNT(DISTINCT) OVER()(PG 不支持窗口函数 DISTINCT)。

    回归保护:修复前该查询在真实 PG 报 FeatureNotSupported。
    """
    store = TokenMetricsStore(product_pool, "ta3")
    base = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    store.write_batch([
        TokenUsageEvent(call_kind="chat", provider="p", model="m", input_tokens=10, output_tokens=5,
                        traffic_source="s", traffic_agent_id="a1", occurred_at=base, request_id="req-1"),
        TokenUsageEvent(call_kind="embedding", provider="p", model="e", input_tokens=8,
                        traffic_source="s", traffic_agent_id="a1", occurred_at=base, request_id="req-1"),
        TokenUsageEvent(call_kind="chat", provider="p", model="m", input_tokens=3, output_tokens=1,
                        traffic_source="s", traffic_agent_id="a2", occurred_at=base, request_id="req-2"),
    ])
    total, items = store.list_calls(
        base - timedelta(minutes=1), base + timedelta(minutes=1), page=1, page_size=10
    )
    assert total == 2  # 2 个 distinct request_id
    assert len(items) == 2
    # 按 Agent 筛选
    total_a1, items_a1 = store.list_calls(
        base - timedelta(minutes=1), base + timedelta(minutes=1),
        page=1, page_size=10, traffic_agent_ids=["a1"],
    )
    assert total_a1 == 1
    assert items_a1[0]["request_id"] == "req-1"
    assert items_a1[0]["traffic_agent_id"] == "a1"


if __name__ == "__main__":
    unittest.main()
