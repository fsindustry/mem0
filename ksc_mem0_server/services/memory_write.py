"""Application write services shared by versioned HTTP adapters.

迁移自 mem0_3 services/memory_write.py。feat 的 live 路径用 api/memories.py 直接调
runtime.sensitive.prepare_fields(per-product),此 shim 仅供 sensitive 算法测试复用
(测试通过 conftest monkeypatch 全局 _RUNTIME)。依赖 sensitive.prepare_http + observer.observation_scope。
"""

from ksc_mem0_server.sensitive import prepare_http
from ksc_mem0_server.sensitive.observer import observation_scope


class MemoryWriteService:
    @staticmethod
    def add(memory, messages, params, *, mode="sync", task_manager=None, entity_ids=None):
        scope = entity_ids or {k: params.get(k) for k in ("user_id", "agent_id", "run_id")}
        fields = {"messages": messages}
        for key in ("metadata", "prompt"):
            if key in params:
                fields[key] = params[key]
        prepared = prepare_http(fields, source="v3" if mode == "async" else "v1", scope=scope)
        kwargs = {**params, **prepared.fields}
        with observation_scope(prepared.observer):
            if mode == "async":
                return task_manager.submit(
                    memory.add,
                    **kwargs,
                    event_type="ADD",
                    payload={"messages": kwargs["messages"], **scope},
                    task_metadata={k: scope.get(k) for k in ("user_id", "agent_id")},
                )
            result = memory.add(**kwargs)
            if prepared.observer:
                prepared.observer.result(
                    result,
                    "episode"
                    if getattr(memory, "_atomic_fact_enabled", False)
                    else "raw",
                )
            return result
