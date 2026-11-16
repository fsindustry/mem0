"""PostgreSQL 历史管理器:替代 mem0 的 SQLiteManager,接口与返回格式严格对齐。

mem0 Memory 在 __init__/reset/close 中硬编码 `self.db = SQLiteManager(...)`;
FactsMemory(Memory 子类)在 super().__init__ 后将 self.db 替换为本类实例。
因此本类必须与 SQLiteManager(mem0/memory/storage.py)逐一兼容:
  - 建表:history / messages
  - 方法:add_history / batch_add_history / get_history / save_messages / get_last_messages / reset / close
  - 返回格式:get_history / get_last_messages 的 dict 字段与类型

存储语义选择:列类型用 TEXT / SMALLINT,created_at/updated_at 存 ISO 8601 字符串,
排序用字符串字典序(ISO 8601 定长前缀,字典序 == 时间序)——完全复刻 SQLite 行为,
避免 PG TIMESTAMPTZ 与 SQLite TEXT 间的类型/时区差异引入 mem0 既有逻辑的回归。
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS history (
    id           TEXT PRIMARY KEY,
    memory_id    TEXT,
    old_memory   TEXT,
    new_memory   TEXT,
    event        TEXT,
    created_at   TEXT,
    updated_at   TEXT,
    is_deleted   SMALLINT,
    actor_id     TEXT,
    role         TEXT,
    memory_type  TEXT,
    strategy_id  TEXT,
    user_id      TEXT,
    agent_id     TEXT,
    run_id       TEXT
)
"""

# 两步抽取多维列(对齐 mem0_3 mysql_history)。CREATE IF NOT EXISTS 不迁移既有表结构,
# 故对已存在的 history 表用 ALTER ADD COLUMN IF NOT EXISTS 补列(PG 11+)。
_HISTORY_COLUMNS = [
    ("memory_type", "TEXT"),
    ("strategy_id", "TEXT"),
    ("user_id", "TEXT"),
    ("agent_id", "TEXT"),
    ("run_id", "TEXT"),
]

_HISTORY_INDEXES = [
    # 复合索引供 get_recent_atomic_facts(按 memory_type/scope/created_at 查近期原子事实)
    "CREATE INDEX IF NOT EXISTS idx_history_scope_time ON history (memory_type, user_id, agent_id, run_id, strategy_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_history_memory_id ON history (memory_id)",
]

_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    id            TEXT PRIMARY KEY,
    session_scope TEXT,
    episode_id    TEXT,
    role          TEXT,
    content       TEXT,
    name          TEXT,
    created_at    TEXT
)
"""

_MESSAGES_COLUMNS = [
    ("episode_id", "TEXT"),
]

_MESSAGES_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_messages_episode_id ON messages (episode_id)",
]


class PostgreSQLHistoryManager:
    """与 SQLiteManager 接口对齐的 PostgreSQL 历史/消息存储。

    不持有连接池的所有权(连接池由 ProductRuntime 管理,多 store 共享);
    close() 为 no-op,避免误关共享 pool。
    """

    def __init__(self, pool) -> None:
        self.pool = pool
        self._closed = False
        self._create_history_table()
        self._create_messages_table()

    # --- 建表 ---
    def _create_history_table(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_HISTORY_DDL)
                for name, definition in _HISTORY_COLUMNS:
                    cur.execute(f'ALTER TABLE history ADD COLUMN IF NOT EXISTS "{name}" {definition}')
                for idx in _HISTORY_INDEXES:
                    cur.execute(idx)
            conn.commit()

    def _create_messages_table(self) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(_MESSAGES_DDL)
                for name, definition in _MESSAGES_COLUMNS:
                    cur.execute(f'ALTER TABLE messages ADD COLUMN IF NOT EXISTS "{name}" {definition}')
                for idx in _MESSAGES_INDEXES:
                    cur.execute(idx)
            conn.commit()

    # --- history ---
    def add_history(
        self,
        memory_id: str,
        old_memory: Optional[str],
        new_memory: Optional[str],
        event: str,
        *,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        is_deleted: int = 0,
        actor_id: Optional[str] = None,
        role: Optional[str] = None,
        memory_type: Optional[str] = None,
        strategy_id: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO history (
                        id, memory_id, old_memory, new_memory, event,
                        created_at, updated_at, is_deleted, actor_id, role,
                        memory_type, strategy_id, user_id, agent_id, run_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        str(uuid.uuid4()),
                        memory_id,
                        old_memory,
                        new_memory,
                        event,
                        created_at,
                        updated_at,
                        is_deleted,
                        actor_id,
                        role,
                        memory_type,
                        strategy_id,
                        user_id,
                        agent_id,
                        run_id,
                    ),
                )
            conn.commit()

    def batch_add_history(self, records: List[Dict[str, Any]]) -> None:
        if not records:
            return
        rows = [
            (
                str(uuid.uuid4()),
                r.get("memory_id"),
                r.get("old_memory"),
                r.get("new_memory"),
                r.get("event"),
                r.get("created_at"),
                r.get("updated_at"),
                r.get("is_deleted", 0),
                r.get("actor_id"),
                r.get("role"),
                r.get("memory_type"),
                r.get("strategy_id"),
                r.get("user_id"),
                r.get("agent_id"),
                r.get("run_id"),
            )
            for r in records
        ]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO history (
                        id, memory_id, old_memory, new_memory, event,
                        created_at, updated_at, is_deleted, actor_id, role,
                        memory_type, strategy_id, user_id, agent_id, run_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    rows,
                )
            conn.commit()

    def get_history(self, memory_id: str) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, memory_id, old_memory, new_memory, event,
                           created_at, updated_at, is_deleted, actor_id, role,
                           memory_type, strategy_id, user_id, agent_id, run_id
                    FROM history
                    WHERE memory_id = %s
                    ORDER BY created_at ASC, updated_at ASC
                    """,
                    (memory_id,),
                )
                rows = cur.fetchall()
        return [
            {
                "id": r[0],
                "memory_id": r[1],
                "old_memory": r[2],
                "new_memory": r[3],
                "event": r[4],
                "created_at": r[5],
                "updated_at": r[6],
                "is_deleted": bool(r[7]),
                "actor_id": r[8],
                "role": r[9],
                "memory_type": r[10],
                "strategy_id": r[11],
                "user_id": r[12],
                "agent_id": r[13],
                "run_id": r[14],
            }
            for r in rows
        ]

    # --- messages ---
    def save_messages(self, messages: List[Dict[str, Any]], session_scope: str, episode_id: Optional[str] = None) -> None:
        if not messages:
            return
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            (
                str(uuid.uuid4()),
                session_scope,
                episode_id,
                m.get("role"),
                m.get("content"),
                m.get("name"),
                now,
            )
            for m in messages
        ]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO messages (id, session_scope, episode_id, role, content, name, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    rows,
                )
                # Evict old messages beyond the most recent 10 for this scope.
                cur.execute(
                    """
                    DELETE FROM messages WHERE session_scope = %s AND id NOT IN (
                        SELECT id FROM (
                            SELECT id FROM messages WHERE session_scope = %s
                            ORDER BY created_at DESC LIMIT 10
                        ) AS keep
                    )
                    """,
                    (session_scope, session_scope),
                )
            conn.commit()

    def get_last_messages(self, session_scope: str, limit: int = 10) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT role, content, name, created_at FROM (
                        SELECT role, content, name, created_at
                        FROM messages
                        WHERE session_scope = %s
                        ORDER BY created_at DESC
                        LIMIT %s
                    ) AS latest ORDER BY created_at ASC
                    """,
                    (session_scope, limit),
                )
                rows = cur.fetchall()
        return [
            {
                "role": r[0],
                "content": r[1],
                "name": r[2],
                "created_at": r[3],
            }
            for r in rows
        ]

    # --- 生命周期 ---
    def get_recent_atomic_facts(
        self,
        *,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        run_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
        seconds: int = 60,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """查近期原子事实(memory_type='atomic',created_at 在窗口内),供去重合并。

        best-effort:无筛选维度则返回空(避免全表扫)。窗口用 ISO8601 字符串字典序比较
        (与建表存 ISO8601 一致,字典序 == 时间序)。
        """
        clauses = ["memory_type = %s"]
        params: list = ["atomic"]
        if user_id is not None:
            clauses.append("user_id = %s")
            params.append(user_id)
        if agent_id is not None:
            clauses.append("agent_id = %s")
            params.append(agent_id)
        if run_id is not None:
            clauses.append("run_id = %s")
            params.append(run_id)
        if strategy_id is not None:
            clauses.append("strategy_id = %s")
            params.append(strategy_id)
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        clauses.append("created_at >= %s")
        params.append(cutoff)
        params.append(limit)
        where = " AND ".join(clauses)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT memory_id, new_memory, strategy_id, user_id, agent_id, run_id, created_at, event
                    FROM history WHERE {where} ORDER BY created_at DESC LIMIT %s
                    """,
                    params,
                )
                rows = cur.fetchall()
        return [
            {
                "memory_id": r[0],
                "new_memory": r[1],
                "strategy_id": r[2],
                "user_id": r[3],
                "agent_id": r[4],
                "run_id": r[5],
                "created_at": r[6],
                "event": r[7],
            }
            for r in rows
        ]

    def delete_messages_by_episode(self, episode_id: str) -> int:
        """删该 episode 关联的原始消息(级联删 episode 时调用)。返回删除数。"""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM messages WHERE episode_id = %s", (episode_id,))
                n = cur.rowcount
            conn.commit()
        return n

    def reset(self) -> None:
        """Drop and recreate the history and messages tables."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS history")
                cur.execute("DROP TABLE IF EXISTS messages")
            conn.commit()
        self._create_history_table()
        self._create_messages_table()

    def close(self) -> None:
        """No-op:连接池由 ProductRuntime 统一管理,history manager 不拥有 pool。"""
        self._closed = True
