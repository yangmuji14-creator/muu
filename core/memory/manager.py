"""记忆管理器 — 核心 CRUD + 智能评分 + 冲突检测 + 检索/维护门面

集成双层评分（规则 + LLM）、结构化分类、语义向量搜索、记忆冲突检测，
并通过 ``MemoryRetriever`` 与 ``MemoryMaintenance`` 拆分检索与维护职责。
四个记忆优化模块（``LiteEmbedder``、``DynamicGateSystem``、``CausalLinker``、
``MemoryLifecycleManager``）均支持通过配置开关或构造函数参数显式启用。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from .causal_linker import CausalLinker
from .conflict_resolver import MemoryConflictResolver
from .constants import (
    ACCESS_COLUMNS,
    CATEGORY_NAMES,
    CLEANUP_COLUMNS,
    DECAY_COLUMNS,
    DECAY_FLUSH_INTERVAL,
    MIN_SEMANTIC_SIMILARITY,
    RECALL_CANDIDATE_LIMIT,
    RELATIVE_SIMILARITY_RATIO,
    TOKEN_RE,
    _CJK_RE,
    keyword_tokens as _keyword_tokens,
)
from .decay import MemoryDecaySystem
from .dynamic_gate import DynamicGateSystem
from .lifecycle_manager import MemoryLifecycleManager
from .maintenance import MemoryMaintenance
from .models import Memory, MemoryCategory
from .retriever import MemoryRetriever
from .scorer import LLMMemoryScorer, MemoryScorer
from .storage import MemoryStorage

if TYPE_CHECKING:
    from .embedder import BaseEmbedder
    from .vector_store import VectorStore


def _load_memory_feature_flags() -> dict[str, bool]:
    """安全读取 settings.json 中的记忆优化开关（失败时全部保守回退 False）。"""
    try:
        from core.config import load_advanced

        adv = load_advanced()
        return {
            "memory_use_lite_embedder": bool(adv.get("memory_use_lite_embedder", False)),
            "memory_use_dynamic_gate": bool(adv.get("memory_use_dynamic_gate", False)),
            "memory_use_causal_linker": bool(adv.get("memory_use_causal_linker", False)),
            "memory_use_lifecycle_manager": bool(
                adv.get("memory_use_lifecycle_manager", False)
            ),
        }
    except Exception:
        return {
            "memory_use_lite_embedder": False,
            "memory_use_dynamic_gate": False,
            "memory_use_causal_linker": False,
            "memory_use_lifecycle_manager": False,
        }


def _resolve_embedder(
    embedder: "BaseEmbedder | None", use_lite_embedder: bool
) -> "BaseEmbedder | None":
    """当开启 ``memory_use_lite_embedder`` 时启用 ``LiteEmbedder``。"""
    if not use_lite_embedder:
        return embedder
    from .embedder import SentenceTransformerEmbedder
    from .embedder_lite import LiteEmbedder

    if embedder is None:
        return LiteEmbedder()
    if type(embedder) is SentenceTransformerEmbedder:
        return LiteEmbedder(model_name=getattr(embedder, "_explicit_model", None))
    return embedder


class MemoryManager:
    """记忆管理器门面

    对外保持 100% 向后兼容的统一接口，内部委托：
      - ``MemoryStorage``：SQLite 持久化
      - ``MemoryRetriever``：向量检索、混合重排、动态闸门、因果加权与 prompt 格式化
      - ``MemoryMaintenance``：衰减落盘、向量重建、孤儿清理与生命周期归档
    """

    MIN_SEMANTIC_SIMILARITY = MIN_SEMANTIC_SIMILARITY
    RELATIVE_SIMILARITY_RATIO = RELATIVE_SIMILARITY_RATIO
    DECAY_FLUSH_INTERVAL = DECAY_FLUSH_INTERVAL
    RECALL_CANDIDATE_LIMIT = RECALL_CANDIDATE_LIMIT
    CATEGORY_NAMES = CATEGORY_NAMES

    def __init__(
        self,
        data_dir: str | Path,
        max_memories: int = 500,
        llm=None,
        embedder: "BaseEmbedder | None" = None,
        vector_store: "VectorStore | None" = None,
        *,
        use_lite_embedder: bool | None = None,
        use_dynamic_gate: bool | None = None,
        use_causal_linker: bool | None = None,
        use_lifecycle_manager: bool | None = None,
        dynamic_gate: DynamicGateSystem | None = None,
        causal_linker: CausalLinker | None = None,
        lifecycle_manager: MemoryLifecycleManager | None = None,
    ):
        flags = _load_memory_feature_flags()
        self._use_lite_embedder = (
            flags["memory_use_lite_embedder"]
            if use_lite_embedder is None
            else bool(use_lite_embedder)
        )
        self._use_dynamic_gate = (
            (True if dynamic_gate is not None else flags["memory_use_dynamic_gate"])
            if use_dynamic_gate is None
            else bool(use_dynamic_gate)
        )
        self._use_causal_linker = (
            (True if causal_linker is not None else flags["memory_use_causal_linker"])
            if use_causal_linker is None
            else bool(use_causal_linker)
        )
        self._use_lifecycle_manager = (
            (
                True
                if lifecycle_manager is not None
                else flags["memory_use_lifecycle_manager"]
            )
            if use_lifecycle_manager is None
            else bool(use_lifecycle_manager)
        )

        self._storage = MemoryStorage(data_dir)
        self._scorer = MemoryScorer()
        self._llm_scorer = LLMMemoryScorer(llm)
        self._max_memories = max_memories
        self._embedder = _resolve_embedder(embedder, self._use_lite_embedder)
        self._vector_store = vector_store
        self._conflict_resolver = MemoryConflictResolver()
        self._decay_system = MemoryDecaySystem()

        self._dynamic_gate: DynamicGateSystem | None = (
            (dynamic_gate or DynamicGateSystem()) if self._use_dynamic_gate else None
        )
        self._causal_linker: CausalLinker | None = (
            (causal_linker or CausalLinker()) if self._use_causal_linker else None
        )
        self._lifecycle_manager: MemoryLifecycleManager | None = (
            (lifecycle_manager or MemoryLifecycleManager(decay=self._decay_system))
            if self._use_lifecycle_manager
            else None
        )

        self._retriever = MemoryRetriever(self)
        self._maintenance = MemoryMaintenance(self)
        # 兼容既有访问点（测试直接检查 _decay_flushed_at / _decay_lock）
        self._decay_flushed_at = self._maintenance._decay_flushed_at
        self._decay_lock = self._maintenance._decay_lock

    @property
    def data_dir(self) -> Path:
        """公开数据目录路径"""
        return self._storage.data_dir

    def update_gate_emotion(self, user_id: str, emotion: str) -> None:
        """记录指定用户的情绪状态供动态闸门使用（未启用时为 no-op）。"""
        if self._use_dynamic_gate and self._dynamic_gate is not None:
            self._dynamic_gate.update_emotion(emotion, user_id=user_id)

    # ---- 增 ----

    def set_llm(self, llm) -> None:
        """延迟设置 LLM（用于首次对话时初始化）"""
        self._llm_scorer._llm = llm

    async def add_memory(
        self,
        user_id: str,
        content: str,
        level: int | None = None,
        tags: list[str] | None = None,
        category: str | None = None,
        source: str = "auto",
        subject: str = "user",
    ) -> Memory | None:
        """添加一条记忆（LLM 评分 + 自动分类 + 向量索引）"""
        if level is None:
            level, _ = self._scorer.score(content)
            if self._scorer.needs_llm_evaluation(content) and self._llm_scorer._llm:
                llm_result = await self._llm_scorer.evaluate(content)
                if llm_result:
                    llm_level, llm_category = llm_result
                    level = llm_level
                    if category is None:
                        category = llm_category

        return self._add_memory_impl(
            user_id, content, level, category, tags, source, subject=subject,
        )

    def add_memory_sync(
        self,
        user_id: str,
        content: str,
        level: int | None = None,
        tags: list[str] | None = None,
        category: str | None = None,
        source: str = "auto",
        subject: str = "user",
    ) -> Memory | None:
        """同步版本 add_memory（仅规则评分，不调 LLM）"""
        if level is None:
            level, _ = self._scorer.score(content)
        return self._add_memory_impl(
            user_id, content, level, category, tags, source, subject=subject,
        )

    def _add_memory_impl(
        self,
        user_id: str,
        content: str,
        level: int,
        category: str | None,
        tags: list[str] | None,
        source: str,
        subject: str = "user",
    ) -> Memory | None:
        """记忆添加核心实现（同步）：过滤、创建、冲突检测、因果关联、持久化、向量索引。"""
        if level < 2:
            logger.debug(f"Skipping low-importance memory: {content[:30]}...")
            return None

        if category is None:
            category = Memory.classify(content)

        memory = Memory(
            id=f"mem_{uuid.uuid4().hex[:8]}",
            content=content,
            level=level,
            category=category,
            tags=tags or [],
            source=source,
            confidence=Memory.classify_confidence(content),
            subject=subject if subject in ("user", "self", "shared") else "user",
        )

        memories = self._storage.load(user_id)

        # 冲突检测
        conflicts = self._conflict_resolver.detect(memory, memories)
        for conflict in conflicts:
            conflict.superseded_by = memory.id
            memory.related_memory_ids.append(conflict.id)
            logger.info(
                f"Memory conflict: '{conflict.content[:30]}' "
                f"superseded by '{memory.content[:30]}'"
            )

        # 可选阶段：写入时识别因果前因并建立 related_memory_ids
        if self._use_causal_linker and self._causal_linker is not None and memories:
            try:
                active_candidates = [
                    {
                        "id": m.id,
                        "content": m.content,
                        "created_at": m.created_at,
                    }
                    for m in memories
                    if not m.is_superseded and not m.archived
                ]
                chains = self._causal_linker.find_causal_chains(
                    memory.id, memory.content, active_candidates
                )
                for chain in chains[:3]:
                    if (
                        chain.cause_memory_id
                        and chain.cause_memory_id not in memory.related_memory_ids
                    ):
                        memory.related_memory_ids.append(chain.cause_memory_id)
            except Exception as e:
                logger.debug(f"Causal linking on write skipped: {e}")

        memories.append(memory)
        self._storage.add(user_id, memory)

        dropped_ids: set[str] = set()
        if len(memories) > self._max_memories:
            snapshot = {m.id: (m.forget_score, m.archived) for m in memories}
            kept = self._cleanup_old_memories(memories, user_id=user_id)
            kept_ids = {m.id for m in kept}
            dropped = [m for m in memories if m.id not in kept_ids]
            dirty = [
                m for m in kept
                if (m.forget_score, m.archived) != snapshot.get(m.id)
            ]
            if dirty:
                self._storage.update_many(user_id, dirty, columns=CLEANUP_COLUMNS)
            for m in dropped:
                self._storage.delete(user_id, m.id)
                dropped_ids.add(m.id)
            logger.debug(
                f"Trimmed {len(dropped)} memories, {len(dirty)} archived"
            )

        for conflict in conflicts:
            self._storage.update(user_id, conflict)

        if memory.id in dropped_ids:
            logger.debug(
                f"Skip vector indexing for trimmed memory [{memory.id}]"
            )
        else:
            self._index_memory(user_id, memory)

        logger.info(
            f"Added memory [{memory.id}] level={level} cat={category}: "
            f"{content[:30]}..."
        )
        return memory

    def _index_memory(self, user_id: str, memory: Memory):
        """生成嵌入并写入向量库（同步）。"""
        if not self._embedder or not self._vector_store:
            return
        if not self._embedder.available:
            if not getattr(self, "_index_warned", False):
                self._index_warned = True
                logger.warning(
                    "Vector indexing disabled: embedder unavailable — "
                    "semantic recall will fall back to importance ordering"
                )
            return
        try:
            vec = self._embedder.embed(memory.content)
            if vec:
                self._vector_store.add(
                    user_id, memory.id, memory.content, vec, memory.created_at
                )
                logger.debug(f"Indexed vector for [{memory.id}]")
        except Exception as e:
            if not getattr(self, "_index_warned", False):
                self._index_warned = True
                logger.warning(
                    f"Vector indexing failed for [{memory.id}]: {e} — "
                    "memory will not be semantically searchable "
                    "(further failures logged at debug level)"
                )
            else:
                logger.debug(f"Vector indexing skipped for [{memory.id}]: {e}")

    # ---- 查 ----

    def get_memories(
        self,
        user_id: str,
        level_min: int = 1,
        level_max: int = 5,
        limit: int = 20,
        category: str | None = None,
        include_superseded: bool = False,
        min_confidence: float = 0.0,
        include_archived: bool = True,
        subject: str | None = None,
    ) -> list[Memory]:
        """获取用户记忆，按重要度和最近访问排序。"""
        memories = self._storage.load(user_id)
        self._decay_system.apply_forget_decay(user_id, memories)
        self._flush_decay(user_id, memories)

        filtered = []
        for m in memories:
            if not include_superseded and m.is_superseded:
                continue
            if not include_archived and m.archived:
                continue
            if not (level_min <= m.level <= level_max):
                continue
            if category and m.category != category:
                continue
            if m.confidence < min_confidence:
                continue
            if subject is not None and getattr(m, "subject", "user") != subject:
                continue
            filtered.append(m)
        filtered.sort(key=lambda m: (m.level, m.last_accessed), reverse=True)
        return filtered[:limit]

    def list_all_memories(
        self, user_id: str, offset: int = 0, limit: int = 10
    ) -> tuple[list[Memory], int]:
        """分页获取全部记忆（不含已被取代的）"""
        memories = self._storage.load(user_id)
        active = [m for m in memories if not m.is_superseded]
        active.sort(key=lambda m: (m.level, m.last_accessed), reverse=True)
        total = len(active)
        page = active[offset : offset + limit]
        return page, total

    def search_memories(
        self, user_id: str, keyword: str, limit: int = 10
    ) -> list[Memory]:
        """关键词搜索记忆（SQLite LIKE，排除已被取代的）"""
        results = self._storage.search(user_id, keyword, limit=limit)
        for m in results:
            m.touch()
            self._storage.update(user_id, m)
        return results

    def semantic_search(self, user_id: str, query: str, top_k: int = 5) -> list[dict]:
        """语义搜索记忆（向量 Top-K）"""
        return self._retriever.semantic_search(user_id, query, top_k=top_k)

    def _filter_searchable(
        self, user_id: str, hits: list[dict], top_k: int,
    ) -> list[dict]:
        return self._retriever.filter_searchable(user_id, hits, top_k)

    def get_memory(self, user_id: str, memory_id: str) -> Memory | None:
        """获取单条记忆"""
        return self._storage.get(user_id, memory_id)

    def memory_detail(self, user_id: str, memory_id: str) -> Memory | None:
        """获取单条记忆的完整信息（遗忘分数按当前时间实时算）。"""
        memory = self._storage.get(user_id, memory_id)
        if memory is None:
            return None
        try:
            memory.forget_score = self._decay_system.calculate_forget_score(memory)
        except Exception as e:
            logger.debug(f"forget_score calc skipped for [{memory_id}]: {e}")
        return memory

    # ---- 维护（委托 MemoryMaintenance） ----

    def _flush_decay(
        self, user_id: str, memories: list[Memory], force: bool = False
    ) -> int:
        return self._maintenance.flush_decay(user_id, memories, force=force)

    def apply_decay(self, user_id: str) -> int:
        """显式触发记忆衰减，返回被衰减影响的记忆数。"""
        return self._maintenance.apply_decay(user_id)

    def embedding_status(self) -> dict:
        """嵌入器与向量库的当前状态（供诊断接口使用）。"""
        return self._maintenance.embedding_status()

    def reindex_all(self, user_id: str | None = None, force: bool = False) -> dict:
        """为已有记忆补建向量索引并清理孤儿向量。"""
        return self._maintenance.reindex_all(user_id=user_id, force=force)

    def _existing_vector_ids(self, user_id: str) -> set[str]:
        return self._maintenance.existing_vector_ids(user_id)

    def run_lifecycle_maintenance(self, user_id: str) -> dict[str, Any]:
        """触发单用户生命周期归档/遗忘扫描（需启用 ``memory_use_lifecycle_manager``）。"""
        return self._maintenance.run_lifecycle_maintenance(user_id)

    # ---- 删 ----

    def delete_memory(self, user_id: str, memory_id: str) -> bool:
        """删除一条记忆（SQLite + 向量）"""
        deleted = self._storage.delete(user_id, memory_id)
        if deleted and self._vector_store:
            self._vector_store.delete(user_id, memory_id)
        if deleted:
            logger.info(f"Deleted memory {memory_id}")
        return deleted

    def clear_memories(self, user_id: str) -> int:
        """清空一个用户的全部记忆（SQLite + 向量），返回清掉的记忆条数。"""
        removed = self._storage.count(user_id)
        self._storage.delete_all(user_id)
        if self._vector_store:
            try:
                self._vector_store.delete_all(user_id)
            except Exception as e:
                logger.warning(f"Vector clear failed for {user_id}: {e}")
        logger.info(f"Cleared {removed} memories for {user_id}")
        return removed

    # ---- 改 ----

    def update_memory(
        self,
        user_id: str,
        memory_id: str,
        content: str | None = None,
        level: int | None = None,
        category: str | None = None,
    ) -> Memory | None:
        """更新一条记忆（内容变更时重新生成嵌入）"""
        memory = self._storage.get(user_id, memory_id)
        if not memory:
            return None
        if content is not None:
            memory.content = content
        if level is not None:
            memory.level = level
        if category is not None:
            memory.category = category
        memory.last_accessed = datetime.now().isoformat()
        self._storage.update(user_id, memory)
        if content is not None and self._embedder and self._vector_store:
            self._index_memory(user_id, memory)
        logger.info(f"Updated memory {memory_id}")
        return memory

    # ---- 上下文（委托 MemoryRetriever） ----

    def get_context_prompt(
        self,
        user_id: str,
        limit: int = 8,
        query: str | None = None,
        *,
        current_emotion: str | None = None,
        interaction_count: int | None = None,
        topic_consistency: float = 0.5,
    ) -> str:
        """生成记忆上下文 prompt。"""
        candidates = self.get_memories(
            user_id,
            level_min=2,
            limit=self.RECALL_CANDIDATE_LIMIT,
            include_archived=False,
        )
        return self._retriever.get_context_prompt(
            user_id,
            candidates,
            limit=limit,
            query=query,
            current_emotion=current_emotion,
            interaction_count=interaction_count,
            topic_consistency=topic_consistency,
        )

    def _rank_from_vector_store(
        self, user_id: str, candidates: list[Memory], query: str, limit: int,
    ) -> str | None:
        return self._retriever.rank_from_vector_store(user_id, candidates, query, limit)

    def _hybrid_rank_prompt(
        self,
        candidates: list[Memory],
        cand_vecs: list[list[float]],
        query_vec: list[float],
        limit: int,
        query: str,
        user_id: str | None = None,
    ) -> str:
        return self._retriever.hybrid_rank_prompt(
            candidates, cand_vecs, query_vec, limit, query, user_id=user_id,
        )

    def _select_by_gate(
        self, scored: list[tuple[float, float, Memory]], limit: int, query: str,
    ) -> list[Memory]:
        return self._retriever.select_by_gate(scored, limit, query)

    def _touch_selected(self, user_id: str, memories: list[Memory]) -> None:
        self._retriever.touch_selected(user_id, memories)

    def _format_memory_prompt(self, memories: list[Memory]) -> str:
        return self._retriever.format_memory_prompt(memories)

    def get_memories_by_category(
        self, user_id: str, category: str
    ) -> list[Memory]:
        """按分类获取记忆"""
        return self.get_memories(
            user_id, category=category, include_superseded=False
        )

    # ---- 导入导出 ----

    def import_memories(self, user_id: str, memories_data: list[dict]) -> int:
        """批量导入记忆（含向量索引）"""
        existing = self._storage.load(user_id)
        new_memories = [Memory.from_dict(d) for d in memories_data]
        existing.extend(new_memories)
        self._storage.save(user_id, existing)
        for m in new_memories:
            self._index_memory(user_id, m)
        logger.info(f"Imported {len(new_memories)} memories for user {user_id}")
        return len(new_memories)

    def export_memories(self, user_id: str) -> list[Memory]:
        """导出所有记忆（不含已被取代的）"""
        memories = self._storage.load(user_id)
        return [m for m in memories if not m.is_superseded]

    # ---- 内部清理（委托 MemoryMaintenance） ----

    def _cleanup_old_memories(
        self, memories: list[Memory], user_id: str | None = None,
    ) -> list[Memory]:
        return self._maintenance.cleanup_old_memories(memories, user_id=user_id)

    def _prune_orphan_vectors(
        self, user_id: str | None, dropped: list[Memory],
    ) -> int:
        return self._maintenance.prune_orphan_vectors(user_id, dropped)


__all__ = [
    "ACCESS_COLUMNS",
    "CLEANUP_COLUMNS",
    "DECAY_COLUMNS",
    "Memory",
    "MemoryCategory",
    "MemoryManager",
    "TOKEN_RE",
    "_CJK_RE",
    "_keyword_tokens",
]
