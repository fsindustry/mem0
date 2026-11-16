import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from ksc_mem0_server.sensitive import SensitiveRuntime
from ksc_mem0_server.sensitive.errors import CommitUnknown, SensitiveError
from ksc_mem0_server.sensitive.rule_cache import SensitiveRuleCache

pytest_plugins = ("ksc_mem0_server.tests.sensitive_conftest",)


def test_cached_requests_never_reload_or_inspect_schema(runtime):
    loads = runtime.store.loads
    for _ in range(100):
        runtime.prepare_fields({"text": "ordinary"}, source="v1")
    assert runtime.store.loads == loads


def test_reload_failures_keep_last_valid_snapshot_without_age_expiry(runtime):
    old = runtime.cache.snapshot()
    runtime.cache.clock = lambda: 10**12
    runtime.store.fail_load = True
    for _ in range(3):
        with pytest.raises(SensitiveError):
            runtime.cache.reload()
    assert runtime.cache.snapshot() is old
    assert runtime.cache.describe()["age_seconds"] > 300
    assert "<手机号_" in runtime.prepare_fields({"text": "手机号：13812345678"}, source="v1").fields["text"]
    assert runtime.cache.describe()["last_reload_error"] == "SENSITIVE_POLICY_UNAVAILABLE"


@pytest.mark.parametrize("corruption", ["empty", "missing", "definition", "invalid_status", "enable_extension"])
def test_invalid_complete_rule_set_invalidates_without_partial_publication(runtime, corruption):
    before = runtime.cache.snapshot()
    if corruption == "empty":
        runtime.store.rows = []
    elif corruption == "missing":
        runtime.store.rows.pop()
    elif corruption == "definition":
        runtime.store.rows[0]["pattern"] = ".*"
    elif corruption == "invalid_status":
        runtime.store.rows[0]["status"] = 5
    else:
        next(r for r in runtime.store.rows if r["rule_id"] == "S003")["status"] = 1
    with pytest.raises(SensitiveError):
        runtime.cache.reload()
    with pytest.raises(SensitiveError):
        runtime.cache.snapshot()
    assert runtime.cache._snapshot is before
    assert not runtime.cache._wake.is_set()  # Invalid data must not create an immediate retry spin.


def test_refresh_content_hash_and_generation_are_different(runtime):
    before = runtime.cache.snapshot()
    same = runtime.cache.reload()
    assert same["content_changed"] is False
    assert runtime.cache.snapshot().generation == before.generation + 1
    assert runtime.cache.snapshot().rules_revision == before.rules_revision
    runtime.cache.update([{"rule_id": "S008", "status": 0}])
    middle = runtime.cache.snapshot()
    runtime.cache.update([{"rule_id": "S008", "status": 1}])
    after = runtime.cache.snapshot()
    assert after.rules_revision == before.rules_revision
    assert middle.rules_revision != before.rules_revision
    assert after.generation > middle.generation > before.generation


def test_cas_discards_candidate_when_invalidated_during_load(runtime, monkeypatch):
    original = runtime.store.load_rules

    def load():
        rows = original()
        runtime.cache.invalidate(wake=False)
        return rows

    monkeypatch.setattr(runtime.store, "load_rules", load)
    with pytest.raises(SensitiveError):
        runtime.cache.reload()
    with pytest.raises(SensitiveError):
        runtime.cache.snapshot()


def test_background_reader_cannot_overwrite_new_local_write(runtime, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = runtime.store.load_rules

    def slow():
        rows = original()
        entered.set()
        assert release.wait(3)
        return rows

    monkeypatch.setattr(runtime.store, "load_rules", slow)
    with ThreadPoolExecutor(2) as pool:
        reload_job = pool.submit(runtime.cache.reload)
        assert entered.wait(1)
        update_job = pool.submit(runtime.cache.update, [{"rule_id": "S008", "status": 0}])
        # Readers still use a complete snapshot while the loader is blocked.
        assert any(r["rule_id"] == "S008" for r in runtime.cache.snapshot().enabled)
        release.set()
        reload_job.result(timeout=2)
        update_job.result(timeout=2)
    assert not any(r["rule_id"] == "S008" for r in runtime.cache.snapshot().enabled)


def test_concurrent_readers_only_observe_whole_snapshots(runtime):
    def read():
        for _ in range(300):
            snapshot = runtime.cache.snapshot()
            statuses = {r["rule_id"]: r["status"] for r in snapshot.rows}
            assert statuses["S007"] == statuses["S008"]

    def write():
        for i in range(30):
            runtime.cache.update([{"rule_id": "S007", "status": i % 2}, {"rule_id": "S008", "status": i % 2}])

    with ThreadPoolExecutor(5) as pool:
        futures = [pool.submit(read) for _ in range(4)] + [pool.submit(write)]
        for future in futures:
            future.result(timeout=5)


@pytest.mark.parametrize(
    "updates",
    [
        [],
        [{"rule_id": "S001", "status": 1}, {"rule_id": "S001", "status": 0}],
        [{"rule_id": "S001", "status": 2}],
        [{"rule_id": "S001", "status": True}],
        [{"rule_id": "S007", "status": 0}, {"rule_id": "unknown", "status": 0}],
        [{"rule_id": "S007", "status": 0}, {"rule_id": "S003", "status": 1}],
    ],
)
def test_invalid_batch_does_not_partially_change_persisted_or_cached_rules(runtime, updates):
    before = runtime.cache.snapshot()
    rows = copy.deepcopy(runtime.store.rows)
    with pytest.raises(SensitiveError):
        runtime.cache.update(updates)
    assert runtime.cache.snapshot() is before and runtime.store.rows == rows


def test_post_commit_publication_failure_reports_saved_and_invalidates_cache(runtime, monkeypatch):
    monkeypatch.setattr(runtime.cache, "_publish", lambda *args: (_ for _ in ()).throw(RuntimeError("private")))
    result = runtime.cache.update([{"rule_id": "S008", "status": 0}])
    assert result["persisted"] is True and result["cache_refreshed"] is False
    assert next(r for r in runtime.store.rows if r["rule_id"] == "S008")["status"] == 0
    with pytest.raises(SensitiveError):
        runtime.cache.snapshot()


def test_unknown_commit_outcome_invalidates_and_is_not_reported_as_rollback(runtime, monkeypatch):
    @contextmanager
    def update(updates):
        rows = copy.deepcopy(runtime.store.rows)
        rows[0]["status"] = 0
        yield rows
        raise CommitUnknown()

    monkeypatch.setattr(runtime.store, "update_rules", update)
    with pytest.raises(CommitUnknown):
        runtime.cache.update([{"rule_id": "S001", "status": 0}])
    with pytest.raises(SensitiveError):
        runtime.cache.snapshot()


def test_durable_switch_not_reset_by_rule_cache_reload_or_restart(runtime):
    before = runtime.config.snapshot()
    runtime.config.update(0)
    runtime.cache.reload()
    assert runtime.config.snapshot().status == 0
    assert runtime.config.snapshot().config_revision == before.config_revision + 1
    restarted = SensitiveRuntime(runtime.store, config_store=runtime.store.config_store, enabled=True)
    restarted.initialize()
    assert restarted.config.snapshot().runtime_id != before.runtime_id
    assert restarted.config.snapshot().status == 0
    assert restarted.config.snapshot().config_revision == before.config_revision + 1


def test_start_repeatedly_runs_only_one_worker_and_shutdown_interrupts_wait(runtime):
    runtime.cache.start()
    thread = runtime.cache._thread
    for _ in range(10):
        runtime.cache.start()
    assert runtime.cache._thread is thread and runtime.cache.is_alive()
    runtime.cache.stop()
    runtime.cache.join(1)
    assert not runtime.cache.is_alive()


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_invalid_refresh_interval(runtime, value):
    with pytest.raises(ValueError):
        SensitiveRuleCache(runtime.store, interval=value)


def test_invalid_optional_dictionaries_fall_back_to_complete_replacement(runtime):
    from ksc_mem0_server.sensitive.sanitizer import SensitiveSanitizer

    cache = SensitiveRuleCache(
        runtime.store, dictionaries={"districts": "invalid", "banks": {"123": 1}, "vendors": None}
    )
    cache.reload()
    sanitizer = SensitiveSanitizer(cache.dictionaries)
    result = sanitizer.prepare_fields({"text": "110101199003158814"}, cache.snapshot())
    assert result.fields["text"] == "<已脱敏_身份证>"
