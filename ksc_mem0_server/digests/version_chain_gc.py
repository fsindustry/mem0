"""版本链裁剪 daemon(VersionChainGC):周期裁剪所有 owner 的超期 COMPLETED 版本链项 + 删 memscene 物理记录。

迁移自参考库 digests/version_chain_gc.py(pg 适配:interval 而非 croniter;无 WatchdogMixin/reload 锁,
对齐 feat daemon.py/gc.py 风格)。防版本链 JSON 无界增长 + memscene 物理堆积 + detail/versions 读放大。

overall_handler._generate_all_overview 在每次 all 总览 COMPLETED 时把新 record_id 追加到链首(无裁剪)。
长期不活跃的 owner 链里的超期 COMPLETED 永远不被清 → 链无界增长。本 daemon 兜底:枚举所有 owner
(list_all_owners)→ 裁剪超期 COMPLETED 链项 + 删其 memscene 物理记录。

裁剪判据(每条链项):
  - 占位(__inflight__/__fail__)/空串 → 保留(生成流程标记,非真实记录);
  - memscene 记录缺失 → 保留(无法判定,不擅自删链项);
  - status != COMPLETED → 保留(只裁剪 COMPLETED,GENERATING/FAILED 不动);
  - 完成时间(last_update_time 回退 updated_at) >= now - retention_days → 保留(未过期);
  - 否则(超期 COMPLETED)→ 从链移除 + 删 memscene 物理记录。
retention_days <= 0 禁用裁剪。

并发安全:与 overall_handler._generate_all_overview 的版本链 read-modify-write 可能并发。feat 无
per-owner 锁(配套项 7 待做),本 daemon 单轮内对每 owner 一次 read-modify-write,窗口小;最坏与
generate 并发改同一链 lost-update。后续配套 per-owner 锁接入后天然串行。当前优先兜底裁剪,风险
(并发 lost-update)低于不裁剪(无界增长)。
"""

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import List

from .settings_store import DigestsSettingsStore
from .vector_store import MemSceneStore

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 7
DEFAULT_GC_INTERVAL_SECONDS = 86400.0  # 每天一轮

_PLACEHOLDER_PREFIX = "__"


class VersionChainGC:
    """版本链裁剪 daemon:周期枚举所有 owner 裁剪超期 COMPLETED 版本链。"""

    def __init__(
        self,
        settings_store: DigestsSettingsStore,
        memscene_store: MemSceneStore,
        interval: float = DEFAULT_GC_INTERVAL_SECONDS,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        lease=None,
    ) -> None:
        self._settings_store = settings_store
        self._memscene_store = memscene_store
        self._interval = interval
        self.retention_days = retention_days
        self._lease = lease  # 全局 leader 租约(None 时跳过 is_leader 检查)

    def trim_once(self) -> int:
        """单轮裁剪:枚举所有 owner → 裁剪超期 COMPLETED 链项 + 删物理记录。返回处理的 owner 数。

        list_all_owners 异常降级返回 0。单个 owner 裁剪内部 try/except 不抛(读链/写链/删物理任一失败
        记日志),故某 owner 失败不中断,继续下一个。
        """
        if self.retention_days <= 0:
            return 0
        try:
            owners = self._settings_store.list_all_owners()
        except Exception:
            logger.exception("VersionChainGC: list_all_owners failed, skip round")
            return 0
        pruned_owners = 0
        for entry in owners or []:
            # list_all_owners 返回 (owner_type, owner_id, schedule_time, chain, updated_at)
            owner_type = entry[0] if len(entry) > 0 else None
            owner_id = entry[1] if len(entry) > 1 else None
            if not owner_type or not owner_id:
                continue
            try:
                if self._prune_owner(owner_type, owner_id):
                    pruned_owners += 1
            except Exception:
                logger.warning("VersionChainGC: prune failed (owner_type=%s owner_id=%s)", owner_type, owner_id)
        if pruned_owners:
            logger.info("VersionChainGC: processed %d owners (prune attempted)", pruned_owners)
        return pruned_owners

    def _prune_owner(self, owner_type: str, owner_id: str) -> bool:
        """裁剪单个 owner 的超期 COMPLETED 链项 + 删物理记录。返回是否有改动。"""
        chain = self._settings_store.get_version_chain(owner_type, owner_id)
        if not chain:
            return False
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        # 批量取回链项对应的 memscene 记录(占位/空串查不到自然跳过)
        real_ids = [rid for rid in chain if rid and not rid.startswith(_PLACEHOLDER_PREFIX)]
        records = {}
        if real_ids:
            try:
                records = self._memscene_store.get_many(real_ids)
            except Exception:
                logger.warning(
                    "VersionChainGC: get_many failed, skip prune (owner_type=%s owner_id=%s)",
                    owner_type, owner_id,
                )
                return False
        kept: List[str] = []
        removed_ids: List[str] = []
        for rid in chain:
            if not rid or rid.startswith(_PLACEHOLDER_PREFIX):
                kept.append(rid)  # 占位/空 → 保留
                continue
            rec = records.get(rid)
            if rec is None:
                kept.append(rid)  # 记录缺失 → 保留(不擅自删链项)
                continue
            payload = rec.get("payload") or {}
            if payload.get("status") != "COMPLETED":
                kept.append(rid)  # 非 COMPLETED → 保留
                continue
            if not self._is_expired(payload, cutoff):
                kept.append(rid)  # 未过期 → 保留
                continue
            # 超期 COMPLETED → 移除链项 + 删物理记录
            removed_ids.append(rid)
        if not removed_ids:
            return False
        # 先删物理记录(best-effort),再写回裁剪后的链。物理删失败不阻断链裁剪(链项已移除,残留物理
        # 记录由 MemSceneGC 兜底清——此时链已无该项,chain_referenced 不再保护它)。
        for rid in removed_ids:
            try:
                self._memscene_store.delete(rid)
            except Exception:
                logger.warning("VersionChainGC: delete memscene failed record_id=%s", rid)
        try:
            self._settings_store.update_version_chain(owner_type, owner_id, kept)
        except Exception:
            logger.exception(
                "VersionChainGC: update_version_chain failed (owner_type=%s owner_id=%s)",
                owner_type, owner_id,
            )
            return False
        logger.info(
            "VersionChainGC: pruned %d expired COMPLETED chain entries (owner_type=%s owner_id=%s)",
            len(removed_ids), owner_type, owner_id,
        )
        return True

    @staticmethod
    def _is_expired(payload: dict, cutoff: datetime) -> bool:
        """记录完成时间(last_update_time 回退 updated_at)是否早于 cutoff。无法解析 → 未过期(保守保留)。"""
        ts = payload.get("last_update_time") or payload.get("updated_at") or ""
        if not ts:
            return False
        try:
            t = datetime.fromisoformat(ts)
        except (ValueError, TypeError):
            return False
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return t < cutoff

    def run_forever(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(self._interval):
            # 全局单 leader:非 leader 跳过整轮。lease 为 None 时直跑(单实例/测试)。
            if self._lease is not None and not self._lease.is_leader():
                continue
            try:
                self.trim_once()
            except Exception:
                logger.exception("VersionChainGC round failed")
