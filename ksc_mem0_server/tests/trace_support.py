"""Trace 事件的内存提交器,使用实际入口结算规则执行回归。"""

from contextlib import contextmanager

from ksc_mem0_server.trace.store import TraceStore


class EventStore:
    def __init__(self, events, product_id):
        self.events = events
        self.product_id = product_id

    def source_events(self, key, kind):
        return [event for event in self.events if event["source_key"] == key and event["event_type"] == kind]

    def finish_entry(self, root, build_event):
        events = [event for event in self.events if event["trace_id"] == root.trace_id]

        class Cursor:
            rows = []

            def execute(self, sql, params):
                if sql.startswith("SELECT event_id, occurred_at"):
                    self.rows = [
                        e for e in events if e["node_type"] == "ROOT" and e["event_type"] in {"STARTED", "QUEUED"}
                    ]
                else:
                    self.rows = [
                        e
                        for e in events
                        if (
                            e["node_type"] == "ROOT"
                            and e["event_type"]
                            in {"EXECUTION_FINISHED", "HTTP_OBSERVED", "SUCCEEDED", "FAILED", "SKIPPED"}
                            or e["node_type"] == "SPAN"
                            and (
                                e["event_type"] in {"SUCCEEDED", "FAILED", "SKIPPED"}
                                or e["event_type"] == "QUEUED"
                                and e["source_key"] is not None
                            )
                        )
                    ]

            def fetchall(self):
                return self.rows

        @contextmanager
        def transaction():
            yield Cursor()

        store = TraceStore(None, self.product_id)
        store._transaction = transaction
        store._append = lambda cursor, batch: self.events.extend(batch)
        store.finish_entry(root, build_event)


class NodeReader:
    """从已整理节点提供与 TraceReader 一致的读取接口,用于跨 Worker 阶段查询。"""

    def __init__(self, rows):
        self.rows = list(rows)

    def read_rows(self, **filters):
        fields = {"trace_ids": "trace_id", "origin_trace_ids": "origin_trace_id", "node_types": "node_type"}
        return [row for row in self.rows if all(
            values is None or row.get(fields[key]) in values
            for key, values in filters.items() if key in fields
        )]
