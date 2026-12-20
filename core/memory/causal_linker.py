"""因果链识别 — 识别相关记忆中的因果关系

当用户说「感冒了」，不仅加载「感冒相关的」记忆，
还要加载「昨天下雨了 → 今天感冒」这样的因果链。

实现思路：
  1. 显式领域因果词对匹配（如「下雨 → 感冒」「熬夜 → 疲劳」）
  2. 因果连接词启发式（如「因为」「导致」「所以」）必须同时满足
     「去除停用词后存在有意义的关键词/实体重叠」，避免无关对话因出现
     泛用连接词或时间相近而被过度关联
  3. 结合时间窗口做方向校验与衰减
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from loguru import logger

from .models import parse_datetime

# 用于因果关联过滤的高频停用词与连接词（不代表共享实体或事件）
_CAUSAL_STOP_WORDS: frozenset[str] = frozenset({
    # 因果与转折连接词
    "因为", "所以", "导致", "由于", "因此", "不过", "但是", "然而", "而且", "然后",
    "虽然", "如果", "只要", "于是", "结果",
    # 泛用时间与代词
    "今天", "昨天", "明天", "最近", "刚才", "现在", "以前", "以后", "时候", "一直",
    "我们", "你们", "他们", "她们", "自己", "大家", "别人", "这个", "那个", "这些",
    "那些", "这里", "那里", "什么", "怎么", "为什么",
    # 泛用虚词/动词/程度词
    "真的", "觉得", "感觉", "就是", "一个", "一下", "一点", "有点", "非常", "比较",
    "特别", "已经", "没有", "不是", "可以", "应该", "需要", "还是", "或者", "可能",
    "好像", "大概", "事情", "东西", "问题", "起来", "出来", "下来", "进去", "过去",
    # 英文停用词
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "was", "were", "are", "not", "but", "because", "so", "then", "very", "just",
    "today", "yesterday", "tomorrow", "about", "into", "over", "after", "before",
})

# 按长度降序编译停用词剥离正则，防止切出跨停用词的伪中文 2-gram
_CJK_STOP_RE = re.compile(
    "|".join(
        re.escape(w)
        for w in sorted(
            (w for w in _CAUSAL_STOP_WORDS if any("\u4e00" <= ch <= "\u9fff" for ch in w)),
            key=len,
            reverse=True,
        )
    )
)
_MEANINGFUL_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[a-zA-Z]{2,}|\d+", re.UNICODE)
_CJK_CHUNK_RE = re.compile(r"[\u4e00-\u9fff]+", re.UNICODE)


def _extract_meaningful_tokens(text: str) -> set[str]:
    """提取去除泛用停用词后的有意义关键词/实体 token。"""
    if not text:
        return set()
    cleaned = _CJK_STOP_RE.sub(" ", text)
    tokens: set[str] = set()
    for raw in _MEANINGFUL_TOKEN_RE.findall(cleaned):
        lowered = raw.lower()
        if lowered in _CAUSAL_STOP_WORDS:
            continue
        tokens.add(lowered)
    for chunk in _CJK_CHUNK_RE.findall(cleaned):
        if len(chunk) < 2:
            continue
        for i in range(len(chunk) - 1):
            bigram = chunk[i : i + 2]
            if bigram not in _CAUSAL_STOP_WORDS:
                tokens.add(bigram)
    return tokens


@dataclass
class CausalLink:
    """因果链条"""
    cause_memory_id: str
    effect_memory_id: str
    cause_content: str
    effect_content: str
    time_gap_hours: float
    confidence: float  # 0-1，因果确信度


class CausalLinker:
    """因果链识别系统"""

    def __init__(self):
        # 关键词配对：(前因关键词, 后果关键词) -> 可能的因果关系
        self._causal_keywords = {
            ("下雨", "感冒"): 0.7,
            ("熬夜", "疲劳"): 0.8,
            ("加班", "头疼"): 0.7,
            ("吵架", "心情不好"): 0.8,
            ("高兴的事", "开心"): 0.75,
            ("失败", "沮丧"): 0.8,
            ("成功", "自信"): 0.75,
        }

        # 时间窗口：多少小时内的事件可能有因果关系
        self.CAUSAL_TIME_WINDOW = timedelta(hours=48)

    def find_causal_chains(
        self,
        query_memory_id: str,
        query_content: str,
        candidate_memories: list[dict],
    ) -> list[CausalLink]:
        """在候选记忆中寻找与查询相关的因果链。

        Args:
            query_memory_id: 查询的记忆 ID
            query_content: 查询的记忆内容
            candidate_memories: 候选记忆列表 [{"id": str, "content": str, "timestamp": datetime}, ...]

        Returns:
            因果链列表
        """
        chains = []

        for candidate in candidate_memories:
            candidate_id = candidate.get("id", "")
            if candidate_id and candidate_id == query_memory_id:
                continue
            candidate_content = candidate.get("content", "")
            if not candidate_content or not query_content:
                continue
            # 两种字段名都接受：内部调用多用 timestamp，Memory.to_dict 用 created_at
            candidate_time = parse_datetime(
                candidate.get("timestamp") or candidate.get("created_at")
            )

            base_confidence = self._compute_causal_confidence(
                cause=candidate_content,
                effect=query_content,
                forward=True,
            )
            if base_confidence <= 0.5:
                continue

            gap_hours = 0.0
            confidence = base_confidence
            if candidate_time is not None:
                gap = datetime.now() - candidate_time
                gap_hours = gap.total_seconds() / 3600.0
                # 时间戳明确晚于查询时，不可能是「前因」
                if gap_hours < 0:
                    continue
                # 超出因果窗口只降权，不丢链 —— 0.7×0.6=0.42 若再按 0.5 过滤
                # 会把「降权」变成「硬切断」，与窗口语义相反。
                if gap.total_seconds() > self.CAUSAL_TIME_WINDOW.total_seconds():
                    confidence *= 0.6

            chains.append(CausalLink(
                cause_memory_id=candidate_id,
                effect_memory_id=query_memory_id,
                cause_content=candidate_content,
                effect_content=query_content,
                time_gap_hours=gap_hours,
                confidence=confidence,
            ))

        return sorted(chains, key=lambda x: x.confidence, reverse=True)

    def _compute_causal_confidence(
        self,
        cause: str,
        effect: str,
        forward: bool = True,
    ) -> float:
        """计算两条记忆之间的因果确信度。

        - 显式因果关键词对直接赋权
        - 因果连接词（「因为」/「导致」/「所以」等）必须与非停用词实体/关键词重叠同时成立，
          防止无关对话仅因出现连接词或时间接近而产生误连
        """
        confidence = 0.0

        # 1. 显式领域因果关键词配对匹配
        for (cause_kw, effect_kw), base_conf in self._causal_keywords.items():
            if forward:
                if cause_kw in cause and effect_kw in effect:
                    confidence = max(confidence, base_conf)
            else:
                if effect_kw in cause and cause_kw in effect:
                    confidence = max(confidence, base_conf * 0.8)

        # 2. 因果连接词 + 实质性实体/关键词重叠（排除停用词噪声）
        has_connective = (
            "因为" in cause
            or "由于" in cause
            or "导致" in effect
            or "所以" in effect
            or "因此" in effect
        )
        if has_connective:
            overlap = _extract_meaningful_tokens(cause) & _extract_meaningful_tokens(effect)
            if overlap:
                connective_conf = min(0.75, 0.58 + 0.04 * len(overlap))
                confidence = max(confidence, connective_conf)

        if "不过" in effect or "但是" in effect:
            confidence *= 0.7  # 转折减弱因果

        return min(confidence, 1.0)

    def rank_with_causal_boost(
        self,
        candidate_memories: list[dict],
        query_memory_id: str,
        query_content: str,
        original_scores: dict[str, float],  # memory_id -> similarity_score
    ) -> dict[str, float]:
        """基于因果链增强排序得分。

        Args:
            candidate_memories: 候选记忆
            query_memory_id: 查询记忆 ID
            query_content: 查询内容
            original_scores: 原始相似度得分

        Returns:
            增强后的得分 (memory_id -> 新得分)
        """
        chains = self.find_causal_chains(query_memory_id, query_content, candidate_memories)

        boosted_scores = original_scores.copy()

        # 因果链中的记忆获得加成
        for chain in chains:
            if chain.cause_memory_id in boosted_scores:
                # 加成：confidence × 0.2（最多增加 20% 的分数）
                boost = chain.confidence * 0.2
                boosted_scores[chain.cause_memory_id] = min(
                    1.0,
                    boosted_scores[chain.cause_memory_id] + boost,
                )
                logger.debug(
                    f"Causal boost: {chain.cause_memory_id} "
                    f"(+{boost:.3f}, confidence={chain.confidence:.2f})"
                )

        return boosted_scores
