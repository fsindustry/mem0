"""MemBoxPendingQueue:membox seal 落库后 push,供 overall handler 合并到 memscene。

at-least-once + ack + 重试(参考 mem0_3 membox_pending_queue.py,pg 侧无 DB 改动,纯内存队列)。

去重键 (box_id, owner_type)(BUG-3):dual-owner box(同时含 user_id+agent_id)需分别 push
给 user owner 和 agent owner,各自独立合并到 user/agent 的 range=ALL 全局场景。按 box_id
全局去重会使第二个 owner 的 push 被拒,agent 全局场景永久缺失该 box。

消费语义(at-least-once):
  - snapshot 取该 owner 全部待处理 box 快照(不清空),handler 消费成功调 ack 移除;
  - 消费失败调 incr_retries,retries+1,达 MAX_RETRIES(3)由队列移除跳过(防同一 box 无限
    重试产重复 version 记录)。
  - handler 崩溃(snapshot 后未 ack)→ box 仍在队列,下轮重新 snapshot 处理,保证 at-least-once。

兼容:保留破坏式 drain(取走即清)供旧调用/测试,生产 overall handler 已改用 snapshot+ack。
多 product:由 ProductRuntime 持有独立队列。
"""

import logging
import threading
from typing import Any, Dict, List, Set, Tuple

logger = logging.getLogger(__name__)


class _PendingItem:
    """队列项:一个待合并 membox 的元信息。

    去重键是 (box_id, owner_type) 而非仅 box_id(BUG-3):dual-owner box 需分别 push 给 user
    owner 和 agent owner,各自独立合并。按 box_id 去重会使第二个 owner 的 push 被拒。
    """

    __slots__ = ("box_id", "owner_type", "owner_id", "retries")

    def __init__(self, box_id: str, owner_type: str, owner_id: str) -> None:
        self.box_id = box_id
        self.owner_type = owner_type
        self.owner_id = owner_id
        self.retries = 0

    def matches(self, owner_type: str, owner_id: str) -> bool:
        return self.owner_type == owner_type and self.owner_id == owner_id

    def to_dict(self) -> Dict[str, Any]:
        """转 dict 供 handler 读取 box_id/retries(不暴露内部对象)。"""
        return {"box_id": self.box_id, "retries": self.retries}


class MemBoxPendingQueue:
    """membox 待处理队列:at-least-once + ack + 重试。"""

    # 消费失败重试上限:达此值由 incr_retries 移除,防同一 box 无限重试产重复 version 记录。
    MAX_RETRIES = 3

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: List[_PendingItem] = []

    def push(self, box_id: str, owner_type: str, owner_id: str) -> bool:
        """落库 box 后入队待合并。同 (box_id, owner_type) 已在队列则跳过(幂等)。

        dual-owner box 由调用方 push 两次(user+agent owner),按 (box_id, owner_type) 去重——
        同 owner 重复 push(seal 重试)跳过,不同 owner_type 各保留一项(BUG-3)。

        Returns:
            True 新入队;False 已在队列(幂等跳过)。
        """
        with self._lock:
            for it in self._items:
                if it.box_id == box_id and it.owner_type == owner_type:
                    return False
            self._items.append(_PendingItem(box_id, owner_type, owner_id))
            return True

    def snapshot(self, owner_type: str, owner_id: str) -> List[Dict[str, Any]]:
        """取该 owner 全部待处理 box 快照(不清空,at-least-once)。

        供 overall handler 每轮调:取该 owner 全部 box 处理完(分类合并到 range=ALL 场景 +
        ack),不清空——ack 才移除,保证 handler 崩溃后下轮仍含未消费 box。

        Returns:
            [{box_id, retries}, ...] 插入序(旧→新);该 owner 无待处理返回 []。
        """
        with self._lock:
            return [it.to_dict() for it in self._items if it.matches(owner_type, owner_id)]

    def ack(self, owner_type: str, owner_id: str, box_ids: Set[str]) -> None:
        """消费成功移除指定 box_ids(仅移该 owner 的)。"""
        if not box_ids:
            return
        with self._lock:
            self._items = [
                it for it in self._items
                if not (it.matches(owner_type, owner_id) and it.box_id in box_ids)
            ]

    def incr_retries(self, owner_type: str, owner_id: str, box_ids: Set[str]) -> None:
        """消费失败:对应 box retries+1,达 MAX_RETRIES 移除(跳过不再重试)。"""
        if not box_ids:
            return
        with self._lock:
            kept: List[_PendingItem] = []
            for it in self._items:
                if it.matches(owner_type, owner_id) and it.box_id in box_ids:
                    it.retries += 1
                    if it.retries >= self.MAX_RETRIES:
                        logger.warning(
                            "MemBoxPendingQueue: box %s reached MAX_RETRIES=%d, drop "
                            "(owner_type=%s owner_id=%s)",
                            it.box_id, self.MAX_RETRIES, owner_type, owner_id,
                        )
                        continue
                kept.append(it)
            self._items = kept

    # ------------------------------------------------------------------
    # 兼容接口(破坏式 drain,供旧调用/测试;生产 overall handler 用 snapshot+ack)
    # ------------------------------------------------------------------

    def drain(self, owner_type: str, owner_id: str) -> List[str]:
        """取出该 owner 全部待处理 box_id 并清空(破坏式,兼容旧调用/测试)。

        生产 overall handler 已改用 snapshot+ack(at-least-once);本方法保留供测试与
        旧调用方,语义为取走即清。
        """
        with self._lock:
            ids = [it.box_id for it in self._items if it.matches(owner_type, owner_id)]
            if ids:
                self._items = [it for it in self._items if not it.matches(owner_type, owner_id)]
        return ids

    def has_pending(self, owner_type: str, owner_id: str) -> bool:
        with self._lock:
            return any(it.matches(owner_type, owner_id) for it in self._items)

    def pending_owners(self) -> List[Tuple[str, str]]:
        with self._lock:
            seen: List[Tuple[str, str]] = []
            seen_set: Set[Tuple[str, str]] = set()
            for it in self._items:
                key = (it.owner_type, it.owner_id)
                if key not in seen_set:
                    seen_set.add(key)
                    seen.append(key)
            return seen

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
