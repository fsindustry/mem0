"""大件6 调度开关守卫:profile_enabled/summary_enabled 控制 publisher 入队。"""

from ksc_mem0_server.profile.scheduler import ProfilePublisher
from ksc_mem0_server.summary.scheduler import SummaryPublisher


class _FakeTasks:
    def __init__(self):
        self.due_calls = 0

    def due(self, limit=100):
        self.due_calls += 1
        return [{"user_id": "u1", "strategy_id": "s1", "run_id": "r1"}]


class _FakeQueue:
    def put(self, item):
        return True


class _FakeGate:
    def try_enqueue(self, *a, **k):
        return True

    def mark_done(self, *a, **k):
        pass


def test_profile_publisher_skips_when_disabled():
    tasks = _FakeTasks()
    pub = ProfilePublisher(tasks, _FakeGate(), _FakeQueue(), "p1", enabled_check=lambda: False)
    assert pub.publish_round() == 0
    assert tasks.due_calls == 0  # 未扫 due


def test_profile_publisher_runs_when_enabled():
    tasks = _FakeTasks()
    pub = ProfilePublisher(tasks, _FakeGate(), _FakeQueue(), "p1", enabled_check=lambda: True)
    assert pub.publish_round() == 1
    assert tasks.due_calls == 1


def test_profile_publisher_no_check_means_enabled():
    tasks = _FakeTasks()
    pub = ProfilePublisher(tasks, _FakeGate(), _FakeQueue(), "p1")
    assert pub.publish_round() == 1


def test_summary_publisher_skips_when_disabled():
    tasks = _FakeTasks()
    pub = SummaryPublisher(tasks, _FakeQueue(), "p1", enabled_check=lambda: False)
    assert pub.publish_round() == 0
    assert tasks.due_calls == 0


def test_summary_publisher_runs_when_enabled():
    tasks = _FakeTasks()
    pub = SummaryPublisher(tasks, _FakeQueue(), "p1", enabled_check=lambda: True)
    assert pub.publish_round() == 1
