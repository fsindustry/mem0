"""Product configuration persisted in PostgreSQL, with a process cache for business reads.

迁移自参考库 release-v2.3 ksc-mem0/mem0_server/runtime_settings.py,改造:
  - MySQL → PostgreSQL(TIMESTAMPTZ、now()、ON CONFLICT DO NOTHING 替 INSERT IGNORE)
  - 按 product_id 分库:表名固定 mem0_config(去 `_{pid}` 后缀),每 product 独立库
  - 连接/事务改 psycopg3 风格(with pool.connection() as conn)

配置以 key/value 表持久化,带 revision 单调递增(每次 update +1),供跨 worker
检测变更热刷新。ProductConfigCache 是进程内只读快照,定期 reload。
"""

import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import MappingProxyType

logger = logging.getLogger(__name__)

_CONFIG_TABLE = "mem0_config"

# product_id 合法性校验:库命名用,防注入(对齐 release-v2.3 input_schema 口径)
_PRODUCT_ID_RE = __import__("re").compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_product_id(product_id: str) -> None:
    if not isinstance(product_id, str) or not _PRODUCT_ID_RE.match(product_id):
        raise ValueError(f"invalid product_id: {product_id!r}")


class ConfigError(Exception):
    """Configuration unavailable; never expose database errors."""


class InvalidConfig(ConfigError):
    """Missing, invalid or incompatible persisted configuration."""


class ConfigCommitUnknown(ConfigError):
    """The database did not confirm a commit response."""


@dataclass(frozen=True)
class ConfigEntry:
    value: object
    revision: int
    source: str = "database"


def validate_value(value, default):
    if type(default) not in (bool, int, float, str) or type(value) is not type(default):
        raise InvalidConfig("Invalid configuration value")


_CONFIG_DDL = f"""
CREATE TABLE IF NOT EXISTS {_CONFIG_TABLE} (
    config_key  VARCHAR(128) PRIMARY KEY,
    config_value TEXT NOT NULL,
    revision    BIGINT NOT NULL DEFAULT 1,
    updated_at  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


class ProductConfigStore:
    """单 product 的配置持久化(key/value + revision)。"""

    def __init__(self, pool, product_id: str):
        validate_product_id(product_id)
        self.pool = pool
        self.product_id = product_id

    @contextmanager
    def transaction(self):
        """借池拿连接,事务内 yield cursor,成功 commit(提交异常映射为 ConfigCommitUnknown)。

        psycopg3 的 pool.connection() 上下文在退出时会按连接状态自动提交/回滚;
        这里显式 commit 以在提交瞬间捕获异常并映射,显式 rollback 保证脏连接归还。
        """
        with self.pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    yield cur
                try:
                    conn.commit()
                except Exception:
                    raise ConfigCommitUnknown("Configuration commit outcome unknown") from None
            except BaseException:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise

    def initialize(self, defaults):
        """建表 + 按 defaults 种入默认行(已存在则跳过,幂等)。"""
        with self.transaction() as cur:
            cur.execute(_CONFIG_DDL)
        with self.transaction() as cur:
            for key, value in sorted(defaults.items()):
                validate_value(value, value)
                cur.execute(
                    f"INSERT INTO {_CONFIG_TABLE} (config_key, config_value, revision) "
                    f"VALUES (%s, %s, 1) ON CONFLICT (config_key) DO NOTHING",
                    (key, json.dumps(value)),
                )

    def load(self, defaults, cursor=None):
        """加载 defaults 中所有 key 的当前值;缺失或类型不符抛 InvalidConfig。"""
        if cursor is None:
            with self.transaction() as cur:
                return self.load(defaults, cur)
        keys = sorted(defaults)
        cursor.execute(
            f"SELECT config_key, config_value, revision FROM {_CONFIG_TABLE} "
            f"WHERE config_key IN ({','.join(['%s'] * len(keys))})",
            tuple(keys),
        )
        result = {}
        try:
            for key, raw, revision in cursor.fetchall():
                value = json.loads(raw)
                validate_value(value, defaults[key])
                if type(revision) is not int or revision < 1:
                    raise InvalidConfig("Invalid configuration revision")
                result[key] = ConfigEntry(value, revision)
        except (TypeError, ValueError, KeyError):
            raise InvalidConfig("Invalid persisted configuration") from None
        if set(result) != set(defaults):
            raise InvalidConfig("Configuration entry missing")
        return result

    def update(self, key, value, defaults):
        """乐观更新单 key:行锁取 revision → 写新值并 revision+1 → 返回全量快照。"""
        validate_value(value, defaults[key])
        with self.transaction() as cur:
            cur.execute(f"SELECT revision FROM {_CONFIG_TABLE} WHERE config_key = %s FOR UPDATE", (key,))
            row = cur.fetchone()
            if row is None:
                raise InvalidConfig("Configuration entry missing")
            cur.execute(
                f"UPDATE {_CONFIG_TABLE} SET config_value = %s, revision = revision + 1, "
                f"updated_at = now() WHERE config_key = %s",
                (json.dumps(value), key),
            )
            return self.load(defaults, cur)


class ProductConfigCache:
    """配置进程内只读快照:定期 reload,update 即时发布。

    读侧 MappingProxyType 不可变快照(无锁读);写侧 _publication 锁串行发布;
    _loader 锁防 reload 重入。对外 get/invalidate/reload/update/start/stop。
    """

    def __init__(self, store, defaults, *, interval=30, on_change=None):
        if not 0 < interval < float("inf"):
            raise ValueError("Configuration reload interval must be positive and finite")
        self.store, self.defaults, self.interval = store, dict(defaults), interval
        self._on_change = on_change  # Callable[[dict[str, ConfigEntry]], None] | None
        for value in defaults.values():
            validate_value(value, value)
        self._loader, self._publication = threading.Lock(), threading.Lock()
        self._snapshot, self._valid = MappingProxyType({}), False
        self._stop, self._wake = threading.Event(), threading.Event()
        self._lifecycle, self._thread = threading.Lock(), None

    @contextmanager
    def loading(self):
        if not self._loader.acquire(timeout=5):
            raise ConfigError("Configuration loader busy")
        try:
            yield
        finally:
            self._loader.release()

    def initialize(self):
        self.store.initialize(self.defaults)
        self.reload()

    def get(self, key):
        with self._publication:
            if not self._valid:
                raise ConfigError("Configuration cache unavailable")
            return self._snapshot[key]

    def invalidate(self, *, wake=True):
        with self._publication:
            self._valid = False
        if wake:
            self._wake.set()

    def _publish(self, rows, api_key=None):
        changed = {}
        with self._publication:
            result = {}
            for key, entry in rows.items():
                previous = self._snapshot.get(key)
                if previous is not None and entry.revision < previous.revision:
                    raise ConfigError("Stale configuration revision")
                if previous is not None and entry.revision == previous.revision and entry.value == previous.value:
                    result[key] = previous
                else:
                    result[key] = replace(entry, source="api" if api_key == key else "database")
                    # 本进程 PUT(api_key==key)已 setattr,不重复触发;仅 reload 发现的远端变更进 changed
                    if api_key != key:
                        changed[key] = result[key]
            self._snapshot, self._valid = MappingProxyType(result), True
        if self._on_change and changed:
            try:
                self._on_change(changed)
            except Exception:
                logger.warning("on_change callback failed", exc_info=True)

    def reload(self):
        with self.loading():
            try:
                self._publish(self.store.load(self.defaults))
            except InvalidConfig:
                self.invalidate(wake=False)
                raise

    def update(self, key, value):
        validate_value(value, self.defaults[key])
        with self.loading():
            try:
                rows = self.store.update(key, value, self.defaults)
            except (ConfigCommitUnknown, InvalidConfig):
                self.invalidate()
                raise
            try:
                self._publish(rows, api_key=key)
            except Exception:
                self.invalidate()
                return replace(rows[key], source="api"), False
            return self.get(key), True

    def start(self):
        with self._lifecycle:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="runtime-config-cache", daemon=True)
            self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.reload()
            except Exception:
                logger.warning("Product configuration reload failed")

    def stop(self):
        self._stop.set()
        self._wake.set()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())
