"""MemSceneGC:清理 range=ALL 无 membox 指向且不被版本链引用的过期 memscene。

迁移自参考库 digests/memscene_gc.py,简化:interval 而非 croniter;pg 适配(list_all 无 scope 扫 membox)。
判据(四者全满足才删):
  ① range ∈ {ALL, ALL_SNAPSHOT};
  ② updated_at < cutoff(默认 1800s);
  ③ scene_id 不被任何 membox 的 user_scene_ids/agent_scene_ids 指向(内置前缀 all/hour:/day:/range: 不算真实指向);
  ④ record_id 不被任何 owner 的版本链引用(版本链 digest_version_chain 里的 all 总览 record_id,
    + 各 all 总览 payload.merged_from_scene_ids 指向的中间场景/副本 record_id)。被版本链引用则保留,
    即便过期且无 membox 指向——保护 reader 溯源不缺数据。settings_store 为 None(测试未注入)时跳过本保护。
"""

import logging
import threading
from datetime import datetime, timedelta, timezone

from .constants import is_builtin_scene
from .vector_store import MemBoxStore, MemSceneStore

logger = logging.getLogger(__name__)

DEFAULT_GC_MAX_AGE_SECONDS = 1800

# 单轮 GC 扫 membox / 删 memscene 的上限(防一次过多,分多轮消化)。
_GC_SCAN_BATCH = 2000


class MemSceneGC:
    def __init__(
        self,
        membox_store: MemBoxStore,
        memscene_store: MemSceneStore,
        interval: float = 3600.0,
        settings_store=None,
        lease=None,
    ) -> None:
        self._membox_store = membox_store
        self._memscene_store = memscene_store
        self._settings_store = settings_store  # 供版本链引用保护(None 时跳过该保护)
        self._lease = lease  # 全局 leader 租约(None 时跳过 is_leader 检查,单实例直跑)
        self._interval = interval

    def gc_once(self, max_age: int = DEFAULT_GC_MAX_AGE_SECONDS) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age)).isoformat()
        # ① 反向扫 membox 收集被引用 scene_id(过滤内置前缀)
        referenced = self._collect_referenced_scene_ids()
        # ①.5 收集被版本链引用的 record_id(all 总览链项 + 其 merged_from_scene_ids 溯源),保护不清
        chain_referenced = self._collect_chain_referenced_record_ids()
        if chain_referenced:
            logger.debug("MemSceneGC: %d record_ids protected by version chain", len(chain_referenced))
        deleted = 0
        total_candidates = 0
        for scan_range in ("ALL", "ALL_SNAPSHOT"):
            try:
                candidates = self._memscene_store.list_stale_all(scan_range, cutoff, top_k=_GC_SCAN_BATCH)
            except Exception:
                logger.exception("MemSceneGC list_stale_all failed range=%s", scan_range)
                continue
            total_candidates += len(candidates)
            for item in candidates:
                payload = item.get("payload") or {}
                scene_id = payload.get("scene_id") or ""
                record_id = item.get("id")
                # ③ 空 scene_id 或仍被 membox 指向 → 保留
                if not scene_id or scene_id in referenced:
                    continue
                # ④ 被版本链引用(all 总览自身或其 merged_from 溯源)→ 保留
                if record_id and record_id in chain_referenced:
                    continue
                try:
                    if self._memscene_store.delete(record_id):
                        deleted += 1
                except Exception:
                    logger.warning("MemSceneGC delete failed id=%s", record_id)
        if deleted:
            logger.info(
                "MemSceneGC deleted %d stale memscene (candidates=%d, referenced=%d, chain_protected=%d)",
                deleted, total_candidates, len(referenced), len(chain_referenced),
            )
        return deleted

    def _collect_referenced_scene_ids(self) -> set:
        """扫所有 membox 收集被引用的 scene_id 集合(user_scene_ids + agent_scene_ids 并集)。

        pg MemBoxStore.list_all 无 scope 全表扫(跨 owner 引用)。过滤内置前缀(is_builtin_scene),
        只收真实场景 scene_id。
        """
        referenced: set = set()
        try:
            boxes = self._membox_store.list_all(limit=_GC_SCAN_BATCH)
        except Exception:
            logger.exception("MemSceneGC list_all membox failed")
            return referenced
        for mb in boxes:
            payload = mb.get("payload") or {}
            for key in ("user_scene_ids", "agent_scene_ids"):
                for sid in payload.get(key) or []:
                    if sid and not is_builtin_scene(sid):
                        referenced.add(sid)
        return referenced

    def _collect_chain_referenced_record_ids(self) -> set:
        """收集被版本链引用的 record_id 集合,供 GC 保护(被引用则不清)。

        两类 record_id 受保护:
          ① 版本链 digest_version_chain 里的 all 总览记录 id(chain 本身存的就是 all 总览 record_id);
          ② 各 all 总览记录 payload.merged_from_scene_ids 指向的中间场景/副本 record_id(reader 反查依赖)。
        settings_store 为 None(测试未注入)时返回空集合(不保护,保持原有行为)。
        """
        if self._settings_store is None:
            return set()
        protected: set = set()
        try:
            owners = self._settings_store.list_all_owners()
        except Exception:
            logger.exception("MemSceneGC list_all_owners for chain protection failed")
            return protected
        chain_ids: list = []
        for entry in owners or []:
            # list_all_owners 返回 (owner_type, owner_id, schedule_time, chain, updated_at),chain 在 index 3
            chain = entry[3] if len(entry) > 3 else None
            for rid in chain or []:
                if rid:
                    chain_ids.append(rid)
        if not chain_ids:
            return protected
        protected.update(chain_ids)
        # 批量取回 all 总览记录,收集 merged_from_scene_ids 指向的 record_id
        try:
            by_id = self._memscene_store.get_many(chain_ids)
        except Exception:
            logger.warning("MemSceneGC get_many for merged_from protection failed, protect chain ids only")
            return protected
        for item in by_id.values():
            payload = item.get("payload") or {}
            for rid in payload.get("merged_from_scene_ids") or []:
                if rid:
                    protected.add(rid)
        return protected

    def run_forever(self, stop_event: threading.Event) -> None:
        while not stop_event.wait(self._interval):
            # 全局单 leader:非 leader 跳过整轮(多实例只一个跑 GC)。lease 为 None 时直跑(单实例/测试)。
            if self._lease is not None and not self._lease.is_leader():
                continue
            try:
                self.gc_once()
            except Exception:
                logger.exception("MemSceneGC round failed")
