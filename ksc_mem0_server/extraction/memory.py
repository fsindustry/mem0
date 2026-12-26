"""_KscMemoryMixin:两步抽取(episode -> eventlog 原子事实)的私有 _do_* 方法集合。

迁移自参考库 mem0_ext/memory.py(release-v2.3, MySQL+Milvus),裁剪为 feat(PG+pgvector)
单库同步路径。FactsMemory(_KscMemoryMixin, Memory) 继承本 mixin,override 上游
_add_to_vector_store/get/delete/delete_all/reset 为两步行为。

存储分层:vector_store=episode(主库),atomic_store=fact({collection}_atomic,pgvector)。
episode_id/strategy_id/memory_type/raw_input/text_lemmatized 塞 payload JSONB
(feat PGVector insert 不接受 episode_id/raw_input/timeout kwargs)。

移除:entity linking、search_scope 分流(search/get_all 用上游)、update 重抽、
_merge_recent_atomic_facts、afterturn、custom_instructions property、KscAsyncMemory、
metrics/token_metrics/sensitive、逐 IO timeout(psycopg3 pool 级)、EventLogExtractScheduler。
"""

import hashlib
import json
import logging
import time
import uuid
from copy import deepcopy
from datetime import datetime, timezone

from .pipeline import ExtractionPipeline, PipelineContext
from .prompts import EPISODE_EXTRACTION_PROMPT, EVENTLOG_EXTRACTION_PROMPT
from .prompt_builder import generate_episode_extraction_prompt, generate_eventlog_extraction_prompt

from mem0.configs.base import MemoryItem
from mem0.configs.prompts import AGENT_CONTEXT_SUFFIX
from mem0.memory.main import Memory, _normalize_iso_timestamp_to_utc
from mem0.memory.utils import extract_json, remove_code_blocks
from mem0.utils.lemmatization import lemmatize_for_bm25

from ..vectors import create_pgvector

logger = logging.getLogger(__name__)

PROMOTED_PAYLOAD_KEYS = ["user_id", "agent_id", "run_id", "actor_id", "role"]

CORE_AND_PROMOTED_KEYS = frozenset(
    {
        "data", "text", "hash", "md5", "created_at", "updated_at", "id",
        "attributed_to", "memory_type",
        "episode_id",
        "sensitive_record_id",
        "strategy_id", "strategy_type", "strategy_name",
        "text_lemmatized",
        "raw_input",
        *PROMOTED_PAYLOAD_KEYS,
    }
)

EMPTY_RESULT_REASONS = frozenset({"NO_MEANINGFUL_CONTENT", "NO_VALID_FACT", "ALL_DUPLICATE", "LLM_EXCEPTION", "UNKNOWN"})
RETRYABLE_EMPTY_RESULT_REASONS = frozenset({"LLM_EXCEPTION", "UNKNOWN"})

_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 30.0


class ExtractionDependencyError(RuntimeError):
    """LLM 或 Embedding 调用重试耗尽。"""

    def __init__(self, dependency: str, message: str) -> None:
        super().__init__(message)
        self.dependency = dependency


def _retry_backoff(initial_delay: float, attempt: int) -> float:
    """指数退避:initial_delay * 2^attempt,上限 _MAX_BACKOFF。"""
    return min(initial_delay * (2**attempt), _MAX_BACKOFF)


def _run_with_retries(operation_name: str, max_retries: int, func, *args, **kwargs):
    """带重试调用(embedding 用)。最后一次失败抛 ExtractionDependencyError。"""
    last_exc = None
    for attempt in range(max(1, max_retries + 1)):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_exc = e
            if attempt < max_retries:
                logger.warning("[memory] %s attempt %d failed: %s", operation_name, attempt + 1, e)
                time.sleep(_retry_backoff(_INITIAL_BACKOFF, attempt))
    raise ExtractionDependencyError("embedding", f"{operation_name} failed after {max_retries + 1} attempts") from last_exc


def _format_memory_result(memory_id, payload, score=None, memory_type=None):
    """把 vector-store payload 转成 API 返回 dict。"""
    exclude_score = {"score"} if score is None else set()
    item = MemoryItem(
        id=memory_id,
        memory=payload.get("data", ""),
        hash=payload.get("hash"),
        created_at=payload.get("created_at"),
        updated_at=payload.get("updated_at"),
        score=score,
    ).model_dump(exclude_none=True, exclude=exclude_score)
    if memory_type is not None:
        item["memory_type"] = memory_type
    for key in PROMOTED_PAYLOAD_KEYS:
        if key in payload:
            item[key] = payload[key]
    additional = {k: v for k, v in payload.items() if k not in CORE_AND_PROMOTED_KEYS}
    if additional:
        existing = item.get("metadata") or {}
        existing.update(additional)
        item["metadata"] = existing
    return item


def _session_filters(filters):
    """从 filters 提取 user_id/agent_id/run_id,供 vector-store 过滤。"""
    return {k: v for k, v in filters.items() if k in ("user_id", "agent_id", "run_id") and v}


def _flatten_list(result):
    """归一化 vector-store .list() 返回:部分 provider 返回 [list],取 [0]。"""
    if isinstance(result, (list, tuple)) and result and isinstance(result[0], list):
        return result[0]
    return result


def _list_for_deletion(store, filters, top_k):
    """优先用 list_for_deletion,否则 store.list。"""
    list_records = getattr(store, "list_for_deletion", None)
    if not callable(list_records):
        list_records = store.list
    return list_records(filters=filters, top_k=top_k)


def _parse_llm_json(text, key):
    """解析 LLM JSON 响应:直接 parse -> extract_json -> None。"""
    if not text or not text.strip():
        return None
    for attempt in (text, extract_json(text)):
        if attempt is None:
            continue
        try:
            parsed = json.loads(attempt, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        except Exception as e:
            logger.error("Error parsing LLM response for key '%s': %s", key, e)
            continue
        if key in parsed:
            return parsed[key]
        return []
    return None


def _normalize_extracted_memories(extracted):
    """把 LLM 提取的 memory 数组归一化为 list[dict],保证 .get('text') 安全。"""
    if not isinstance(extracted, list):
        if extracted:
            logger.warning("_normalize_extracted_memories: extracted 非 list (type=%s),整批丢弃。", type(extracted).__name__)
        return []
    normalized = []
    seen_texts = set()
    for item in extracted:
        if isinstance(item, dict):
            text = item.get("text")
        elif isinstance(item, str):
            text = item
        else:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        if text in seen_texts:
            continue
        seen_texts.add(text)
        normalized.append(item if isinstance(item, dict) else {"text": text})
    return normalized


def _parse_empty_result(text):
    """解析 LLM 返回空 memory 列表时的 reason/detail。"""
    for attempt in (text, extract_json(text)):
        if attempt is None:
            continue
        try:
            parsed = json.loads(attempt, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict) or parsed.get("memory") != []:
            return None, None
        reason = parsed.get("empty_reason")
        detail = parsed.get("empty_reason_detail")
        normalized_detail = detail.strip() if isinstance(detail, str) else ""
        if isinstance(reason, str):
            normalized_reason = reason.strip().upper()
            if normalized_reason in EMPTY_RESULT_REASONS:
                return normalized_reason, normalized_detail
        return "UNKNOWN", normalized_detail
    return "UNKNOWN", ""


def _config_get(cfg, key):
    """从 dict 或 pydantic provider config 对象取键值。"""
    if cfg is None:
        return None
    if isinstance(cfg, dict):
        return cfg.get(key)
    return getattr(cfg, key, None)


def _format_observation_date(timestamp):
    """observation_timestamp(ISO,可能带 +00:00) -> 'YYYY-MM-DD HH:MM:SS'(本地时区,无后缀)。

    与 prompt_builder._resolve_dates 口径一致(LLM 据此解析相对时间)。
    """
    if not timestamp:
        return timestamp
    try:
        parsed = datetime.fromisoformat(str(timestamp))
    except ValueError:
        return timestamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")


class _KscMemoryMixin:
    """两步抽取的私有 _do_* 方法集合。FactsMemory(_KscMemoryMixin, Memory) 继承。

    FactsMemory.__init__ 在 super().__init__(config) 后调 self._ksc_init()。
    所需注入属性(由 FactsMemory 在 _ksc_init 前赋值):
      self._db_name / self._history_pool / self.extraction_pool /
      self.failure_store / self.strategy_store
    """

    # --- 初始化 ---
    def _ksc_init(self) -> None:
        """初始化两步抽取扩展属性。由 FactsMemory.__init__ 在 super().__init__ 后调用。

        此时 self.config / self.vector_store / self.llm / self.embedding_model /
        self.db / self.collection_name 已由上游 Memory.__init__ 建好。
        """
        self._atomic_fact_enabled = self.config.atomic_fact
        self._search_scope = self.config.search_scope
        self._atomic_store = None
        # extraction_pool / failure_store / strategy_store 由 FactsMemory 注入;此处仅确保属性存在
        if not hasattr(self, "extraction_pool"):
            self.extraction_pool = None
        if not hasattr(self, "failure_store"):
            self.failure_store = None
        if not hasattr(self, "strategy_store"):
            self.strategy_store = None

        if self._search_scope not in ("episode", "atomic", "all"):
            logger.warning("[_ksc_init] SEARCH_SCOPE=%r invalid, falling back to 'episode'", self._search_scope)
            self._search_scope = "episode"
        if not self._atomic_fact_enabled and self._search_scope != "episode":
            self._search_scope = "episode"

        if self._atomic_fact_enabled:
            try:
                self._get_or_create_store("_atomic_store", "atomic")
            except Exception:
                logger.exception("[_ksc_init] atomic_store creation failed")

    def _get_or_create_store(self, attr_name, suffix):
        """惰性创建辅助 PGVector store(atomic 用 suffix='atomic')。"""
        store = getattr(self, attr_name, None)
        if store is None:
            dims = self._embedding_dims()
            collection = f"{self.collection_name}_{suffix}"
            store = create_pgvector(self._db_name, collection, dims, self._history_pool)
            setattr(self, attr_name, store)
        return store

    def _embedding_dims(self) -> int:
        """取 embedding 维度:优先 vector_store config(与 episode 主库一致),回退 embedder config,再回退 embedding_model。

        config 可能是 dict 或 pydantic provider config 对象(PGVectorConfig),故用 getattr 兼容两者。
        """
        vs_cfg = self.config.vector_store.config
        dims = _config_get(vs_cfg, "embedding_model_dims")
        if not dims:
            dims = _config_get(self.config.embedder.config, "embedding_model_dims")
        if not dims:
            dims = getattr(getattr(self.embedding_model, "config", None), "embedding_dims", None)
        return int(dims or 1536)

    @property
    def atomic_store(self):
        """atomic_fact 关闭返 None;否则惰性 _get_or_create_store('atomic')。"""
        if not self._atomic_fact_enabled:
            return None
        return self._get_or_create_store("_atomic_store", "atomic")

    # --- LLM 提取 ---
    def _llm_extract(self, system_prompt, user_prompt):
        """共享 LLM JSON 提取调用,返回 raw_text(已 remove_code_blocks)。"""
        response = self.llm.generate_response(
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            response_format={"type": "json_object"},
        )
        return remove_code_blocks(response)

    def _llm_extract_with_retries(self, operation_name, system_prompt, user_prompt, extra_keys=None):
        """LLM 提取重试包装。返回 (memories, empty_reason, extra_dict)。

        LLM 调用/解析失败重试耗尽 raise ExtractionDependencyError;非重试空结果返回 ([], reason, {})。
        """
        max_retries = max(0, int(self.config.extraction_retries))
        retry_empty_extraction = self.config.retry_empty_extraction
        extra_keys = list(extra_keys) if extra_keys else []

        for attempt in range(max_retries + 1):
            last_error = None
            try:
                raw = self._llm_extract(system_prompt, user_prompt)
            except Exception as e:
                last_error = e
                raw = None

            if not raw:
                if attempt < max_retries:
                    logger.warning("%s failed, retrying (%s/%s)", operation_name, attempt + 1, max_retries + 1)
                    time.sleep(_retry_backoff(_INITIAL_BACKOFF, attempt))
                    continue
                message = f"{operation_name} failed after {max_retries + 1} attempt(s)"
                if last_error is not None:
                    message = f"{message}: {last_error}"
                    raise ExtractionDependencyError("llm", message) from last_error
                raise ExtractionDependencyError("llm", message)

            extracted = _parse_llm_json(raw, "memory")
            if extracted is None:
                if attempt < max_retries:
                    logger.warning("Error parsing %s response, retrying (%s/%s)", operation_name, attempt + 1, max_retries + 1)
                    time.sleep(_retry_backoff(_INITIAL_BACKOFF, attempt))
                    continue
                raise ExtractionDependencyError("llm", f"Invalid {operation_name} response after {max_retries + 1} attempt(s)")

            extra_dict = {k: _parse_llm_json(raw, k) for k in extra_keys}

            if extracted == []:
                if not retry_empty_extraction:
                    empty_reason, _detail = _parse_empty_result(raw)
                    return extracted, empty_reason, extra_dict
                empty_reason, _detail = _parse_empty_result(raw)
                if empty_reason is not None and empty_reason not in RETRYABLE_EMPTY_RESULT_REASONS:
                    return extracted, empty_reason, extra_dict
                if attempt < max_retries:
                    time.sleep(_retry_backoff(_INITIAL_BACKOFF, attempt))
                    continue
                raise ExtractionDependencyError("llm", f"{operation_name} returned unresolved empty result after retries")

            return extracted, None, extra_dict

        raise ExtractionDependencyError("llm", f"{operation_name} exhausted without a result")

    def _extract_episode(self, parsed_messages, last_messages, is_agent_scoped, custom_instr, observation_date, session_summary=""):
        """Step 2a:从对话提取 Episode。返回 extracted_memories(list[dict])或空。"""
        system_prompt = EPISODE_EXTRACTION_PROMPT
        if is_agent_scoped:
            system_prompt += AGENT_CONTEXT_SUFFIX
        user_prompt = generate_episode_extraction_prompt(
            new_messages=parsed_messages,
            last_k_messages=last_messages,
            custom_instructions=custom_instr,
            observation_date=observation_date,
            use_input_language=True,
            session_summary=session_summary,
        )
        result, _empty_reason, _ = self._llm_extract_with_retries("Episode extraction", system_prompt, user_prompt)
        return result

    def _extract_eventlog(self, episode_text, episode_id, existing_memories, is_agent_scoped, custom_instr, observation_date, system_prompt=None):
        """Step 2b:从 Episode 提取原子事实。返回 _normalize_extracted_memories(result)。"""
        system_prompt = system_prompt or EVENTLOG_EXTRACTION_PROMPT
        if is_agent_scoped:
            system_prompt += AGENT_CONTEXT_SUFFIX
        user_prompt = generate_eventlog_extraction_prompt(
            episode_content=episode_text,
            episode_id=episode_id,
            existing_memories=existing_memories,
            custom_instructions=custom_instr,
            observation_date=observation_date,
            use_input_language=True,
        )
        result, _empty_reason, _ = self._llm_extract_with_retries("EventLog extraction", system_prompt, user_prompt)
        return _normalize_extracted_memories(result)

    # --- payload 构造 ---
    def _build_memory_payload(self, text, base_metadata, memory_type):
        """共享 payload 构造器。text_lemmatized 供 PGVector keyword_search。"""
        payload = deepcopy(base_metadata)
        payload["data"] = text
        payload["text"] = text
        payload["hash"] = hashlib.md5(text.encode()).hexdigest()
        payload["md5"] = payload["hash"]
        payload["memory_type"] = memory_type
        # relevance 只能由 _build_fact_records 根据 LLM 输出写入,禁止调用方伪造。
        payload.pop("relevance", None)
        # Server-owned association, never caller-provided metadata or a field
        # inherited by derived Facts. Updates bind their current input.
        payload.pop("sensitive_record_id", None)
        # Server-owned Episode creation provenance; never inherit it into Facts
        # or accept a caller's claim about how the Episode was generated.
        payload.pop("episode_infer", None)
        if memory_type == "episode":
            from ..sensitive.observer import current_observation

            observer = current_observation()
            if observer is not None:
                payload["sensitive_record_id"] = observer.record_id
        if "created_at" not in payload:
            payload["created_at"] = datetime.now(timezone.utc).isoformat()
        payload["updated_at"] = payload["created_at"]
        try:
            payload["text_lemmatized"] = lemmatize_for_bm25(text)
        except Exception:
            logger.debug("lemmatize_for_bm25 failed, text_lemmatized omitted")
        return payload

    @staticmethod
    def _mark_episode_strategy(payload):
        """标记 Episode 系统内置策略归属:strategy_id='default'/strategy_type='episode'。"""
        payload["strategy_id"] = "default"
        payload["strategy_type"] = "episode"
        payload["strategy_name"] = "default"
        return payload

    # --- 持久化 ---
    def _persist_episode(self, episode_data, metadata, episode_embedding, raw_input=None, *, infer=True):
        """持久化 Episode 到 vector_store + history。返回 (episode_id, episode_text)。

        PGVector 适配:剥离 raw_input kwarg(store_raw_input 时塞 payload),insert 不传。
        infer 记录进 episode_infer 元数据,标识 Episode 是否经 LLM 推理生成。
        """
        if isinstance(episode_data, list) and episode_data:
            episode_text = episode_data[0].get("text", "")
        else:
            episode_text = ""
        episode_id = str(uuid.uuid4())
        episode_metadata = self._mark_episode_strategy(self._build_memory_payload(episode_text, metadata, "episode"))
        episode_metadata["episode_infer"] = bool(infer)
        if self.config.store_raw_input and raw_input:
            episode_metadata["raw_input"] = raw_input

        try:
            self.vector_store.insert(vectors=[episode_embedding], ids=[episode_id], payloads=[episode_metadata])
        except Exception as e:
            try:
                self.vector_store.delete(vector_id=episode_id)
            except Exception:
                logger.exception("Failed to roll back episode after insert failure: %s", episode_id)
            raise RuntimeError(f"Failed to persist episode {episode_id}") from e

        try:
            self.db.add_history(
                episode_id, None, episode_text, "ADD",
                created_at=episode_metadata.get("created_at"),
                memory_type="episode",
                strategy_id=episode_metadata.get("strategy_id", "default"),
                user_id=episode_metadata.get("user_id"),
                agent_id=episode_metadata.get("agent_id"),
                run_id=episode_metadata.get("run_id"),
                actor_id=episode_metadata.get("actor_id"),
                role=episode_metadata.get("role"),
            )
        except Exception as e:
            try:
                self.vector_store.delete(vector_id=episode_id)
            except Exception:
                logger.exception("Failed to roll back episode after history failure: %s", episode_id)
            raise RuntimeError(f"Failed to persist episode history {episode_id}") from e

        # 关联 Episode 到当前脱敏记录(若有):补偿重跑时通过 restore_observation 恢复 ContextVar。
        from ..sensitive.observer import observe_targets

        observe_targets([{"memory_id": episode_id, "memory_type": "episode", "text": episode_text}])

        return episode_id, episode_text

    def _build_fact_records(self, extracted_memories, metadata, existing_results, embed_map, episode_id, strategy_id="default", strategy_name="", extra_hashes=None, relevance_fields=()):
        """构建去重后的 fact records。返回 list[(memory_id, text, embedding, payload)]。

        PGVector 适配:episode_id 入 payload(级联删除 + 检索依赖),insert 不传 kwarg。
        relevance_fields: 当前策略启用相关性字段快照;为空表示不写 relevance。
        """
        existing_hashes = set()
        for mem in existing_results:
            h = mem.payload.get("hash") if mem.payload else None
            if h:
                existing_hashes.add(h)
        if extra_hashes:
            existing_hashes |= extra_hashes

        enabled_keys = frozenset(field.key for field in relevance_fields)
        field_ids = {field.key: field.field_id for field in relevance_fields}

        records = []
        seen_hashes = set()
        for mem in extracted_memories:
            text = mem.get("text")
            if not text or text not in embed_map:
                continue
            mem_hash = hashlib.md5(text.encode()).hexdigest()
            if mem_hash in existing_hashes or mem_hash in seen_hashes:
                continue
            seen_hashes.add(mem_hash)

            mem_metadata = self._build_memory_payload(text, metadata, "atomic")
            if mem.get("attributed_to"):
                mem_metadata["attributed_to"] = mem["attributed_to"]
            mem_metadata["strategy_id"] = strategy_id
            mem_metadata["strategy_type"] = "fact"
            mem_metadata["strategy_name"] = strategy_name
            mem_metadata["episode_id"] = episode_id
            # relevance:按 LLM 输出的 mem["relevance"] 打分写入 payload
            if enabled_keys:
                try:
                    from ..relevance import normalize_memory_relevance, build_relevance_payload

                    normalized = normalize_memory_relevance(mem.get("relevance"), enabled_keys)
                    if normalized:
                        mem_metadata["relevance"] = build_relevance_payload(normalized, field_ids, strategy_id)
                except Exception:
                    logger.debug("[relevance] failed to build payload, fact kept without relevance")
            records.append((str(uuid.uuid4()), text, embed_map[text], mem_metadata))
        return records

    def _persist_facts(self, records, episode_id):
        """批量持久化 facts 到 atomic_store + history。批量失败逐条降级,persist_errors 非空 raise。

        PGVector 适配:剥离 episode_id/timeout kwargs(episode_id 已在 payload)。
        """
        all_vectors = [r[2] for r in records]
        all_ids = [r[0] for r in records]
        all_payloads = [r[3] for r in records]
        persisted_ids = set()
        persist_errors = []

        try:
            self.atomic_store.insert(vectors=all_vectors, ids=all_ids, payloads=all_payloads)
            persisted_ids.update(all_ids)
        except Exception as batch_error:
            for mid, vec, pay in zip(all_ids, all_vectors, all_payloads):
                try:
                    self.atomic_store.insert(vectors=[vec], ids=[mid], payloads=[pay])
                    persisted_ids.add(mid)
                except Exception as e:
                    logger.error("Failed to insert memory %s: %s", mid, e)
                    persist_errors.append((mid, e))
            if not persist_errors:
                logger.info("Fact batch insert failed but all individual retries succeeded episode_id=%s: %s", episode_id, batch_error)

        history_records = [
            {
                "memory_id": r[0],
                "old_memory": None,
                "new_memory": r[1],
                "event": "ADD",
                "created_at": r[3].get("created_at"),
                "is_deleted": 0,
                "memory_type": "atomic",
                "strategy_id": r[3].get("strategy_id"),
                "user_id": r[3].get("user_id"),
                "agent_id": r[3].get("agent_id"),
                "run_id": r[3].get("run_id"),
                "actor_id": r[3].get("actor_id"),
                "role": r[3].get("role"),
            }
            for r in records
            if r[0] in persisted_ids
        ]
        if history_records:
            try:
                self.db.batch_add_history(history_records)
            except Exception:
                for hr in history_records:
                    try:
                        self.db.add_history(
                            hr["memory_id"], None, hr["new_memory"], "ADD",
                            created_at=hr.get("created_at"),
                            memory_type=hr.get("memory_type"),
                            strategy_id=hr.get("strategy_id"),
                            user_id=hr.get("user_id"),
                            agent_id=hr.get("agent_id"),
                            run_id=hr.get("run_id"),
                            actor_id=hr.get("actor_id"),
                            role=hr.get("role"),
                        )
                    except Exception as e:
                        logger.error("Failed to add history for %s: %s", hr["memory_id"], e)

        # 关联已持久化 facts 到当前脱敏记录(若有):补偿重跑时恢复 ContextVar 后此处关联。
        if persisted_ids:
            from ..sensitive.observer import observe_targets

            observe_targets(
                [
                    {"memory_id": r[0], "memory_type": "fact", "text": r[1]}
                    for r in records
                    if r[0] in persisted_ids
                ]
            )

        if persist_errors:
            failed_ids = ",".join(mid for mid, _ in persist_errors)
            raise RuntimeError(f"Failed to persist {len(persist_errors)} fact(s) for episode {episode_id}: {failed_ids}") from persist_errors[0][1]

    def _retrieve_existing_facts(self, query_text, filters, strategy_id="default", query_embedding=None):
        """检索同一策略下与 Episode 相似的 EventLog。返回 (existing_results, existing_memories)。"""
        search_filters = _session_filters(filters)
        search_filters["strategy_id"] = strategy_id
        if query_embedding is None:
            query_embedding = _run_with_retries(
                "Query embedding generation", max(0, int(self.config.extraction_retries)), self.embedding_model.embed, query_text, "search"
            )
        existing_results = self.atomic_store.search(query=query_text, vectors=query_embedding, top_k=10, filters=search_filters)
        existing_memories = [{"id": str(idx), "text": mem.payload.get("data", "")} for idx, mem in enumerate(existing_results)]
        return existing_results, existing_memories

    def _batch_embed_texts(self, extracted_memories):
        """批量 embed 所有 memory text,返回 dict[text -> embedding]。全失败 raise ExtractionDependencyError。"""
        mem_texts = [m.get("text", "") for m in extracted_memories if m.get("text")]
        try:
            mem_embeddings = _run_with_retries(
                "Batch embedding generation", max(0, int(self.config.extraction_retries)), self.embedding_model.embed_batch, mem_texts, "add"
            )
            if len(mem_embeddings) != len(mem_texts):
                raise ValueError("Embedding result count does not match input count")
            return dict(zip(mem_texts, mem_embeddings))
        except Exception:
            embed_map = {}
            errors = []
            for text in mem_texts:
                try:
                    embed_map[text] = _run_with_retries(
                        "Embedding generation", max(0, int(self.config.extraction_retries)), self.embedding_model.embed, text, "add"
                    )
                except Exception as e:
                    logger.warning("Failed to embed memory text: %s", e)
                    errors.append(e)
            if errors:
                raise ExtractionDependencyError("embedding", f"Failed to embed {len(errors)} memory text(s)") from errors[-1]
            return embed_map

    # --- add override 逻辑体 ---
    def _do_add_to_vector_store(self, messages, metadata, filters, infer, observation_date=None, prompt=None):
        """两步抽取 add 逻辑体(FactsMemory._add_to_vector_store 调用)。

        atomic_fact 关闭 -> 上游单步;开启时 infer 只控制 Episode 是否调 LLM(原文直存),
        持久化及后续 Fact 流程照常。finally:db.save_messages(episode_id)。
        返回 list[{id,memory,event:'ADD'}]。
        """
        custom_instr = prompt or self.config.custom_instructions
        ctx = PipelineContext(
            messages=messages,
            metadata=metadata,
            filters=filters,
            observation_date=observation_date,
            custom_instr=custom_instr,
            failure_store=getattr(self, "failure_store", None),
            infer=infer,
        )
        try:
            return ExtractionPipeline(self).run_sync(ctx, wait_for_completion=True)
        finally:
            try:
                self.db.save_messages(messages, ctx.session_scope, episode_id=ctx.episode_id)
            except Exception:
                logger.exception("[_do_add_to_vector_store] save_messages failed (ignored)")

    # --- get / delete / delete_all / reset ---
    def _resolve_store(self, memory_id):
        """跨 store 按 ID 查找 memory。返回 (memory, memory_type) 或 (None, None)。"""
        memory = self.vector_store.get(vector_id=memory_id)
        if memory is not None:
            return memory, "episode"
        if self._atomic_fact_enabled:
            memory = self.atomic_store.get(vector_id=memory_id)
            if memory is not None:
                return memory, "atomic"
        return None, None

    def _do_get(self, memory_id):
        """跨 store 获取单条 memory。"""
        memory, memory_type = self._resolve_store(memory_id)
        if memory is None:
            return None
        return _format_memory_result(memory.id, memory.payload, memory_type=memory_type)

    def _do_delete(self, memory_id):
        """跨 store 删除单条 memory(episode 级联删子 atomic facts)。"""
        existing_memory, memory_type = self._resolve_store(memory_id)
        if existing_memory is None:
            raise ValueError(f"Memory with id {memory_id} not found")
        self._do_delete_memory(memory_id, existing_memory, memory_type)
        return {"message": "Memory deleted successfully!"}

    def _cascade_delete_episode_facts(self, episode_id, session_filters):
        """删除 episode 对应的所有子 atomic facts:atomic_store 删除 + history DELETE。返回被删 fact id 列表。"""
        deleted_ids = set()
        all_child_ids = []
        while True:
            children = _list_for_deletion(self.atomic_store, filters={**session_filters, "episode_id": episode_id}, top_k=1000)
            child_list = list(_flatten_list(children) or [])
            if not child_list:
                return all_child_ids
            child_by_id = {c.id: c for c in child_list}
            if deleted_ids.intersection(child_by_id):
                raise RuntimeError("Deleted facts still visible; retry episode deletion")

            child_ids = []
            delete_error = None
            for cid in child_by_id:
                try:
                    self.atomic_store.delete(vector_id=cid)
                except Exception as exc:
                    delete_error = exc
                    break
                child_ids.append(cid)

            now = datetime.now(timezone.utc).isoformat()
            history_records = [
                {
                    "memory_id": cid,
                    "old_memory": child_by_id[cid].payload.get("data", ""),
                    "new_memory": None,
                    "event": "DELETE",
                    "created_at": _normalize_iso_timestamp_to_utc(child_by_id[cid].payload.get("created_at")),
                    "updated_at": now,
                    "is_deleted": 1,
                    "actor_id": child_by_id[cid].payload.get("actor_id"),
                    "role": child_by_id[cid].payload.get("role"),
                    "memory_type": "atomic",
                    "strategy_id": child_by_id[cid].payload.get("strategy_id"),
                    "user_id": child_by_id[cid].payload.get("user_id"),
                    "agent_id": child_by_id[cid].payload.get("agent_id"),
                    "run_id": child_by_id[cid].payload.get("run_id"),
                }
                for cid in child_ids
            ]
            try:
                self.db.batch_add_history(history_records)
            except Exception:
                for hr in history_records:
                    try:
                        self.db.add_history(
                            hr["memory_id"], hr["old_memory"], None, "DELETE",
                            created_at=hr.get("created_at"), updated_at=hr.get("updated_at"),
                            actor_id=hr.get("actor_id"), role=hr.get("role"), is_deleted=1,
                            memory_type=hr.get("memory_type"), strategy_id=hr.get("strategy_id"),
                            user_id=hr.get("user_id"), agent_id=hr.get("agent_id"), run_id=hr.get("run_id"),
                        )
                    except Exception as e:
                        logger.error("Failed to add history for %s: %s", hr["memory_id"], e)

            if delete_error is not None:
                raise delete_error
            deleted_ids.update(child_ids)
            all_child_ids.extend(child_ids)

    def _do_delete_memory(self, memory_id, existing_memory=None, memory_type=None):
        """删除单条 memory(episode 级联 / atomic 直接删) + history DELETE。"""
        if existing_memory is None or memory_type is None:
            existing_memory, memory_type = self._resolve_store(memory_id)
            if existing_memory is None:
                return None

        prev_value = existing_memory.payload.get("data", "")
        created_at = _normalize_iso_timestamp_to_utc(existing_memory.payload.get("created_at"))
        updated_at = datetime.now(timezone.utc).isoformat()
        payload = existing_memory.payload or {}
        session_filters = _session_filters(payload)

        if memory_type == "episode":
            self.db.delete_messages_by_episode(memory_id)
        if memory_type == "episode" and self._atomic_fact_enabled:
            self._cascade_delete_episode_facts(memory_id, session_filters)

        if memory_type == "episode":
            self.vector_store.delete(vector_id=memory_id)
        elif self.atomic_store is not None:
            self.atomic_store.delete(vector_id=memory_id)

        self.db.add_history(
            memory_id, prev_value, None, "DELETE",
            created_at=created_at, updated_at=updated_at,
            actor_id=payload.get("actor_id"), role=payload.get("role"), is_deleted=1,
            memory_type=memory_type,
            strategy_id=payload.get("strategy_id"),
            user_id=payload.get("user_id") or session_filters.get("user_id"),
            agent_id=payload.get("agent_id") or session_filters.get("agent_id"),
            run_id=payload.get("run_id") or session_filters.get("run_id"),
        )
        return memory_id

    def _delete_all_from_store(self, store, filters, memory_type):
        """分批 drain 匹配记录,避免删除导致分页跳行。"""
        deleted_ids = set()
        while True:
            memories = list(_flatten_list(_list_for_deletion(store, filters=filters, top_k=100)) or [])
            if not memories:
                return
            if any(m.id in deleted_ids for m in memories):
                raise RuntimeError("Deleted memories still visible; retry delete_all")
            for memory in memories:
                self._do_delete_memory(memory.id, memory, memory_type)
                deleted_ids.add(memory.id)

    def _do_delete_all(self, user_id=None, agent_id=None, run_id=None, strategy_type=None):
        """按 scope 删 episode(级联子 fact)+ 孤立 atomic fact。

        strategy_type:None->两者都删;'episode'->仅删 episode(级联);'fact'->仅删 atomic。
        """
        filters = {}
        if user_id:
            filters["user_id"] = user_id
        if agent_id:
            filters["agent_id"] = agent_id
        if run_id:
            filters["run_id"] = run_id
        if not filters:
            raise ValueError("At least one filter is required to delete all memories. Use reset() to delete everything.")

        if strategy_type in (None, "episode"):
            self._delete_all_from_store(self.vector_store, filters, "episode")
        if strategy_type in (None, "fact") and self._atomic_fact_enabled:
            self._delete_all_from_store(self.atomic_store, filters, "atomic")
        return {"message": "Memories deleted successfully!"}

    def _search_vector_store(self, query, filters, limit, threshold=0.1, explain=False, show_expired=False):
        """检索 override:上游语义+BM25 RRF 融合 + ranking 三因子重排(时间衰减+相关性)。

        ranking 默认禁用(retrieval_time_weight/relevance_weight=0),退化为上游纯语义行为。
        启用时:blend_scores 按语义/时间/相关性三因子加权重排,候选放大 overfetch_max 倍。
        """
        from ..ranking import (
            blend_scores, resolve_ranking, is_expired,
            current_include_expired, drop_relevance_weight, current_ranking_override, RelevanceWeight,
        )

        ranking = resolve_ranking(self.config, current_ranking_override())
        # ranking 未启用(time_weight=0 且 relevance_weight=0)→ 走上游,零开销
        if not ranking.active:
            return Memory._search_vector_store(self, query, filters, limit, threshold, explain, show_expired)

        # ranking 启用:overfetch 候选 + 上游 RRF 融合 + blend_scores 重排
        search_limit = ranking.fetch_limit(limit)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc) if ranking.expire_days > 0 else None

        # 上游 _search_vector_store 内部用 limit*4 overfetch;我们传 search_limit 让它多取
        upstream_results = Memory._search_vector_store(self, query, filters, search_limit, threshold, explain, show_expired)
        if not upstream_results:
            return []

        # 上游返回 list[OutputData] 或 list[dict];归一化为 blend_scores 的 candidate dict
        candidates = []
        for mem in upstream_results:
            payload = mem.payload if hasattr(mem, "payload") else (mem if isinstance(mem, dict) else {})
            mem_id = str(mem.id) if hasattr(mem, "id") else str(payload.get("id", ""))
            score = mem.score if hasattr(mem, "score") else payload.get("score", 0.0)
            candidates.append({"id": mem_id, "score": float(score) if score is not None else 0.0, "payload": payload or {}})

        # 过期过滤
        if now is not None and ranking.expire_days > 0 and not current_include_expired():
            candidates = [c for c in candidates if not is_expired(c.get("payload"), now, ranking)]

        # 相关性字段加载(按 strategy_id 分组)
        strategy_fields = {}
        if ranking.relevance_weight > 0:
            product_weight = float(getattr(self.config, "retrieval_relevance_weight", 0.0) or 0.0)
            strategy_store = getattr(self, "strategy_store", None)
            if product_weight <= 0 or strategy_store is None:
                ranking = drop_relevance_weight(ranking)
            else:
                try:
                    for strategy in strategy_store.get_enabled_fact_strategies():
                        fields = tuple(
                            RelevanceWeight(
                                field_id=f.field_id, key=f.key, factor=f.weight
                            )
                            for f in (strategy.get("fields") or ())
                        )
                        if fields:
                            strategy_fields[strategy["strategy_id"]] = fields
                except Exception:
                    logger.warning("[relevance] load strategy fields failed, fallback", exc_info=True)
                    ranking = drop_relevance_weight(ranking)
            if not strategy_fields:
                ranking = drop_relevance_weight(ranking)

        ranked = blend_scores(candidates, ranking, strategy_fields=strategy_fields, now=now)
        ranked = ranked[:limit]

        # 转回上游格式(OutputData-like dict)
        return [{"id": c["id"], "payload": c["payload"], "score": c.get("blended_score", c.get("score", 0.0))} for c in ranked]

    def _do_reset(self):
        """reset 两表(episode + atomic)+ history + 重建 extraction_pool。

        vector_store 用 VectorStoreFactory 重建(与上游 Memory.reset 一致,支持裸 SDK);
        atomic_store 用 delete_col + 置 None(惰性重建)。
        """
        from mem0.utils.factory import VectorStoreFactory

        logger.warning("Resetting all memories")
        try:
            self.db.reset()
        except Exception as e:
            logger.warning("db.reset() failed: %s", e)

        if hasattr(self.vector_store, "reset"):
            self.vector_store = VectorStoreFactory.reset(self.vector_store)
        else:
            try:
                self.vector_store.delete_col()
            except Exception as e:
                logger.warning("vector_store.delete_col() failed: %s", e)
            self.vector_store = VectorStoreFactory.create(self.config.vector_store.provider, self.config.vector_store.config)

        if self._atomic_store is not None:
            try:
                # PGVector.reset = delete_col + create_col:清表并重建,保留实例(避免 __del__ 关共享 pool)
                if hasattr(self._atomic_store, "reset"):
                    self._atomic_store.reset()
                else:
                    self._atomic_store.delete_col()
                    self._atomic_store._ensure_collection()
            except Exception as e:
                logger.warning("atomic_store reset failed: %s", e)

        if self.extraction_pool is not None:
            try:
                self.extraction_pool.shutdown(wait=False)
            except Exception:
                pass
            self.extraction_pool = None
