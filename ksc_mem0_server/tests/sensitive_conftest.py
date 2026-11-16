"""Stateful in-memory DAO for algorithm/API failure tests; SQL is tested separately."""

import copy
import threading
from contextlib import contextmanager

import pytest
from ksc_mem0_server.runtime_settings import ConfigEntry
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.sensitive.rules import DEFINITIONS


class MemoryConfigStore:
    def __init__(self):
        self.rows, self.loads = {}, 0
        self.lock = threading.RLock()
        self.fail_load = self.fail_update = False

    def initialize(self, defaults):
        with self.lock:
            for key, value in defaults.items():
                self.rows.setdefault(key, ConfigEntry(value, 1))

    def load(self, defaults, cursor=None):
        if self.fail_load:
            raise OSError("private database failure")
        with self.lock:
            self.loads += 1
            return {key: self.rows[key] for key in defaults}

    def update(self, key, value, defaults):
        if self.fail_update:
            raise OSError("private write failure")
        with self.lock:
            self.rows[key] = ConfigEntry(value, self.rows[key].revision + 1)
            return self.load(defaults)


class MemoryStore:
    product_id = "sensitive_test"

    def __init__(self):
        self.rows = [dict(r) for r in DEFINITIONS]
        self.records = {}
        self.lock = threading.RLock()
        self.loads = 0
        self.fail_load = self.fail_records = False
        self.config_store = MemoryConfigStore()

    def initialize(self):
        pass

    @contextmanager
    def transaction(self, *, stream=False):
        # Algorithmic tests do not exercise real SQL; bind_task/observe open one.
        yield None

    def load_rules(self, cursor=None):
        self.loads += 1
        if self.fail_load:
            raise OSError("private database exception")
        with self.lock:
            return copy.deepcopy(self.rows)

    @contextmanager
    def update_rules(self, updates):
        from ksc_mem0_server.sensitive.errors import SensitiveError

        with self.lock:
            candidate = copy.deepcopy(self.rows)
            for item in updates:
                row = next((r for r in candidate if r["rule_id"] == item["rule_id"]), None)
                if row is None:
                    raise SensitiveError("SENSITIVE_RULE_NOT_FOUND", 404)
                if item["status"] and not row["executable"]:
                    raise SensitiveError("SENSITIVE_RULE_NOT_EXECUTABLE", 400)
                row["status"] = item["status"]
            yield candidate
            self.rows = candidate

    def insert_record(self, item):
        if self.fail_records:
            raise OSError("private record write exception")
        with self.lock:
            self.records[item["record_id"]] = copy.deepcopy(item)

    def get_record(self, record_id):
        return copy.deepcopy(self.records.get(record_id))

    def observe(self, record_id, targets):
        with self.lock:
            record = self.records[record_id]
            current = record.setdefault("related_targets", [])
            keys = {(t["memory_type"], t["memory_id"]) for t in current}
            current.extend(copy.deepcopy(t) for t in targets if (t["memory_type"], t["memory_id"]) not in keys)
            record["association_status"] = "OBSERVED"

    def bind(self, cur, record_id, **ids):
        self.records[record_id].update(ids)

    def find_binding(self, field, identity):
        return next((copy.deepcopy(r) for r in self.records.values() if r.get(field) == identity), None)

    def list_records(self, **options):
        rows = list(self.records.values())
        for key, field in (("statuses", "status"), ("sources", "source")):
            if options.get(key):
                rows = [r for r in rows if r[field] in options[key]]
        return len(rows), copy.deepcopy(rows)

    def cleanup(self):
        pass


@pytest.fixture
def runtime(monkeypatch):
    from ksc_mem0_server import sensitive

    store = MemoryStore()
    current = SensitiveRuntime(store, config_store=store.config_store, enabled=True)
    current.initialize()
    monkeypatch.setattr(sensitive, "_RUNTIME", current)
    yield current
    current.cache.stop()
    current.cache.join(1)
