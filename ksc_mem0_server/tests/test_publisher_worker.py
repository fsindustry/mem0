"""B5 tasks 后台管线接线测试:PublisherWorker 遍历 + lifespan 启动 consumer/publisher worker。真 PG。"""

import threading
from unittest.mock import MagicMock

from ksc_mem0_server.tasks import PublisherWorker
from ksc_mem0_server.runtime import get_registry, reset_registry


def test_publisher_worker_round_once_visits_all_publishers(pg_settings, mock_mem0_factories):
    """round_once 遍历 registry,对每个 runtime 调 4 个 publisher.publish_round。"""
    reset_registry()
    reg = get_registry()
    rt = reg.get_or_create("p1")
    # 用 mock 替换 4 个 publisher,记录调用
    for attr in ("profile_publisher", "summary_publisher", "shared_space_publisher", "digests_publisher"):
        mock_pub = MagicMock()
        mock_pub.publish_round.return_value = 1
        setattr(rt, attr, mock_pub)

    stop = threading.Event()
    worker = PublisherWorker(stop, reg, interval=30.0)
    total = worker.round_once()
    # 4 个 publisher 各返回 1
    assert total == 4
    for attr in ("profile_publisher", "summary_publisher", "shared_space_publisher", "digests_publisher"):
        getattr(rt, attr).publish_round.assert_called_once()
    reg.close_all()
    reset_registry()


def test_publisher_worker_round_once_skips_none_publisher(pg_settings, mock_mem0_factories):
    """publisher 为 None 的属性跳过(不抛错)。"""
    reset_registry()
    reg = get_registry()
    rt = reg.get_or_create("p1")
    rt.shared_space_publisher = None  # 模拟某 publisher 未建
    stop = threading.Event()
    worker = PublisherWorker(stop, reg, interval=30.0)
    # 不抛错(其它 3 个 publisher 真 publish_round,due 空返回 0)
    total = worker.round_once()
    assert total == 0
    reg.close_all()
    reset_registry()


def test_publisher_worker_isolates_publisher_error(pg_settings, mock_mem0_factories):
    """单 publisher publish_round 抛异常不影响其它 publisher。"""
    reset_registry()
    reg = get_registry()
    rt = reg.get_or_create("p1")
    rt.profile_publisher = MagicMock()
    rt.profile_publisher.publish_round.side_effect = RuntimeError("boom")
    rt.summary_publisher = MagicMock()
    rt.summary_publisher.publish_round.return_value = 2
    stop = threading.Event()
    worker = PublisherWorker(stop, reg, interval=30.0)
    total = worker.round_once()
    # profile 抛错(0),summary 返 2,其余真 publisher 返 0
    assert total == 2
    reg.close_all()
    reset_registry()


def test_lifespan_starts_consumer_and_publisher_worker(pg_settings, mock_mem0_factories, monkeypatch):
    """create_app lifespan 启动 consumer + publisher worker,shutdown 干净停止。"""
    from fastapi.testclient import TestClient
    from ksc_mem0_server.app import create_app, _stop_event
    import ksc_mem0_server.app as appmod

    _stop_event.clear()
    app = create_app()
    with TestClient(app):
        # lifespan 进入后 consumer + publisher_worker 已启动
        assert appmod._consumer is not None and appmod._consumer.is_alive()
        assert appmod._publisher_worker is not None and appmod._publisher_worker.is_alive()
        assert appmod._scanner is not None and appmod._scanner.is_alive()
    # lifespan 退出后停止
    assert not (appmod._consumer is not None and appmod._consumer.is_alive())
    assert not (appmod._publisher_worker is not None and appmod._publisher_worker.is_alive())
