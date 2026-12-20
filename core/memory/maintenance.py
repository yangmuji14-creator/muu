"""记忆维护器 — 衰减落盘、向量健康诊断/重建、孤儿向量清理与生命周期归档。

从 ``MemoryManager`` 拆分出的后台/维护职责，保持零循环导入与完整并发安全性。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

from loguru import logger

from .constants import (
    CLEANUP_COLUMNS,
    DECAY_COLUMNS,
    DECAY_FLUSH_INTERVAL,
)
from .models import Memory


class MemoryMaintenance:
    """记忆维护子系统（由 ``MemoryManager`` 门面持有并委托调用）。"""

    def __init__(self, owner: Any):
        self._owner = owner
        self._decay_flushed_at: dict[str, float] = {}
        self._decay_lock = threading.Lock()
        self._last_lifecycle_summaries: list[Any] = []

    # ────────── 衰减落盘 ──────────

    def flush_decay(
        self, user_id: str, memories: list[Memory], force: bool = False
    ) -> int:
        """把衰减后的 ``forget_score`` 写回数据库（按用户节流）。"""
        now = time.monotonic()
        interval = float(
            getattr(self._owner, "DECAY_FLUSH_INTERVAL", DECAY_FLUSH_INTERVAL)
        )
        with self._decay_lock:
            last = self._decay_flushed_at.get(user_id)
            if not force and last is not None and now - last < interval:
                return 0

        changed = [m for m in memories if not m.archived and not m.is_superseded]
        if not changed:
            return 0
        try:
            written = self._owner._storage.update_many(
                user_id, changed, columns=DECAY_COLUMNS
            )
        except Exception as e:
            logger.warning(f"Failed to persist forget_score for {user_id}: {e}")
            return 0
        with self._decay_lock:
            self._decay_flushed_at[user_id] = now
        logger.debug(f"Persisted forget_score for {written} memories of {user_id}")
        return written

    def apply_decay(self, user_id: str) -> int:
        """显式触发记忆衰减并立即落库，返回被衰减影响的记忆数。"""
        memories = self._owner._storage.load(user_id)
        result = self._owner._decay_system.apply_forget_decay(user_id, memories)
        self.flush_decay(user_id, memories, force=True)
        logger.info(f"Decay applied for {user_id}: {result} affected")
        return result

    # ────────── 向量诊断与重建 ──────────

    def embedding_status(self) -> dict:
        """嵌入器与向量库的当前状态（供诊断接口使用）。"""
        embedder = self._owner._embedder
        vector_store = self._owner._vector_store
        ready = bool(embedder and embedder.available)
        status = {
            "ready": ready,
            "dimension": getattr(embedder, "dimension", 0) if embedder else 0,
            "model_source": getattr(embedder, "model_source", "") if embedder else "",
            "error": getattr(embedder, "init_error", None) if embedder else None,
            "indexed_by_user": {},
            "missing": 0,
            "orphaned": 0,
        }
        if not vector_store:
            return status
        try:
            for user_id in self._owner._storage.list_users():
                total = self._owner._storage.count(user_id)
                indexed = vector_store.count(user_id)
                status["indexed_by_user"][user_id] = {
                    "memories": total,
                    "indexed": indexed,
                }
                if indexed < total:
                    status["missing"] += total - indexed
                elif indexed > total:
                    status["orphaned"] += indexed - total
        except Exception as e:
            logger.debug(f"embedding_status failed: {e}")
        return status

    def reindex_all(self, user_id: str | None = None, force: bool = False) -> dict:
        """为已有记忆补建向量索引，并同步清理孤儿向量。"""
        result = {"users": 0, "indexed": 0, "skipped": 0, "failed": 0, "pruned": 0}
        embedder = self._owner._embedder
        vector_store = self._owner._vector_store
        if not embedder or not vector_store:
            return result
        if not embedder.available:
            logger.warning(
                "Reindex skipped: embedder unavailable — "
                "semantic recall is degraded to importance ordering"
            )
            return result

        users = [user_id] if user_id else self._owner._storage.list_users()
        for uid in users:
            if not uid:
                continue
            result["users"] += 1
            try:
                memories = self._owner._storage.load(uid)
            except Exception as e:
                logger.warning(f"Reindex skipped for {uid}: {e}")
                result["failed"] += 1
                continue

            if force and vector_store:
                vector_store.delete_all(uid)

            existing = set() if force else self.existing_vector_ids(uid)
            if existing:
                alive_ids = {m.id for m in memories}
                orphans = existing - alive_ids
                for orphan_id in orphans:
                    try:
                        if vector_store.delete(uid, orphan_id):
                            result["pruned"] += 1
                    except Exception as e:
                        logger.warning(
                            f"Orphan vector delete failed for [{orphan_id}]: {e}"
                        )
                existing = existing & alive_ids

            pending = [m for m in memories if m.id not in existing]
            result["skipped"] += len(memories) - len(pending)
            if not pending:
                continue

            texts = [m.content for m in pending]
            vecs = embedder.embed_batch(texts)
            if not vecs or len(vecs) != len(pending):
                logger.warning(f"Reindex failed for {uid}: embedding batch mismatch")
                result["failed"] += len(pending)
                continue

            for mem, vec in zip(pending, vecs):
                try:
                    vector_store.add(uid, mem.id, mem.content, vec, mem.created_at)
                    result["indexed"] += 1
                except Exception as e:
                    logger.warning(f"Reindex insert failed for [{mem.id}]: {e}")
                    result["failed"] += 1

        if result["indexed"] or result["pruned"]:
            logger.info(
                f"Vector reindex: {result['indexed']} indexed, "
                f"{result['skipped']} skipped, {result['failed']} failed, "
                f"{result['pruned']} orphans pruned"
            )
        return result

    def existing_vector_ids(self, user_id: str) -> set[str]:
        """一次查出已建索引的 ``memory_id`` 集合（避免逐条查询）。"""
        vector_store = self._owner._vector_store
        if not vector_store:
            return set()
        try:
            return {r["memory_id"] for r in vector_store.list_all(user_id)}
        except Exception as e:
            logger.debug(f"list_all vectors failed: {e}")
            return set()

    # ────────── 裁剪、孤儿向量与生命周期维护 ──────────

    def cleanup_old_memories(
        self, memories: list[Memory], user_id: str | None = None,
    ) -> list[Memory]:
        """清理旧记忆：先归档「该忘的」，再按重要度 + 遗忘评分裁剪到上限。"""
        decay = self._owner._decay_system
        lifecycle = (
            self._owner._lifecycle_manager
            if getattr(self._owner, "_use_lifecycle_manager", False)
            else None
        )

        # 若启用生命周期管理，在修改 archived 之前生成归档聚类摘要
        lifecycle_archive_ids: set[str] = set()
        if lifecycle is not None:
            now = datetime.now()
            active_map = {
                m.id: m.to_dict()
                for m in memories
                if not m.is_superseded and not m.archived
            }
            if active_map:
                summaries = lifecycle.archive_old_memories(active_map)
                self._last_lifecycle_summaries = summaries
                for summary in summaries:
                    lifecycle_archive_ids.update(summary.original_ids)
                for mid, mem_dict in active_map.items():
                    if lifecycle.is_archive_candidate(mem_dict, now):
                        lifecycle_archive_ids.add(mid)

        for m in memories:
            m.forget_score = decay.calculate_forget_score(m)
            if not m.is_superseded and (
                decay.should_archive(m) or m.id in lifecycle_archive_ids
            ):
                decay.archive_memory(m)

        archived = [m for m in memories if m.archived]
        active = [m for m in memories if not m.archived]

        superseded = [m for m in active if m.is_superseded]
        candidates = [m for m in active if not m.is_superseded]

        target = self._owner._max_memories
        if len(candidates) <= target:
            return candidates + superseded + archived

        candidates.sort(
            key=lambda m: (m.level, 1.0 - m.forget_score, m.last_accessed),
            reverse=True,
        )
        kept = candidates[:target]
        dropped = candidates[target:]
        self.prune_orphan_vectors(user_id, dropped)
        removed = len(dropped)
        logger.info(f"Cleaned up {removed} old memories (archived {len(archived)})")
        return kept + superseded + archived

    def prune_orphan_vectors(
        self, user_id: str | None, dropped: list[Memory],
    ) -> int:
        """删除被裁剪记忆对应的向量，返回成功删除的条数。"""
        vector_store = self._owner._vector_store
        if not user_id or not dropped or not vector_store:
            return 0
        deleted = 0
        for m in dropped:
            try:
                if vector_store.delete(user_id, m.id):
                    deleted += 1
            except Exception as e:
                logger.warning(f"Vector delete failed for dropped [{m.id}]: {e}")
        if deleted:
            logger.debug(f"Pruned {deleted} orphan vectors for {user_id}")
        return deleted

    def run_lifecycle_maintenance(self, user_id: str) -> dict[str, Any]:
        """运行单用户的生命周期归档与遗忘扫描（仅在启用生命周期管理时生效）。"""
        lifecycle = (
            self._owner._lifecycle_manager
            if getattr(self._owner, "_use_lifecycle_manager", False)
            else None
        )
        if lifecycle is None:
            return {
                "enabled": False,
                "archived": 0,
                "summaries": [],
                "forgotten_ids": [],
                "report": {},
            }

        memories = self._owner._storage.load(user_id)
        if not memories:
            return {
                "enabled": True,
                "archived": 0,
                "summaries": [],
                "forgotten_ids": [],
                "report": lifecycle.get_lifecycle_report({}),
            }

        mem_map = {m.id: m.to_dict() for m in memories}
        forgotten_ids = lifecycle.mark_for_forgetting(list(mem_map.keys()), mem_map)
        summaries = lifecycle.archive_old_memories(mem_map)
        report = lifecycle.get_lifecycle_report(mem_map)
        self._last_lifecycle_summaries = summaries

        archive_targets: set[str] = set()
        for summary in summaries:
            archive_targets.update(summary.original_ids)
        archive_targets.update(forgotten_ids)

        decay = self._owner._decay_system
        dirty: list[Memory] = []
        archived_count = 0
        for m in memories:
            old_score = m.forget_score
            old_archived = m.archived
            m.forget_score = decay.calculate_forget_score(m)
            if (
                not m.archived
                and not m.is_superseded
                and m.level < 3
                and m.id in archive_targets
            ):
                decay.archive_memory(m)
                archived_count += 1
            if m.archived != old_archived or abs(m.forget_score - old_score) > 1e-9:
                dirty.append(m)

        if dirty:
            self._owner._storage.update_many(user_id, dirty, columns=CLEANUP_COLUMNS)

        logger.info(
            f"Lifecycle maintenance for {user_id}: archived={archived_count}, "
            f"summaries={len(summaries)}, forgotten={len(forgotten_ids)}"
        )
        return {
            "enabled": True,
            "archived": archived_count,
            "summaries": summaries,
            "forgotten_ids": forgotten_ids,
            "report": report,
        }


__all__ = ["MemoryMaintenance"]
