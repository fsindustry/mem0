"""ProfileTaskStore.policies() 默认策略 prompt 解析（durable 路径）。

覆盖 profile_default_strategy 配置语义：
  - 空 → default 项 prompt 为空串（内置）；
  - 非空且策略存在 → default 项 prompt 取该策略（委托 ProfileStrategyStore.get_default_strategy_prompt）；
  - 非空但查不到 / 类型非 profile / 异常 → get_default_strategy_prompt 返回 None，回退空串；
  - memory_provider / profile_strategy_store 未注入 → 空 prompt（启动期降级）。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from ksc_mem0_server.profile.task_store import ProfileTaskStore


def _task_store(strategy_store=None, memory_provider=None, profile_strategy_store=None):
    """构造 ProfileTaskStore（mock pool，跳过 ensure_schema）。

    strategy_store / memory_provider / profile_strategy_store 注入控制 policies() 行为。
    """
    pool = MagicMock()
    store = ProfileTaskStore.__new__(ProfileTaskStore)
    store.pool = pool
    store.product_id = "p"
    store.state = "profile_state_p"
    store.events = "profile_change_events_p"
    store.runs = "profile_review_runs_p"
    store.strategies = "mem0_strategies_p"
    store.lease_seconds = 30
    store.retry_limit = 10
    store.strategy_store = strategy_store
    store.memory_provider = memory_provider
    store.profile_strategy_store = profile_strategy_store
    return store


def _memory_provider(default_strategy=""):
    memory = MagicMock()
    memory.config = SimpleNamespace(profile_default_strategy=default_strategy)
    return lambda: memory


def _strategy_store_with_enabled(enabled_rows=None):
    """strategy_store mock，get_enabled_strategies_by_type 返回自定义策略行。"""
    strategy_store = MagicMock()
    strategy_store.get_enabled_strategies_by_type.return_value = enabled_rows or []
    return strategy_store


def _profile_strategy_store(get_default_prompt_return=None):
    """profile_strategy_store mock，get_default_strategy_prompt 返回指定值。"""
    pss = MagicMock()
    pss.get_default_strategy_prompt.return_value = get_default_prompt_return
    return pss


class TestPoliciesDefaultPrompt:
    def test_empty_config_uses_builtin_empty_prompt(self):
        """profile_default_strategy 空 → default prompt 为空串，不调 get_default_strategy_prompt。"""
        strategy_store = _strategy_store_with_enabled()
        pss = _profile_strategy_store()
        store = _task_store(strategy_store, _memory_provider(""), pss)
        policies = store.policies()
        assert policies["default"] == {"name": "default", "prompt": ""}
        pss.get_default_strategy_prompt.assert_not_called()

    def test_nonempty_config_uses_referenced_prompt(self):
        """非空且策略存在 → default name+prompt 取该策略（委托 get_default_strategy_prompt）。"""
        strategy_store = _strategy_store_with_enabled()
        pss = _profile_strategy_store(("vip", "focus on vip"))
        store = _task_store(strategy_store, _memory_provider("uuid-vip"), pss)
        policies = store.policies()
        assert policies["default"] == {"name": "vip", "prompt": "focus on vip"}
        pss.get_default_strategy_prompt.assert_called_once_with("uuid-vip")

    def test_nonempty_but_not_found_falls_back_default(self):
        """非空但 get_default_strategy_prompt 返回 None → default name+prompt 回退 ("default", "")。"""
        strategy_store = _strategy_store_with_enabled()
        pss = _profile_strategy_store(None)
        store = _task_store(strategy_store, _memory_provider("uuid-missing"), pss)
        policies = store.policies()
        assert policies["default"] == {"name": "default", "prompt": ""}

    def test_memory_provider_none_uses_builtin_default(self):
        """memory_provider 未注入（启动期 Memory 未就绪）→ ("default", "")。"""
        strategy_store = _strategy_store_with_enabled()
        pss = _profile_strategy_store()
        store = _task_store(strategy_store, memory_provider=None, profile_strategy_store=pss)
        policies = store.policies()
        assert policies["default"] == {"name": "default", "prompt": ""}
        pss.get_default_strategy_prompt.assert_not_called()

    def test_profile_strategy_store_none_uses_builtin_default(self):
        """profile_strategy_store 未注入 → ("default", "")（不抛异常）。"""
        strategy_store = _strategy_store_with_enabled()
        store = _task_store(strategy_store, _memory_provider("uuid-vip"), profile_strategy_store=None)
        policies = store.policies()
        assert policies["default"] == {"name": "default", "prompt": ""}

    def test_custom_strategies_unaffected(self):
        """自定义策略（status=1）仍走 get_enabled_strategies_by_type，不受 default 配置影响。"""
        strategy_store = _strategy_store_with_enabled([
            {"strategy_id": "uuid-a", "name": "a", "prompt": "a-prompt"},
        ])
        pss = _profile_strategy_store(("vip", "vip-prompt"))
        store = _task_store(strategy_store, _memory_provider("uuid-vip"), pss)
        policies = store.policies()
        assert policies["default"] == {"name": "vip", "prompt": "vip-prompt"}
        assert policies["uuid-a"] == {"name": "a", "prompt": "a-prompt"}

    def test_passes_through_name_and_prompt(self):
        """get_default_strategy_prompt 返回的 name+prompt 透传到 policies default 项（已 strip）。"""
        strategy_store = _strategy_store_with_enabled()
        pss = _profile_strategy_store(("vip", "padded"))
        store = _task_store(strategy_store, _memory_provider("u"), pss)
        assert store.policies()["default"] == {"name": "vip", "prompt": "padded"}
