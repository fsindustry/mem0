"""digest 全局单 leader 租约存储(PG 单行表)。

迁移自参考库 digests/lease.py(MySQL→PG):
  - GET_LOCK/UTC_TIMESTAMP → PG pg advisory 无需(单行表 CAS 即可),TIMESTAMP WITH TIME ZONE;
  - INSERT IGNORE → INSERT ... ON CONFLICT DO NOTHING;
  - SELECT FOR UPDATE → SELECT ... FOR UPDATE(pg 行锁);
  - TIMESTAMPADD(SECOND, n, UTC_TIMESTAMP(6)) → now() + make_interval('%s seconds') 或 now() + %s * interval '1 second';
  - lease_until naive UTC → pg timestamptz(带时区,直接比较 now())。

一把租约代表"digest 全部后台工作":持约实例独占跑所有 digest 后台循环(daemon / MemSceneGC /
VersionChainGC),非 leader 整轮跳过。租约过期后其他实例可抢主接管。手动触发端点(/aggregate)入队
前也查 is_leader,非 leader 直接 503,避免请求路径绕过 leader 产重复。

租约三元组(lease_token + lease_epoch + lease_until):lease_epoch 每次抢主/release +1(区分主动让出
与被抢),续租 renew 不动 epoch。

容错对齐 digests/settings_store:_ensure_table 建表失败 logger.exception 降级不阻断启动;查询类异常
降级(is_leader 返回 False 保守跳过,防重复污染数据 > 短暂全停)。

enabled 开关:False 时 is_leader 恒返回 True(回退无协调模式,多实例各自跑),心跳线程不启动,
try_acquire/renew/release 不执行 SQL。用于灰度/回退。feat 默认经 settings 控制是否实例化。
"""

import logging
import os
import socket
import threading
import uuid
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

DIGESTS_LEASE_TABLE = "digests_lease"
# 固定单行主键:整张表只有一行租约记录,代表"digest 全部后台工作"这把锁。
_LEASE_KEY = "digest"


def _generate_leader_id() -> str:
    """生成实例标识:``hostname:pid``。可读、reload 不换 pid、进程重启换 pid 自然过期。"""
    return f"{socket.gethostname()}:{os.getpid()}"


class DigestLeaseStore:
    """digest 全局单 leader 租约存储(PG 单行表)。

    线程安全:try_acquire / renew / release 各自独立短事务 + 行锁,is_leader 是轻量只读 SELECT(不加锁)。
    _lease_token / _lease_epoch 只在 try_acquire / 丢约时由心跳线程单写,is_leader 读 DB(DB 是唯一真相源)。
    """

    def __init__(
        self,
        pool,
        lease_seconds: int = 120,
        heartbeat_interval: int = 30,
        enabled: bool = True,
    ) -> None:
        """
        Args:
            pool: PG 连接池(与 DigestsSettingsStore 共用)。
            lease_seconds: 租约时长(秒),持约者需在此时间内续租,超时后他人可抢主。min 30。
            heartbeat_interval: 心跳续租间隔(秒)。上界 clamp 到 lease_seconds//2,下界 5。
            enabled: 租约开关。False 时 is_leader 恒 True(回退无协调),心跳不启动。
        """
        self.pool = pool
        self.lease_seconds = max(30, int(lease_seconds))
        self.heartbeat_interval = max(5, min(int(heartbeat_interval), self.lease_seconds // 2))
        self.enabled = enabled
        self._leader_id = _generate_leader_id()
        self._lease_token: Optional[str] = None
        self._lease_epoch: int = 0
        self._lock = threading.Lock()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()
        self._ensure_table()

    # ------------------------------------------------------------------
    # 建表
    # ------------------------------------------------------------------

    def _ensure_table(self) -> None:
        """CREATE TABLE IF NOT EXISTS,失败降级不阻断启动。"""
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {DIGESTS_LEASE_TABLE} (
                            lease_key   VARCHAR(16)  NOT NULL DEFAULT 'digest',
                            leader_id   VARCHAR(128)          DEFAULT NULL,
                            lease_token VARCHAR(64)           DEFAULT NULL,
                            lease_epoch BIGINT       NOT NULL DEFAULT 0,
                            lease_until TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                            updated_at  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
                            PRIMARY KEY (lease_key)
                        )
                        """
                    )
                conn.commit()
            logger.info("Digest lease table ensured: %s", DIGESTS_LEASE_TABLE)
        except Exception:
            logger.exception("Failed to ensure digests lease table %s", DIGESTS_LEASE_TABLE)

    # ------------------------------------------------------------------
    # 抢主
    # ------------------------------------------------------------------

    def try_acquire(self) -> bool:
        """尝试抢主。仅当租约过期(lease_until<=now 或无主)时能抢到。

        Returns:
            True 抢到;False 未抢到或 enabled=False 或 DB 异常降级。
        """
        if not self.enabled:
            return True
        new_token = uuid.uuid4().hex
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    # 确保占位行存在(首启动表空):ON CONFLICT DO NOTHING 幂等。
                    cur.execute(
                        f"INSERT INTO {DIGESTS_LEASE_TABLE} (lease_key) VALUES (%s) "
                        f"ON CONFLICT (lease_key) DO NOTHING",
                        (_LEASE_KEY,),
                    )
                    cur.execute(
                        f"SELECT leader_id, lease_token, lease_epoch, lease_until "
                        f"FROM {DIGESTS_LEASE_TABLE} WHERE lease_key = %s FOR UPDATE",
                        (_LEASE_KEY,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        conn.rollback()
                        return False
                    _leader, _token, old_epoch, lease_until = row
                    # 已被他人持约且未过期 → 抢不到。lease_until 为 NULL(无主)视为可抢。
                    if _leader is not None and lease_until is not None:
                        if isinstance(lease_until, datetime):
                            if lease_until.tzinfo is None:
                                lease_until = lease_until.replace(tzinfo=timezone.utc)
                            if lease_until > datetime.now(timezone.utc):
                                conn.rollback()
                                return False
                        else:
                            conn.rollback()
                            return False
                    new_epoch = (old_epoch or 0) + 1
                    cur.execute(
                        f"UPDATE {DIGESTS_LEASE_TABLE} SET leader_id = %s, lease_token = %s, "
                        f"lease_epoch = %s, lease_until = now() + (%s * interval '1 second'), "
                        f"updated_at = now() WHERE lease_key = %s",
                        (self._leader_id, new_token, new_epoch, self.lease_seconds, _LEASE_KEY),
                    )
                conn.commit()
            with self._lock:
                self._lease_token = new_token
                self._lease_epoch = new_epoch
            logger.info(
                "Digest lease acquired: leader_id=%s epoch=%d ttl=%ds",
                self._leader_id, new_epoch, self.lease_seconds,
            )
            return True
        except Exception:
            logger.exception("Digest lease try_acquire failed (leader_id=%s), return False", self._leader_id)
            return False

    # ------------------------------------------------------------------
    # 续租
    # ------------------------------------------------------------------

    def renew(self) -> bool:
        """续租。WHERE 凭证(leader_id+token+epoch)匹配且未过期,UPDATE lease_until=now()+TTL。

        Returns:
            True 续租成功;False 已被抢/过期/DB异常(触发丢约);enabled=False 恒 True。
        """
        if not self.enabled:
            return True
        with self._lock:
            token = self._lease_token
            epoch = self._lease_epoch
        if token is None:
            return False
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE {DIGESTS_LEASE_TABLE} SET lease_until = now() + (%s * interval '1 second') "
                        f"WHERE lease_key = %s AND leader_id = %s AND lease_token = %s AND "
                        f"lease_epoch = %s AND lease_until > now()",
                        (self.lease_seconds, _LEASE_KEY, self._leader_id, token, epoch),
                    )
                    ok = cur.rowcount == 1
                conn.commit()
            if not ok:
                logger.warning("Digest lease renew failed (lost): leader_id=%s epoch=%d", self._leader_id, epoch)
            return ok
        except Exception:
            logger.exception(
                "Digest lease renew failed (db error), return False: leader_id=%s epoch=%d",
                self._leader_id, epoch,
            )
            return False

    # ------------------------------------------------------------------
    # 主动释放
    # ------------------------------------------------------------------

    def release(self) -> None:
        """主动释放租约(优雅停机)。清空 leader_id/lease_token,lease_until=NULL,lease_epoch+1。

        enabled=False 时无租可释放,直接返回。
        """
        if not self.enabled:
            return
        with self._lock:
            token = self._lease_token
            epoch = self._lease_epoch
        if token is None:
            return
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE {DIGESTS_LEASE_TABLE} SET leader_id = NULL, lease_token = NULL, "
                        f"lease_until = NULL, lease_epoch = lease_epoch + 1, updated_at = now() "
                        f"WHERE lease_key = %s AND leader_id = %s AND lease_token = %s AND lease_epoch = %s",
                        (_LEASE_KEY, self._leader_id, token, epoch),
                    )
                conn.commit()
            logger.info("Digest lease released: leader_id=%s epoch=%d", self._leader_id, epoch)
        except Exception:
            logger.exception("Digest lease release failed (leader_id=%s epoch=%d)", self._leader_id, epoch)
        finally:
            with self._lock:
                self._lease_token = None
                self._lease_epoch = 0

    # ------------------------------------------------------------------
    # 只读检查(供执行体/端点每轮调用)
    # ------------------------------------------------------------------

    def is_leader(self) -> bool:
        """当前实例是否持约(轻量只读 SELECT,不加锁,不抢主)。

        enabled=False 时直接返回 True(回退无协调)。DB 异常降级返回 False(保守跳过):
        短暂 DB 抖动暂停所有实例 digest,DB 恢复自动恢复——取重复污染数据 > 短暂全停。
        """
        if not self.enabled:
            return True
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT 1 FROM {DIGESTS_LEASE_TABLE} WHERE lease_key = %s "
                        f"AND leader_id = %s AND lease_until > now() LIMIT 1",
                        (_LEASE_KEY, self._leader_id),
                    )
                    return cur.fetchone() is not None
        except Exception:
            logger.exception("Digest lease is_leader failed, return False (leader_id=%s)", self._leader_id)
            return False

    # ------------------------------------------------------------------
    # 心跳线程(抢主 + 周期续租)
    # ------------------------------------------------------------------

    def start_heartbeat(self) -> None:
        """启动独立心跳线程(daemon)。持约时周期续租,丢约时转抢主。enabled=False 不启动。

        重复调用幂等(线程已存活则不重启)。
        """
        if not self.enabled:
            logger.info("Digest lease disabled, skip heartbeat thread")
            return
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            return
        self._heartbeat_stop.clear()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name="digests-lease-heartbeat", daemon=True
        )
        self._heartbeat_thread.start()
        logger.info(
            "Digest lease heartbeat started: leader_id=%s ttl=%ds heartbeat=%ds",
            self._leader_id, self.lease_seconds, self.heartbeat_interval,
        )

    def stop_heartbeat(self) -> None:
        """停止心跳线程(优雅停机或丢约重建时)。"""
        self._heartbeat_stop.set()
        thread = self._heartbeat_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=self.heartbeat_interval + 1)
        self._heartbeat_thread = None

    def _heartbeat_loop(self) -> None:
        """心跳主循环:未持约 try_acquire → 持约 renew → 丢约回 try_acquire。"""
        while not self._heartbeat_stop.is_set():
            with self._lock:
                holding = self._lease_token is not None
            if not holding:
                if self.try_acquire():
                    continue
                if self._heartbeat_stop.wait(self.heartbeat_interval):
                    break
                continue
            if self.renew():
                if self._heartbeat_stop.wait(self.heartbeat_interval):
                    break
            else:
                with self._lock:
                    self._lease_token = None
                    self._lease_epoch = 0
                if self._heartbeat_stop.wait(self.heartbeat_interval):
                    break
