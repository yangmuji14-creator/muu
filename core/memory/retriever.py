"""记忆检索与混合重排器。

从 ``MemoryManager`` 拆分出的纯检索/排序/prompt 格式化职责：
  - 向量索引快路径（复用 ``memory_vectors``）与现算回退路径
  - 语义相似度 × 0.5 + 重要度 × 0.3 + 时效 × 0.2 混合评分
  - 可选配置开关接入 ``DynamicGateSystem``（动态闸门）与 ``CausalLinker``（因果加权）
  - 相对闸门、内容指纹去重、访问计数回写与 prompt 格式化
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
from loguru import logger

from .constants import (
    ACCESS_COLUMNS,
    CATEGORY_NAMES,
    MIN_SEMANTIC_SIMILARITY,
    RELATIVE_SIMILARITY_RATIO,
    keyword_tokens,
)
from .models import Memory


def format_memory_prompt(
    memories: list[Memory],
    category_names: dict[str, str] | None = None,
) -> str:
    """格式化记忆列表为 prompt 文本。"""
    if not memories:
        return ""
    names = CATEGORY_NAMES if category_names is None else category_names
    lines = ["【与当前话题相关的记忆】"]
    for m in memories:
        stars = "⭐" * m.level
        cat = names.get(m.category, "")
        cat_tag = f"[{cat}]" if cat else ""
        lines.append(f"- {stars} {cat_tag} {m.content}")
    return "\n".join(lines)


class MemoryRetriever:
    """记忆检索器（由 ``MemoryManager`` 门面持有并委托调用）。

    通过持有 ``owner`` 引用动态读取存储、嵌入器、向量库及可选优化模块，
    既避免循环导入，也保证测试中对 manager 成员的 monkeypatch 生效。
    """

    def __init__(self, owner: Any):
        self._owner = owner

    # ────────── 语义检索（管理界面 / 直接检索） ──────────

    def semantic_search(self, user_id: str, query: str, top_k: int = 5) -> list[dict]:
        """语义搜索记忆（向量 Top-K），过滤已取代、已归档与孤儿向量。"""
        embedder = self._owner._embedder
        vector_store = self._owner._vector_store
        if not embedder or not vector_store or not embedder.available:
            return []
        try:
            vec = embedder.embed(query)
            if not vec:
                return []
            raw = vector_store.search(user_id, vec, top_k=max(top_k * 4, 20))
        except Exception as e:
            logger.debug(f"Semantic search failed: {e}")
            return []
        return self.filter_searchable(user_id, raw, top_k)

    def filter_searchable(
        self, user_id: str, hits: list[dict], top_k: int,
    ) -> list[dict]:
        """按 ``memories`` 表的作废/归档状态过滤向量检索结果。"""
        if not hits:
            return []
        try:
            alive = {m.id: m for m in self._owner._storage.load(user_id)}
        except Exception as e:
            logger.warning(f"semantic_search state lookup failed for {user_id}: {e}")
            return []
        out: list[dict] = []
        for hit in hits:
            mem = alive.get(hit["memory_id"])
            if mem is None or mem.is_superseded or mem.archived:
                continue
            out.append(hit)
            if len(out) >= top_k:
                break
        return out

    # ────────── 对话上下文召回与混合重排 ──────────

    def _resolve_thresholds(
        self,
        user_id: str | None,
        *,
        current_emotion: str | None = None,
        interaction_count: int | None = None,
        topic_consistency: float = 0.5,
    ) -> tuple[float, float]:
        """解析本轮召回使用的 (absolute_min, relative_ratio) 阈值对。"""
        base_abs = float(
            getattr(self._owner, "MIN_SEMANTIC_SIMILARITY", MIN_SEMANTIC_SIMILARITY)
        )
        base_rel = float(
            getattr(self._owner, "RELATIVE_SIMILARITY_RATIO", RELATIVE_SIMILARITY_RATIO)
        )
        if (
            getattr(self._owner, "_use_dynamic_gate", False)
            and getattr(self._owner, "_dynamic_gate", None) is not None
        ):
            gate = self._owner._dynamic_gate
            eff_count = (
                interaction_count
                if interaction_count is not None
                else gate.next_interaction_count(user_id)
            )
            threshold = gate.compute_threshold(
                user_interaction_count=eff_count,
                current_emotion=current_emotion,
                conversation_topic_consistency=topic_consistency,
                user_id=user_id,
            )
            return threshold.absolute_min, threshold.relative_ratio
        return base_abs, base_rel

    def get_context_prompt(
        self,
        user_id: str,
        candidates: list[Memory],
        limit: int = 8,
        query: str | None = None,
        *,
        current_emotion: str | None = None,
        interaction_count: int | None = None,
        topic_consistency: float = 0.5,
    ) -> str:
        """从候选记忆中排序、过滤并生成记忆上下文 prompt。"""
        if not candidates:
            return ""

        embedder = self._owner._embedder
        if query and embedder and embedder.available:
            abs_min, rel_ratio = self._resolve_thresholds(
                user_id,
                current_emotion=current_emotion,
                interaction_count=interaction_count,
                topic_consistency=topic_consistency,
            )

            # 路径 1：读已建好的向量索引
            indexed = self.rank_from_vector_store(
                user_id,
                candidates,
                query,
                limit,
                abs_min=abs_min,
                rel_ratio=rel_ratio,
            )
            if indexed is not None:
                return indexed

            # 路径 2：向量表没覆盖到，退回现算
            try:
                query_vec = embedder.embed(query)
                if query_vec is not None:
                    candidate_texts = [m.content for m in candidates]
                    cand_vecs = embedder.embed_batch(candidate_texts)
                    if cand_vecs and len(cand_vecs) == len(candidates):
                        return self.hybrid_rank_prompt(
                            candidates,
                            cand_vecs,
                            query_vec,
                            limit,
                            query,
                            user_id=user_id,
                            abs_min=abs_min,
                            rel_ratio=rel_ratio,
                        )
            except Exception as e:
                logger.warning(
                    f"Hybrid ranking failed, falling back to importance "
                    f"ordering: {e}"
                )

        # 降级路径：按重要度排列
        candidates.sort(key=lambda m: (m.level, m.last_accessed), reverse=True)
        return self.format_memory_prompt(candidates[:limit])

    def rank_from_vector_store(
        self,
        user_id: str,
        candidates: list[Memory],
        query: str,
        limit: int,
        *,
        abs_min: float | None = None,
        rel_ratio: float | None = None,
    ) -> str | None:
        """用 ``memory_vectors`` 里已存的向量给候选记忆打分并排序。"""
        vector_store = self._owner._vector_store
        embedder = self._owner._embedder
        if not vector_store or not embedder:
            return None
        try:
            indexed = vector_store.list_all(user_id)
        except Exception as e:
            logger.debug(f"vector list_all failed, fallback to live embed: {e}")
            return None
        if not indexed:
            return None

        cand_ids = {m.id for m in candidates}
        vec_by_id = {row["memory_id"]: row for row in indexed}
        if not cand_ids <= set(vec_by_id):
            if not getattr(self._owner, "_incomplete_index_warned", False):
                self._owner._incomplete_index_warned = True
                logger.info(
                    "Vector index incomplete for {} ({}/{} candidates indexed) — "
                    "falling back to live embedding; run reindex_all() to fix",
                    user_id,
                    len(cand_ids & set(vec_by_id)),
                    len(cand_ids),
                )
            else:
                logger.debug(
                    "Vector index incomplete for {} ({}/{} candidates indexed), "
                    "falling back to live embedding",
                    user_id,
                    len(cand_ids & set(vec_by_id)),
                    len(cand_ids),
                )
            return None

        try:
            query_vec = embedder.embed(query)
        except Exception as e:
            logger.debug(f"query embed failed: {e}")
            return None
        if not query_vec:
            return None

        try:
            stored = vector_store.get_embeddings(user_id, list(cand_ids))
        except Exception as e:
            logger.debug(f"vector get_embeddings failed, fallback to live embed: {e}")
            return None
        if not stored or not cand_ids <= set(stored):
            return None

        query_dim = len(query_vec)
        stale_dims: set[int] = set()
        ordered_vecs: list[list[float]] = []
        kept_candidates: list[Memory] = []
        for mem in candidates:
            vec = stored[mem.id]
            if len(vec) != query_dim:
                stale_dims.add(len(vec))
                continue
            kept_candidates.append(mem)
            ordered_vecs.append(vec)
        if stale_dims:
            if not getattr(self._owner, "_stale_dim_warned", False):
                self._owner._stale_dim_warned = True
                logger.warning(
                    "Vector index has stale dimensions {} (query dim={}) for {} — "
                    "skipping them; run reindex_all(force=True) to rebuild",
                    sorted(stale_dims),
                    query_dim,
                    user_id,
                )
            else:
                logger.debug(
                    "Skip stale vectors {} for {}", sorted(stale_dims), user_id
                )
        if not kept_candidates:
            return None

        return self.hybrid_rank_prompt(
            kept_candidates,
            ordered_vecs,
            query_vec,
            limit,
            query,
            user_id=user_id,
            abs_min=abs_min,
            rel_ratio=rel_ratio,
        )

    def hybrid_rank_prompt(
        self,
        candidates: list[Memory],
        cand_vecs: list[list[float]],
        query_vec: list[float],
        limit: int,
        query: str,
        user_id: str | None = None,
        *,
        abs_min: float | None = None,
        rel_ratio: float | None = None,
    ) -> str:
        """混合评分排序 + 因果链加成（可选）+ 相对闸门 + 去重，返回格式化 prompt。"""
        now = datetime.now()
        query_np = np.array(query_vec, dtype=np.float32).reshape(1, -1)
        eff_abs_min = (
            float(getattr(self._owner, "MIN_SEMANTIC_SIMILARITY", MIN_SEMANTIC_SIMILARITY))
            if abs_min is None
            else float(abs_min)
        )
        eff_rel_ratio = (
            float(getattr(self._owner, "RELATIVE_SIMILARITY_RATIO", RELATIVE_SIMILARITY_RATIO))
            if rel_ratio is None
            else float(rel_ratio)
        )

        # 第一遍：计算原始余弦相似度并过滤维度不匹配的脏向量
        valid_pairs: list[tuple[Memory, float]] = []
        for mem, vec in zip(candidates, cand_vecs):
            mem_np = np.array(vec, dtype=np.float32).reshape(1, -1)
            if mem_np.shape[1] != query_np.shape[1]:
                logger.debug(
                    f"Skip memory [{mem.id}] in ranking: dim {mem_np.shape[1]} "
                    f"!= query {query_np.shape[1]}"
                )
                continue
            sim = float(np.dot(query_np, mem_np.T)[0, 0])
            valid_pairs.append((mem, sim))

        # 可选阶段：因果链加权（当 memory_use_causal_linker 启用时）
        causal_boosted_ids: set[str] = set()
        if (
            valid_pairs
            and query
            and getattr(self._owner, "_use_causal_linker", False)
            and getattr(self._owner, "_causal_linker", None) is not None
        ):
            try:
                cand_dicts = [
                    {
                        "id": mem.id,
                        "content": mem.content,
                        "created_at": mem.created_at,
                    }
                    for mem, _ in valid_pairs
                ]
                orig_scores = {mem.id: sim for mem, sim in valid_pairs}
                boosted = self._owner._causal_linker.rank_with_causal_boost(
                    candidate_memories=cand_dicts,
                    query_memory_id="query",
                    query_content=query,
                    original_scores=orig_scores,
                )
                causal_boosted_ids = {
                    mem_id
                    for mem_id, orig_sim in orig_scores.items()
                    if float(boosted.get(mem_id, orig_sim)) > orig_sim
                }
                valid_pairs = [
                    (mem, float(boosted.get(mem.id, sim)))
                    for mem, sim in valid_pairs
                ]
            except Exception as e:
                logger.debug(f"Causal boost skipped: {e}")

        # 第二遍：绝对下限过滤 + 混合评分
        query_tokens = keyword_tokens(query)
        scored: list[tuple[float, float, Memory]] = []
        for mem, sim in valid_pairs:
            keyword_overlap = bool(query_tokens & keyword_tokens(mem.content))
            if sim < eff_abs_min and not keyword_overlap:
                continue

            imp_norm = (mem.level - 1) / 4.0
            try:
                days_old = (now - datetime.fromisoformat(mem.created_at)).total_seconds() / 86400
            except (ValueError, TypeError):
                days_old = 0
            recency = max(0.2, 1.0 - days_old * 0.02)

            final = sim * 0.5 + imp_norm * 0.3 + recency * 0.2
            scored.append((final, sim, mem))

        selected = self.select_by_gate(
            scored,
            limit,
            query,
            relative_ratio=eff_rel_ratio,
            bypass_relative_ids=causal_boosted_ids,
        )
        if user_id:
            self.touch_selected(user_id, selected)
        return self.format_memory_prompt(selected)

    def select_by_gate(
        self,
        scored: list[tuple[float, float, Memory]],
        limit: int,
        query: str,
        *,
        relative_ratio: float | None = None,
        bypass_relative_ids: set[str] | None = None,
    ) -> list[Memory]:
        """相对闸门 + 内容去重，选出最终注入 prompt 的记忆。"""
        if not scored:
            return []
        ratio = (
            float(getattr(self._owner, "RELATIVE_SIMILARITY_RATIO", RELATIVE_SIMILARITY_RATIO))
            if relative_ratio is None
            else float(relative_ratio)
        )
        scored = sorted(scored, key=lambda x: x[0], reverse=True)
        top_sim = max(sim for _, sim, _ in scored)
        relative_cut = top_sim * ratio
        query_tokens = keyword_tokens(query)
        bypass_ids = bypass_relative_ids or set()

        selected: list[Memory] = []
        seen_contents: set[str] = set()
        for _final, sim, mem in scored:
            if (
                sim < relative_cut
                and mem.id not in bypass_ids
                and not (query_tokens & keyword_tokens(mem.content))
            ):
                continue
            fingerprint = mem.content[:10]
            if fingerprint in seen_contents:
                continue
            seen_contents.add(fingerprint)
            selected.append(mem)
            if len(selected) >= limit:
                break
        return selected

    def touch_selected(self, user_id: str, memories: list[Memory]) -> None:
        """给真正被注入 prompt 的记忆记一次访问。"""
        if not memories:
            return
        for mem in memories:
            mem.touch()
        try:
            self._owner._storage.update_many(user_id, memories, columns=ACCESS_COLUMNS)
        except Exception as e:
            logger.warning(f"Failed to persist access_count for {user_id}: {e}")

    def format_memory_prompt(self, memories: list[Memory]) -> str:
        """格式化记忆列表为 prompt 文本。"""
        names = getattr(self._owner, "CATEGORY_NAMES", CATEGORY_NAMES)
        return format_memory_prompt(memories, category_names=names)


__all__ = [
    "MemoryRetriever",
    "format_memory_prompt",
    "keyword_tokens",
]
