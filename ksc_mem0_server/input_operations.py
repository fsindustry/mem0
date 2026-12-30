"""Input operations 持久化 + 会话回溯查询(PostgreSQL 精简版)。

迁移自 mem0_3 input_operations.py(923行),剥离 durable dispatch(claim/execute/due/
finish/touch/_RecoveryExecutor/lease/async_event),仅保留:
  - 表 DDL(input_operations,存原始 add/update 请求供会话回溯)
  - admit(add 时持久化原始请求)
  - list_sessions/get_session_messages/get_session_target(sessions API 查询)

feat 是同步 add(无 durable 异步 dispatch),add_memories 在 facts.add 后调 admit 存原始请求。
表名固定 input_operations(feat 分库不分表,每 product 独立库)。
"""

import json
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

logger = logging.getLogger(__name__)


def _loads_request(text):
    """解析持久化 request。"""
    if isinstance(text, (dict, list)):
        return text
    return json.loads(text)


def _session_summary_messages(request_text, *, max_messages=2, max_chars=256):
    """从持久化 request 取前 ``max_messages`` 条可见非空消息摘要,每条 content 截断到 ``max_chars`` 个 Unicode 字符。

    request 形如 ``{"args":[], "kwargs":{"messages":[{"role","content"},...]}}``。
    返回 ``[{"role": str, "content": str}, ...]``,保持原消息顺序,最多 ``max_messages`` 条。
    解析失败或无可见正文时返回空列表(不抛出,列表页降级为空摘要)。
    role 缺失时记为空串;仅跳过 content 为空/非字符串的消息。
    """
    try:
        request = _loads_request(request_text)
    except (ValueError, TypeError):
        return []
    messages = (request.get("kwargs") or {}).get("messages") or []
    if not isinstance(messages, list):
        return []
    summary = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not content or not isinstance(content, str):
            continue
        summary.append({"role": message.get("role", "") or "", "content": content[:max_chars]})
        if len(summary) >= max_messages:
            break
    return summary


def _format_utc(value):
    """TIMESTAMPTZ 行值格式化为 UTC ISO 8601 字符串;None 透传。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return str(value)


_INPUT_DDL = """
CREATE TABLE IF NOT EXISTS input_operations (
    operation_id VARCHAR(36) PRIMARY KEY,
    method       VARCHAR(16) NOT NULL,
    request      JSONB NOT NULL,
    status       VARCHAR(16) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id      VARCHAR(128) NULL,
    run_id       VARCHAR(128) NULL,
    agent_id     VARCHAR(128) NULL,
    deleted_at   TIMESTAMPTZ NULL
)
"""

_INPUT_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_input_list_time ON input_operations (deleted_at, created_at, operation_id)",
    "CREATE INDEX IF NOT EXISTS idx_input_list_user ON input_operations (user_id, deleted_at, created_at, operation_id)",
    "CREATE INDEX IF NOT EXISTS idx_input_list_run ON input_operations (run_id, deleted_at, created_at, operation_id)",
]


class InputOperations:
    """单 product 的 input 请求持久化 + 会话回溯查询(PostgreSQL 精简版)。"""

    def __init__(self, pool, product_id: str, memory_provider=None, *, retention_days: int = 30):
        self.pool = pool
        self.product_id = product_id
        self.memory_provider = memory_provider
        self.table = "input_operations"
        self._retention_days = retention_days
        self._create_table()

    def _create_table(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_INPUT_DDL)
                for idx in _INPUT_INDEXES:
                    cur.execute(idx)
            conn.commit()

    @contextmanager
    def transaction(self):
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                yield cur
            conn.commit()

    # --- 写入 ---
    def admit(
        self,
        method: str,
        args: list,
        kwargs: dict,
        *,
        operation_id: Optional[str] = None,
        user_id: Optional[str] = None,
        run_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> str:
        """持久化原始 add/update 请求,供会话回溯。返回 operation_id。

        feat 同步 add:add_memories 在 facts.add 后调此方法存原始请求。
        """
        if method not in ("add", "update"):
            raise ValueError("Unsupported input method")
        payload = {"args": list(args), "kwargs": kwargs}
        request = json.dumps(payload, ensure_ascii=False)
        if len(request.encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("Input operation exceeds 4 MiB")
        operation_id = operation_id or str(uuid.uuid4())
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"INSERT INTO {self.table} (operation_id, method, request, status, "
                    "user_id, run_id, agent_id) VALUES (%s, %s, %s::jsonb, 'SUCCEEDED', %s, %s, %s)",
                    (operation_id, method, request, user_id, run_id, agent_id),
                )
            conn.commit()
        return operation_id

    # --- 会话回溯查询 ---
    def _retention_cutoff(self) -> Tuple[Optional[str], list]:
        """可见窗口 cutoff 片段。retention<=0 时不过滤(无限可见)。"""
        if self._retention_days <= 0:
            return None, []
        return "created_at >= now() - make_interval(secs => %s)", [int(self._retention_days) * 86400]

    def list_sessions(
        self,
        *,
        user_id: Optional[str] = None,
        run_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        text: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        page: int = 1,
        page_size: int = 100,
    ) -> Dict[str, Any]:
        """会话列表:按可见窗口(deleted_at IS NULL + 保留期内)+ user_id/run_id/正文/时间筛选,
        created_at、operation_id 倒序分页。返回 DRF 风格 {count,next,previous,results}。
        """
        conditions = ["deleted_at IS NULL", "method='add'"]
        params: list = []
        if user_id:
            conditions.append("user_id=%s")
            params.append(user_id)
        if run_id:
            conditions.append("run_id=%s")
            params.append(run_id)
        if operation_id:
            conditions.append("operation_id=%s")
            params.append(operation_id)
        if text:
            # PG JSONB:展开 messages 数组,对 content 做 ILIKE 模糊匹配
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(request->'kwargs'->'messages') AS m "
                "WHERE m->>'content' ILIKE %s)"
            )
            params.append(f"%{text}%")
        if start_time:
            conditions.append("created_at>=%s")
            params.append(start_time)
        if end_time:
            conditions.append("created_at<%s")
            params.append(end_time)
        cutoff_sql, cutoff_params = self._retention_cutoff()
        if cutoff_sql:
            conditions.append(cutoff_sql)
            params.extend(cutoff_params)
        where = " AND ".join(conditions)
        offset = (page - 1) * page_size
        with self.transaction() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {self.table} WHERE {where}", params)
            total = cur.fetchone()[0]
            rows = []
            if offset < total:
                cur.execute(
                    f"SELECT operation_id, user_id, run_id, request, status, created_at FROM {self.table} "
                    f"WHERE {where} ORDER BY created_at DESC, operation_id DESC LIMIT %s OFFSET %s",
                    (*params, page_size, offset),
                )
                rows = cur.fetchall()
        results = [
            {
                "id": r[0],
                "user_id": r[1],
                "run_id": r[2],
                "content": _session_summary_messages(r[3]),
                "status": r[4],
                "created_at": _format_utc(r[5]),
            }
            for r in rows
        ]
        filters = {
            "user_id": user_id,
            "run_id": run_id,
            "id": operation_id,
            "text": text,
            "starttime": _format_utc(start_time),
            "endtime": _format_utc(end_time),
        }

        def page_url(number):
            query = {"page": number, "page_size": page_size}
            query.update({k: v for k, v in filters.items() if v is not None})
            return "/v1/sessions/?" + urlencode(query)

        next_url = page_url(page + 1) if offset + page_size < total else None
        previous_url = page_url(page - 1) if page > 1 else None
        return {"count": total, "next": next_url, "previous": previous_url, "results": results}

    def _session_record(self, operation_id: str, *, include_messages: bool = False):
        """按主键读可见 operation。"""
        cutoff_sql, cutoff_params = self._retention_cutoff()
        where = "operation_id=%s AND deleted_at IS NULL"
        if cutoff_sql:
            where += f" AND {cutoff_sql}"
        columns = (
            "status, method, CASE WHEN method='update' THEN "
            "COALESCE(request->'kwargs'->>'memory_id', request->'args'->>0) END"
        )
        if include_messages:
            columns += ", CASE WHEN method='add' THEN request END"
        with self.transaction() as cur:
            cur.execute(
                f"SELECT {columns} FROM {self.table} WHERE {where}",
                (operation_id, *cutoff_params),
            )
            return cur.fetchone()

    def get_session_target(self, operation_id: str):
        """返回 (status, UPDATE target ID)。ADD 用 operation ID 关联 Episodes。"""
        record = self._session_record(operation_id)
        if not record:
            return None
        status, method, target = record
        if method == "update" and not target:
            return None
        return status, target

    def get_session_messages(self, operation_id: str, *, page: int = 1, page_size: int = 100):
        """分页读取原始消息。UPDATE 无新对话,解析原 ADD 的 messages。"""
        record = self._session_record(operation_id, include_messages=True)
        if record is None:
            return None
        status, method, target, request_text = record
        if method == "update" and target and status == "SUCCEEDED":
            # UPDATE:通过 episode 的 data_id 回查原 ADD
            memory = self.memory_provider() if self.memory_provider else None
            if memory is not None:
                episode = memory.vector_store.get(vector_id=target)
                source_id = episode.payload.get("data_id") if episode else None
                if source_id:
                    source = self._session_record(source_id, include_messages=True)
                    if source is None or source[1] != "add":
                        return None
                    request_text = source[3]
        request = _loads_request(request_text) if request_text else {}
        messages = (request.get("kwargs") or {}).get("messages") or []
        if not isinstance(messages, list):
            messages = []
        total = len(messages)
        offset = (page - 1) * page_size
        page_items = messages[offset : offset + page_size]
        next_url = (
            f"/v1/sessions/{operation_id}/messages/?page={page + 1}&page_size={page_size}"
            if offset + page_size < total
            else None
        )
        previous_url = (
            f"/v1/sessions/{operation_id}/messages/?page={page - 1}&page_size={page_size}" if page > 1 else None
        )
        return {
            "count": total,
            "next": next_url,
            "previous": previous_url,
            "results": [{"role": m.get("role"), "content": m.get("content")} for m in page_items],
        }
