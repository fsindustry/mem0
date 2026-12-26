"""Trace store setup and continuous background projection.

PostgreSQL 适配(原 MySQL+pymysql):pymysql→psycopg3,PooledDB→ConnectionPool,
psycopg.Error→psycopg.Error。start_trace_runtime 接受外部 pool(feat 传 product pool)。
"""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from hashlib import sha256
import logging
import os
from queue import Empty, Queue
import signal
from threading import Event, Lock, Thread
import time

import psycopg

from .retry_spool import RetrySpool
from .store import TraceStore

logger = logging.getLogger(__name__)
CAPTURE_ACK_SECONDS = 2.0
_runtime = None


class TraceRuntime:
    def __init__(self, pool, product_id, *, projector_workers=2):
        """初始化产品级存储、写入队列和事件补写配置。

        Args:
            pool: 连接 Trace 数据库的连接池。
            product_id: 当前进程处理的产品标识。
            projector_workers: 整理分片的最大并发数。

        Returns:
            None。
        """
        self.store = TraceStore(pool, product_id, generation=os.getenv("TRACE_SNAPSHOT_GENERATION", "1"))
        self.projector_workers = projector_workers
        secret = os.getenv("TRACE_SNAPSHOT_SECRET") or os.getenv("API_KEY_HASH") or os.urandom(32).hex()
        self.signing_key = sha256(secret.encode()).digest()
        deadline = os.getenv("TRACE_EXPECTED_SECONDS")
        self.deadline_s = max(1, int(deadline)) if deadline else None
        self.grace_s = max(0, int(os.getenv("TRACE_GRACE_SECONDS", "30")))
        self.idle_s = max(0.05, float(os.getenv("TRACE_IDLE_SECONDS", "1")))
        self.stop = Event()
        self.thread = None
        self.writer = None
        self.owned_pool = None
        self.writer_lock = Lock()
        self.writes = Queue(maxsize=256)
        self.retry_lock = Lock()
        self.retries = deque(maxlen=2000)
        retry_directory = os.getenv("TRACE_RETRY_DIR")
        self.retry_spool = RetrySpool(retry_directory, product_id) if retry_directory else None

    def submit_events(self, events):
        """将事件批次提交给写线程，写线程不可用或队列已满时抛出异常。

        Args:
            events: 待提交到事件表的一批事件。

        Returns:
            Future，写线程落库后确认成功或附上写入异常。
        """
        result = Future()
        # 提交和停机共用这把锁，停机前已接收的批次交给写线程排空。
        with self.writer_lock:
            if self.writer is None or self.stop.is_set():
                raise RuntimeError("Trace writer is unavailable")
            self.writes.put_nowait((events, result))
        return result

    def append_events(self, events):
        """提交事件并同步等待写入确认，超时后尝试取消提交。

        Args:
            events: 需要同步确认的事件批次。

        Returns:
            None。等待超时或写入失败时抛出对应异常。
        """
        submission = self.submit_events(events)
        try:
            submission.result(timeout=CAPTURE_ACK_SECONDS)
        except TimeoutError:
            submission.cancel()
            raise

    def run_writer(self):
        """持续消费并合并写入请求，停机时排空已接收批次。

        Returns:
            None，写入结果通过各批次的 Future 返回。
        """
        while not self.stop.is_set() or not self.writes.empty():
            try:
                first = self.writes.get(timeout=0.05)
            except Empty:
                continue
            batch = [first]
            # 短时间合并相邻提交，减少事务次数并限制首批事件的等待时间。
            deadline = time.monotonic() + 0.001
            while len(batch) < 32:
                try:
                    batch.append(self.writes.get(timeout=max(0, deadline - time.monotonic())))
                except Empty:
                    break
            running = [(events, result) for events, result in batch if result.set_running_or_notify_cancel()]
            try:
                self.store.append(*(event for events, _ in running for event in events))
            except (ValueError, psycopg.DataError, psycopg.IntegrityError):
                # 数据类异常时逐个提交，隔离故障批次并按批次回执。
                for events, result in running:
                    try:
                        self.store.append(*events)
                    except Exception as exc:
                        result.set_exception(exc)
                    else:
                        result.set_result(None)
            except Exception as exc:
                for _, result in running:
                    result.set_exception(exc)
            else:
                for _, result in running:
                    result.set_result(None)

    def expected_seconds(self, context):
        """取得节点预计完成时限，进程配置可统一覆盖业务默认值。

        Args:
            context: 用于判断业务操作类型的 TraceContext。

        Returns:
            可用于计算节点预计结束时间的秒数。
        """
        if self.deadline_s is not None:
            return self.deadline_s
        return 900 if context.operation in {"summary", "profile", "shared", "digest"} else 180

    def defer_retry(self, events):
        """尝试把失败批次加入有界补写队列，队列已满时记录错误。

        Args:
            events: 保留原事件标识的待补写批次。

        Returns:
            None。
        """
        with self.retry_lock:
            if len(self.retries) == self.retries.maxlen:
                logger.error("Trace result retry queue is full")
                return
            self.retries.append(events)

    def _save_retry(self, events):
        """尝试将失败批次写入补写文件，文件异常或容量不足时记录日志。

        Args:
            events: 本次要保留的事件批次。

        Returns:
            落盘成功为 True，否则为 False。
        """
        try:
            if self.retry_spool.put(events):
                return True
        except (OSError, ValueError) as exc:
            logger.warning("Trace结果补写文件不可用: %s", type(exc).__name__)
        else:
            logger.warning("Trace结果补写文件达到容量上限")
        return False

    def _flush_memory_retries(self, write, limit=100):
        """从队头重试内存批次，确认保存成功后才出队。

        Args:
            write: 接收事件批次并以布尔值表示写入结果的回调。
            limit: 本轮最多尝试的批次数。

        Returns:
            None。队列为空或首个写入失败时结束本轮。
        """
        for _ in range(limit):
            with self.retry_lock:
                if not self.retries:
                    return
                events = self.retries[0]
            if not write(events):
                return
            # 写入成功才从队头移除，暂时失败的批次留给下轮重试。
            with self.retry_lock:
                self.retries.popleft()

    def flush_retries(self):
        """将待补写事件重新提交到事件表，成功后确认对应文件。

        Returns:
            None。数据库写入异常交由外层循环处理。
        """
        if self.retry_spool is not None:
            # 异步入口交给现有补写线程落盘，事件循环无需等待文件 I/O。
            self._flush_memory_retries(self._save_retry)
            try:
                paths = self.retry_spool.pending(100)
            except OSError as exc:
                logger.warning("Trace结果补写文件扫描失败: %s", type(exc).__name__)
                paths = ()
            for path in paths:
                try:
                    events = self.retry_spool.read(path)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    logger.warning("Trace结果补写文件读取失败: %s", type(exc).__name__)
                    continue
                self.store.append(*events)
                # MySQL 落库完成后再清理文件，残留批次以原事件 ID 重放。
                try:
                    self.retry_spool.acknowledge(path)
                except OSError as exc:
                    logger.warning("Trace结果补写文件清理失败: %s", type(exc).__name__)

        def write_to_store(events):
            """将单批内存重试事件写入事件表。

            Args:
                events: 待补写的事件批次。

            Returns:
                写入成功为 True，数据库异常继续抛出。
            """
            self.store.append(*events)
            return True

        self._flush_memory_retries(write_to_store)

    def run_retries(self):
        """独立整理部署下周期运行本进程的补写队列，收到停机信号后返回。

        Returns:
            None。
        """
        while not self.stop.wait(self.idle_s):
            try:
                self.flush_retries()
            except psycopg.Error as exc:
                logger.warning("Trace结果补写暂时不可用: %s", type(exc).__name__)

    def _process_shard(self, shard):
        """整理指定分片的一批待处理事件，数据库暂时异常时仅告警。

        Args:
            shard: 待整理分片的编号。

        Returns:
            成功整理的事件数，停机或数据库异常时为 0。
        """
        if self.stop.is_set():
            return 0
        try:
            return self.store.process_batch(shard)
        except psycopg.Error as exc:
            logger.warning("Trace分片%s整理暂时不可用: %s", shard, exc.args[0] if exc.args else type(exc).__name__)
            return 0

    def run(self):
        """运行事件整理循环，调度各分片并执行补写、超时收尾和保留期清理。

        Returns:
            None，停机信号触发后退出循环并等待工作线程。
        """
        last_expiry = 0.0
        next_purge = 0.0
        pending = {}
        with ThreadPoolExecutor(max_workers=self.projector_workers, thread_name_prefix="trace-shard") as workers:
            while not self.stop.is_set():
                try:
                    self.flush_retries()
                except psycopg.Error as exc:
                    logger.warning("Trace结果补写暂时不可用: %s", type(exc).__name__)
                try:
                    for shard in self.store.pending_shards():
                        if shard not in pending:
                            pending[shard] = workers.submit(self._process_shard, shard)
                    processed = 0
                    ready = ()
                    if pending:
                        ready, _ = wait(pending.values(), timeout=self.idle_s, return_when=FIRST_COMPLETED)
                        processed = sum(batch.result() for batch in ready)
                        # 同一分片只保留一批在途，其他分片可继续领取。
                        pending = {shard: batch for shard, batch in pending.items() if batch not in ready}
                    if self.stop.is_set():
                        return
                    now = time.monotonic()
                    if now - last_expiry >= max(1, self.idle_s):
                        self.store.expire_due(self.grace_s)
                        last_expiry = now
                    if now >= next_purge:
                        removed = self.store.purge_expired()
                        # 命中过期数据时连续分批清理，空闲时降低扫描频率。
                        next_purge = now + (1 if removed else 60)
                except psycopg.Error as exc:
                    logger.warning("Trace整理暂时不可用: %s", type(exc).__name__)
                    self.stop.wait(self.idle_s)
                    continue
                if not processed and (not pending or ready):
                    self.stop.wait(self.idle_s)


def get_trace_runtime():
    """读取当前进程已启动的 Trace 运行时。

    Returns:
        TraceRuntime 实例。尚未启用或已停止时为 None。
    """
    return _runtime


def start_trace_runtime(pool, product_id, *, capture=True):
    """初始化存储并按部署方式启动写入、整理或补写线程。

    Args:
        pool: 可复用的连接池，传 None 时创建独立连接池。
        product_id: 本进程所属产品。
        capture: 是否启动事件写线程。

    Returns:
        已启动的 TraceRuntime。禁用 Trace 或采集模式初始化失败时为 None。
    """
    global _runtime
    if os.getenv("TRACE_ENABLED", "true").lower() in ("false", "0", "no"):
        return None
    owned_pool = standalone_pool(maxconnections=4) if pool is None else None
    pool = owned_pool if owned_pool is not None else pool
    try:
        runtime = TraceRuntime(pool, product_id)
        runtime.owned_pool = owned_pool
        runtime.store.ensure_schema()
    except (psycopg.Error, RuntimeError, ValueError) as exc:
        if owned_pool is not None:
            owned_pool.close()
        if not capture:
            raise
        logger.warning("Trace初始化失败，记忆服务继续启动: %s", type(exc).__name__)
        return None
    except BaseException:
        if owned_pool is not None:
            owned_pool.close()
        raise
    if capture:
        runtime.writer = Thread(target=runtime.run_writer, name="trace-writer", daemon=True)
        runtime.writer.start()
    inline = os.getenv("TRACE_PROCESS_IN_APP", "true").lower() not in ("false", "0", "no")
    if inline or capture:
        # 独立部署整理进程时，采集进程仍负责自己的补写队列。
        target = runtime.run if inline else runtime.run_retries
        runtime.thread = Thread(target=target, name="trace-projector" if inline else "trace-retry", daemon=True)
        runtime.thread.start()
    _runtime = runtime
    return runtime


def stop_trace_runtime():
    """撤销进程的运行时注册，通知后台线程停止，并在退出后落盘待补写批次。

    Returns:
        None。线程退出后关闭本进程创建的连接池。
    """
    global _runtime
    runtime = _runtime
    if not runtime:
        return
    _runtime = None
    with runtime.writer_lock:
        runtime.stop.set()
    threads = [thread for thread in (runtime.thread, runtime.writer) if thread is not None]
    for thread in threads:
        thread.join(timeout=5)
    if not any(thread.is_alive() for thread in threads):
        if runtime.retry_spool is not None:
            # 写线程退出后，将最后进入补写队列的批次落盘。
            runtime._flush_memory_retries(runtime._save_retry, limit=len(runtime.retries))
        if runtime.owned_pool is not None:
            runtime.owned_pool.close()


def standalone_pool(*, maxconnections=8):
    """根据 PG 环境配置建立独立的 Trace 数据库连接池(PostgreSQL)。

    feat 通常用 start_trace_runtime 传入 product 的共享 pool;此函数供独立整理进程
    (query_app/main)使用,用 feat 的 get_settings() PG 配置建独立连接池。
    """
    from psycopg_pool import ConnectionPool

    from ..config import get_settings

    s = get_settings()
    db_name = os.getenv("TRACE_DATABASE", s.product_db_name(os.getenv("PRODUCT_ID", "default")))
    return ConnectionPool(
        conninfo=s.pg_conninfo(db_name),
        min_size=0,
        max_size=maxconnections,
        timeout=5,
        configure=lambda conn: conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED"),
    )


def main():
    """启动独立整理进程，接管退出信号并在退出时关闭连接池。

    Returns:
        None。
    """
    pool = standalone_pool()
    runtime = TraceRuntime(pool, os.getenv("PRODUCT_ID", "default"), projector_workers=4)
    runtime.store.ensure_schema()

    def stop(_number, _frame):
        """接收进程退出信号并通知整理循环停止。

        Args:
            _number: 信号编号。
            _frame: 接收信号时的执行栈帧。

        Returns:
            None。
        """
        runtime.stop.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        runtime.run()
    finally:
        pool.close()


if __name__ == "__main__":
    main()
