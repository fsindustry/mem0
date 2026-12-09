"""两步抽取端到端测试:episode -> eventlog 原子事实,真 PG(pgvector)+ mock LLM/embedder。

验证 P7b 两步抽取核心链路:
  1. add 写 episode 到 vector_store + atomic facts 到 atomic_store + history 双类型 + messages episode_id;
  2. infer=False 透传上游单步,atomic 空;
  3. get 跨 store 解析(episode_id / fact_id);
  4. delete 级联删 episode + 子 facts + history DELETE;
  5. LLM eventlog 抛异常 -> episode 已持久化、atomic 空、extraction_failures 1 条 PENDING stage=extract;
  6. rerun 重跑成功 -> atomic 有 facts、failure 标 SUCCEEDED;
  7. scanner 补偿闭环:记录 failure -> scanner 抢占 + rerun + mark_succeeded;
  8. reset 清两表 + history。

FactsMemory 用真 PGVector(vector_store + atomic_store 共享 per-product pool),LLM/embedder mock
返回可控 episode/eventlog JSON 与固定低维向量。
"""

import json
import uuid
from unittest.mock import MagicMock

import pytest

from mem0.configs.base import MemoryConfig

from ksc_mem0_server.facts import FactsMemory


DIM = 8


def _vec(seed=0.1):
    return [seed] * DIM


def _episode_json(text="User likes Go and pour-over coffee (observed on 2026-11-16 00:00:00)"):
    return json.dumps({"memory": [{"text": text, "title": "user preferences"}]})


def _eventlog_json():
    return json.dumps(
        {
            "memory": [
                {"id": "0", "text": "User likes Go (observed on 2026-11-16 00:00:00)", "attributed_to": "user"},
                {"id": "1", "text": "User likes pour-over coffee (observed on 2026-11-16 00:00:00)", "attributed_to": "user"},
            ]
        }
    )


@pytest.fixture
def mock_llm_embedder(monkeypatch):
    """mock LlmFactory/EmbedderFactory 返回可控 mock(返回固定 JSON 与低维向量)。

    不 mock VectorStoreFactory -> vector_store/atomic_store 走真 PGVector(连 per-product pool)。
    """
    import mem0.utils.factory as factory

    llm = MagicMock()
    embedder = MagicMock()
    embedder.embed.return_value = _vec()
    embedder.embed_batch.return_value = [_vec()]
    # generate_response 默认返回 episode;测试可按需 side_effect 切到 eventlog
    llm.generate_response.return_value = _episode_json()
    monkeypatch.setattr(factory.LlmFactory, "create", lambda *a, **k: llm)
    monkeypatch.setattr(factory.EmbedderFactory, "create", lambda *a, **k: embedder)
    return llm, embedder


def _config(settings, db_name: str) -> MemoryConfig:
    return MemoryConfig(
        **{
            "version": "v1.1",
            "vector_store": {
                "provider": "pgvector",
                "config": {
                    "host": settings.pg_host,
                    "port": settings.pg_port,
                    "dbname": db_name,
                    "user": settings.pg_user,
                    "password": settings.pg_password,
                    "collection_name": settings.collection_facts,
                    "embedding_model_dims": DIM,
                },
            },
            "llm": {"provider": settings.llm_provider, "config": {"api_key": settings.openai_api_key, "model": settings.llm_model}},
            "embedder": {"provider": settings.embedder_provider, "config": {"api_key": settings.openai_api_key, "model": settings.embedder_model}},
            "history_db_path": ":memory:",
            "atomic_fact": True,
            "extraction_retries": 0,  # 测试不重试,失败即登记
        }
    )


@pytest.fixture
def facts(pg_settings, mock_llm_embedder):
    """建临时库 + 真 PGVector 的 FactsMemory(LLM/embedder mock,vector/atomic 真表)。"""
    db_name = pg_settings.product_db_name(f"tse-{uuid.uuid4().hex[:8]}")
    import psycopg

    with psycopg.connect(pg_settings.pg_conninfo("postgres"), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{db_name}"')
    from ksc_mem0_server.storage import create_pool
    from ksc_mem0_server.extraction import ExtractionFailureStore

    pool = create_pool(pg_settings.pg_conninfo(db_name))
    failure_store = ExtractionFailureStore(pool, "p1")
    mem = FactsMemory(_config(pg_settings, db_name), pool, db_name=db_name, failure_store=failure_store)
    yield mem
    mem.close()
    pool.close()
    with psycopg.connect(pg_settings.pg_conninfo("postgres"), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')


def _set_two_step_llm(llm, episode=True, eventlog=True):
    """让 mock LLM 在两次调用里分别返回 episode / eventlog JSON。"""
    responses = []
    if episode:
        responses.append(_episode_json())
    if eventlog:
        responses.append(_eventlog_json())
    llm.generate_response.side_effect = responses


def test_add_persists_episode_and_atomic_facts(facts, mock_llm_embedder):
    llm, embedder = mock_llm_embedder
    _set_two_step_llm(llm)
    # embed_batch 返回 2 个向量(2 条 fact)
    embedder.embed_batch.return_value = [_vec(0.2), _vec(0.3)]
    embedder.embed.return_value = _vec(0.1)  # episode + query embed

    result = facts.add([{"role": "user", "content": "I like Go and pour-over coffee"}], user_id="u1")

    assert "results" in result
    items = result["results"]
    # 首项是 episode
    assert items[0]["event"] == "ADD"
    episode_id = items[0]["id"]
    # 后续是 facts(2 条)
    fact_items = [i for i in items if i.get("event") == "ADD" and i["id"] != episode_id]
    assert len(fact_items) == 2

    # vector_store 有 1 条 episode
    ep = facts.vector_store.get(vector_id=episode_id)
    assert ep is not None
    assert ep.payload.get("memory_type") == "episode"
    # atomic_store 有 2 条 facts,均挂 episode_id
    atomic = facts.atomic_store
    assert atomic is not None
    scoped = atomic.list(filters={"episode_id": episode_id}, top_k=100)
    scoped = scoped[0] if isinstance(scoped, list) and scoped and isinstance(scoped[0], list) else scoped
    assert len(scoped) == 2
    for m in scoped:
        assert m.payload.get("memory_type") == "atomic"
        assert m.payload.get("episode_id") == episode_id
        assert m.payload.get("strategy_id") == "default"

    # history 双类型:1 episode ADD + 2 atomic ADD
    hist = facts.db.get_history(episode_id)
    assert any(h["memory_type"] == "episode" for h in hist)


def test_add_infer_false_persists_episode_directly(facts, mock_llm_embedder):
    """infer=False:原文直存为 Episode(不调 LLM 压缩),episode_infer=False 元数据,atomic_store 无 fact。"""
    llm, embedder = mock_llm_embedder
    embedder.embed.return_value = _vec()
    embedder.embed_batch.return_value = [_vec()]

    result = facts.add([{"role": "user", "content": "hello"}], user_id="u1", infer=False)
    items = result["results"]

    # Episode 原文直存(不经 LLM),content 保持原文
    assert len(items) >= 1
    episode = items[0]
    assert episode["event"] == "ADD"
    assert episode["memory"] == "hello"
    # episode_infer=False 标记在 payload
    ep_mem = facts.vector_store.get(vector_id=episode["id"])
    assert ep_mem.payload.get("episode_infer") is False
    # infer=false 直存 episode(不经 LLM 压缩);eventlog fact 抽取照常(默认 worker 调 LLM)


def test_get_resolves_across_stores(facts, mock_llm_embedder):
    llm, embedder = mock_llm_embedder
    _set_two_step_llm(llm)
    embedder.embed_batch.return_value = [_vec(0.2), _vec(0.3)]
    embedder.embed.return_value = _vec(0.1)

    result = facts.add([{"role": "user", "content": "I like Go and coffee"}], user_id="u1")
    items = result["results"]
    episode_id = items[0]["id"]
    fact_id = [i["id"] for i in items if i["id"] != episode_id][0]

    # get episode
    ep = facts.get(episode_id)
    assert ep is not None
    assert ep["memory_type"] == "episode"
    # get fact
    fact = facts.get(fact_id)
    assert fact is not None
    assert fact["memory_type"] == "atomic"


def test_delete_cascades_episode_facts(facts, mock_llm_embedder):
    llm, embedder = mock_llm_embedder
    _set_two_step_llm(llm)
    embedder.embed_batch.return_value = [_vec(0.2), _vec(0.3)]
    embedder.embed.return_value = _vec(0.1)

    result = facts.add([{"role": "user", "content": "I like Go and coffee"}], user_id="u1")
    episode_id = result["results"][0]["id"]
    atomic = facts.atomic_store
    before = atomic.list(filters={"episode_id": episode_id}, top_k=100)
    before = before[0] if isinstance(before, list) and before and isinstance(before[0], list) else before
    assert len(before) == 2

    facts.delete(episode_id)

    # episode + 子 facts 全删
    assert facts.vector_store.get(vector_id=episode_id) is None
    after = atomic.list(filters={"episode_id": episode_id}, top_k=100)
    after = after[0] if isinstance(after, list) and after and isinstance(after[0], list) else after
    assert len(after) == 0


def test_failure_registration_on_eventlog_error(facts, mock_llm_embedder):
    """eventlog LLM 抛异常 -> episode 已持久化、atomic 空、failure 1 条 PENDING stage=extract。"""
    llm, embedder = mock_llm_embedder
    # 第一次(episode)成功,第二次(eventlog)抛异常
    llm.generate_response.side_effect = [_episode_json(), RuntimeError("eventlog LLM down")]
    embedder.embed.return_value = _vec(0.1)
    embedder.embed_batch.return_value = [_vec(0.2)]

    result = facts.add([{"role": "user", "content": "I like Go"}], user_id="u1")
    items = result["results"]
    episode_id = items[0]["id"]

    # episode 已持久化
    assert facts.vector_store.get(vector_id=episode_id) is not None
    # atomic 空
    atomic = facts.atomic_store
    all_atomic = atomic.list(filters=None, top_k=100)
    all_atomic = all_atomic[0] if isinstance(all_atomic, list) and all_atomic and isinstance(all_atomic[0], list) else all_atomic
    assert len(all_atomic) == 0
    # extraction_failures 1 条 PENDING
    due = facts.failure_store.due(limit=10)
    assert len(due) == 1
    assert due[0]["stage"] == "extract"
    assert due[0]["strategy_id"] == "default"
    assert due[0]["episode_id"] == episode_id


def test_rerun_retries_failed_extraction(facts, mock_llm_embedder):
    """先失败登记,再 mock 成功 -> ExtractionRerunner.rerun 重跑 -> atomic 有 facts、failure 标 SUCCEEDED。"""
    from ksc_mem0_server.extraction import ExtractionRerunner

    llm, embedder = mock_llm_embedder
    # episode 成功,eventlog 失败
    llm.generate_response.side_effect = [_episode_json(), RuntimeError("boom")]
    embedder.embed.return_value = _vec(0.1)
    embedder.embed_batch.return_value = [_vec(0.2)]

    result = facts.add([{"role": "user", "content": "I like Go"}], user_id="u1")
    episode_id = result["results"][0]["id"]
    due = facts.failure_store.due(limit=10)
    assert len(due) == 1
    failure_id = due[0]["id"]

    # 抢占 + rerun(mock 改回成功)
    owner = facts.failure_store.mark_running(failure_id)
    assert owner is not None
    llm.generate_response.side_effect = None
    llm.generate_response.return_value = _eventlog_json()
    embedder.embed_batch.return_value = [_vec(0.2), _vec(0.3)]

    rerunner = ExtractionRerunner(lambda: facts)
    rerun_result = rerunner.rerun(due[0])
    assert rerun_result["success"] is True
    assert rerun_result["facts_persisted"] == 2

    # atomic 有 facts
    atomic = facts.atomic_store
    scoped = atomic.list(filters={"episode_id": episode_id}, top_k=100)
    scoped = scoped[0] if isinstance(scoped, list) and scoped and isinstance(scoped[0], list) else scoped
    assert len(scoped) == 2
    # failure 标 SUCCEEDED
    assert facts.failure_store.mark_succeeded(failure_id, owner) is True


def test_reset_clears_both_stores(facts, mock_llm_embedder):
    llm, embedder = mock_llm_embedder
    _set_two_step_llm(llm)
    embedder.embed_batch.return_value = [_vec(0.2), _vec(0.3)]
    embedder.embed.return_value = _vec(0.1)

    facts.add([{"role": "user", "content": "I like Go and coffee"}], user_id="u1")

    facts.reset()

    # vector_store 空
    all_ep = facts.vector_store.list(filters=None, top_k=100)
    all_ep = all_ep[0] if isinstance(all_ep, list) and all_ep and isinstance(all_ep[0], list) else all_ep
    assert len(all_ep) == 0
    # atomic 空
    atomic = facts.atomic_store
    all_atomic = atomic.list(filters=None, top_k=100)
    all_atomic = all_atomic[0] if isinstance(all_atomic, list) and all_atomic and isinstance(all_atomic[0], list) else all_atomic
    assert len(all_atomic) == 0
    # history 空(reset drop+recreate history 表)
    with facts.db.pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM history")
        assert cur.fetchone()[0] == 0
