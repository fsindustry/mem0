"""Persistent retry batches on the Trace process's mounted filesystem."""

from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from uuid import uuid4

_MAX_BATCHES = 2000
_MAX_BYTES = 64 * 1024 * 1024


class RetrySpool:
    def __init__(self, directory, product_id):
        """定位产品独有的磁盘重试目录。

        Args:
            directory: 用于存放重试批次的挂载目录。
            product_id: 当前产品的标识，其哈希作为子目录名。

        Returns:
            None。实际目录在首次写入时创建。
        """
        self.directory = Path(directory) / sha256(product_id.encode()).hexdigest()

    @contextmanager
    def _locked(self):
        """在产品重试目录中持有文件锁，保护写入、容量核对及确认删除。

        Yields:
            None。进入上下文体时已持锁，退出时关闭文件并释放锁。
        """
        # 同一产品的文件清理、容量检查和批次发布共用文件锁。
        with (self.directory / ".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def _sync_directory(directory):
        """在 POSIX 下同步目录元数据，使发布后的批次文件名持久化。

        Args:
            directory: 需要刷盘的目录路径。

        Returns:
            None。
        """
        if os.name == "posix":
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def put(self, events):
        """将一个事件批次发布到磁盘。写入时会清理上次中断遗留的临时文件。

        Args:
            events: 含 datetime 类型 occurred_at 的待重试事件序列。

        Returns:
            批次成功写入时返回 True，文件数或总字节数超限时返回 False。
        """
        records = [dict(event, occurred_at=event["occurred_at"].isoformat()) for event in events]
        data = json.dumps(records, ensure_ascii=True, separators=(",", ":")).encode()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._locked():
            # 上次写入中断留下的临时文件在发布新批次前清理。
            for temporary in self.directory.glob("*.tmp"):
                temporary.unlink()
            files = list(self.directory.glob("*.json"))
            if len(files) >= _MAX_BATCHES or sum(path.stat().st_size for path in files) + len(data) > _MAX_BYTES:
                return False
            # 先刷盘再原子改名，重放线程扫描到的 JSON 均已写完。
            with NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            destination = self.directory / f"{time.time_ns():020d}-{uuid4().hex}.json"
            os.replace(temporary, destination)
            self._sync_directory(self.directory)
            self._sync_directory(self.directory.parent)
            return True

    def pending(self, limit):
        """按文件名顺序列出可重放的持久批次。

        Args:
            limit: 本次最多取出的批次文件数。

        Returns:
            最多 limit 个 JSON 批次文件的 Path 列表。
        """
        return sorted(self.directory.glob("*.json"))[:limit]

    @staticmethod
    def read(path):
        """读取并校验持久批次，将发生时间恢复为 datetime。

        Args:
            path: 待读取的 JSON 批次文件 Path。

        Returns:
            解码后的事件元组。文件内容或批次格式无效时抛出 ValueError。
        """
        records = json.loads(path.read_bytes())
        if not isinstance(records, list) or not all(
            isinstance(event, dict) and isinstance(event.get("occurred_at"), str) for event in records
        ):
            raise ValueError("Invalid Trace retry batch")
        return tuple(dict(event, occurred_at=datetime.fromisoformat(event["occurred_at"])) for event in records)

    def acknowledge(self, path):
        """在确认批次写入数据库后删除本地文件。

        Args:
            path: 已确认批次的文件 Path，文件已删除时同样视为完成。

        Returns:
            None。
        """
        with self._locked():
            path.unlink(missing_ok=True)
