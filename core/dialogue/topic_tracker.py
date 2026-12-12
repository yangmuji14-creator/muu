"""话题追踪器

维护当前对话话题上下文，让 AI 能自然地延续或切换话题。
基于滑动窗口 + 关键词提取实现，轻量级无 LLM 依赖。
"""

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Any

from loguru import logger

_active_topic_scope: ContextVar[str] = ContextVar("topic_tracker_scope", default="default")


@dataclass
class TopicState:
    """话题状态"""
    topic: str  # 话题关键词/描述
    first_mentioned: str = field(default_factory=lambda: datetime.now().isoformat())
    last_mentioned: str = field(default_factory=lambda: datetime.now().isoformat())
    mention_count: int = 1
    source: str = "auto"  # auto=自动检测, user=用户指定

    def touch(self) -> None:
        """更新最后提及时间"""
        self.last_mentioned = datetime.now().isoformat()
        self.mention_count += 1


class TopicTracker:
    """话题追踪器

    功能：
    1. 追踪当前活跃话题（最近 3 个）
    2. 检测话题切换
    3. 生成话题上下文注入 prompt
    4. 支持话题相关性计算

    实现：
    - 基于关键词提取（无 LLM 依赖）
    - 滑动窗口维护最近话题
    - 合并相似话题
    """

    # 话题关键词提取：排除的停用词
    STOP_WORDS = {
        "的", "了", "是", "在", "我", "你", "他", "她", "它",
        "们", "这", "那", "有", "和", "与", "或", "但", "而",
        "就", "都", "也", "还", "又", "再", "很", "非常",
        "不", "没", "别", "会", "能", "可以", "应该",
        "吗", "呢", "吧", "啊", "呀", "哦", "嗯",
        "一个", "一些", "什么", "怎么", "为什么", "哪里",
        "今天", "昨天", "明天", "现在", "刚才",
    }

    def __init__(self, max_topics: int = 5):
        self._max_topics = max_topics
        self._topics_by_scope: dict[str, deque[TopicState]] = {}
        self._keywords_by_scope: dict[str, deque[set[str]]] = {}

    def _resolve_scope(self, scope_id: str | None = None, user_id: str | None = None) -> str:
        return scope_id or user_id or _active_topic_scope.get() or "default"

    def _get_topics(self, scope_key: str) -> deque[TopicState]:
        topics = self._topics_by_scope.get(scope_key)
        if topics is None:
            topics = deque(maxlen=self._max_topics)
            self._topics_by_scope[scope_key] = topics
        return topics

    def _get_keywords(self, scope_key: str) -> deque[set[str]]:
        keywords = self._keywords_by_scope.get(scope_key)
        if keywords is None:
            keywords = deque(maxlen=10)
            self._keywords_by_scope[scope_key] = keywords
        return keywords

    @property
    def _topics(self) -> deque[TopicState]:
        return self._get_topics(self._resolve_scope())

    @property
    def _recent_keywords(self) -> deque[set[str]]:
        return self._get_keywords(self._resolve_scope())

    @contextmanager
    def scope(self, scope_id: str | None):
        """为当前异步/线程上下文绑定活跃话题作用域。"""
        token = _active_topic_scope.set(scope_id or "default")
        try:
            yield
        finally:
            _active_topic_scope.reset(token)

    def update(
        self,
        user_message: str,
        assistant_reply: str = "",
        *,
        scope_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """根据对话更新话题

        Args:
            user_message: 用户消息
            assistant_reply: AI 回复（可选，用于更准确的话题检测）
            scope_id: 会话作用域 ID（缺省回退到当前上下文或 "default"）
            user_id: 用户 ID（scope_id 的兼容别名）
        """
        scope_key = self._resolve_scope(scope_id, user_id)
        topics = self._get_topics(scope_key)
        recent_keywords = self._get_keywords(scope_key)

        # 提取用户消息中的关键词
        keywords = self._extract_keywords(user_message)
        if not keywords:
            return

        recent_keywords.append(keywords)

        # 更新已有话题或创建新话题
        matched = False
        for topic in topics:
            topic_keywords = self._extract_keywords(topic.topic)
            overlap = keywords & topic_keywords
            if overlap:
                topic.touch()
                matched = True
                # 如果有新关键词，扩展话题描述
                new_words = keywords - topic_keywords
                if new_words and len(topic.topic) < 50:
                    topic.topic += " " + " ".join(list(new_words)[:2])
                break

        if not matched and len(keywords) >= 1:
            # 创建新话题
            topic_text = " ".join(list(keywords)[:3])
            new_topic = TopicState(topic=topic_text)
            topics.append(new_topic)
            logger.debug(f"New topic detected [{scope_key}]: {topic_text}")

    def get_current_topic(
        self, scope_id: str | None = None, *, user_id: str | None = None,
    ) -> str:
        """获取当前最活跃的话题"""
        topics = self._topics_by_scope.get(self._resolve_scope(scope_id, user_id))
        if not topics:
            return ""
        # 返回最后提及的话题
        return topics[-1].topic

    def get_all_topics(
        self, scope_id: str | None = None, *, user_id: str | None = None,
    ) -> list[str]:
        """获取所有活跃话题"""
        topics = self._topics_by_scope.get(self._resolve_scope(scope_id, user_id))
        if not topics:
            return []
        return [t.topic for t in topics]

    def get_topic_context(
        self, scope_id: str | None = None, *, user_id: str | None = None,
    ) -> str:
        """生成话题上下文 prompt

        Returns:
            格式化的话题上下文文本，用于注入 system prompt
        """
        topics = self._topics_by_scope.get(self._resolve_scope(scope_id, user_id))
        if not topics:
            return ""

        lines = ["【对话话题追踪】"]
        for i, topic in enumerate(reversed(list(topics)), 1):
            marker = "（当前）" if i == 1 else ""
            lines.append(f"- {topic.topic}{marker}（提及 {topic.mention_count} 次）")

        return "\n".join(lines)

    def is_topic_shift(
        self,
        user_message: str,
        scope_id: str | None = None,
        *,
        user_id: str | None = None,
    ) -> bool:
        """检测是否发生了话题切换

        Args:
            user_message: 用户新消息
            scope_id: 会话作用域 ID

        Returns:
            True 表示话题发生了切换
        """
        topics = self._topics_by_scope.get(self._resolve_scope(scope_id, user_id))
        if not topics:
            return False

        current_topic = topics[-1]
        current_keywords = self._extract_keywords(current_topic.topic)
        new_keywords = self._extract_keywords(user_message)

        if not new_keywords:
            return False

        overlap = current_keywords & new_keywords
        # 如果没有共同关键词，认为话题切换了
        return len(overlap) == 0

    def _extract_keywords(self, text: str) -> set[str]:
        """提取文本中的关键词

        简单实现：按字符分割，排除停用词和短词。
        对中文按 2-gram 提取有意义的词组。
        """
        # 清理文本
        text = re.sub(r'[^\u4e00-\u9fff\w]', ' ', text)
        words = set()

        # 中文 2-gram
        chinese_chars = re.findall(r'[\u4e00-\u9fff]+', text)
        for segment in chinese_chars:
            if len(segment) >= 2:
                for i in range(len(segment) - 1):
                    bigram = segment[i:i+2]
                    if bigram not in self.STOP_WORDS:
                        words.add(bigram)
            if len(segment) >= 3:
                words.add(segment)

        # 英文单词
        english_words = re.findall(r'[a-zA-Z]{2,}', text)
        for word in english_words:
            if word.lower() not in self.STOP_WORDS:
                words.add(word.lower())

        return words

    def get_stats(
        self, scope_id: str | None = None, *, user_id: str | None = None,
    ) -> dict[str, Any]:
        """获取话题统计信息"""
        scope_key = self._resolve_scope(scope_id, user_id)
        topics = self._topics_by_scope.get(scope_key)
        return {
            "active_topics": len(topics) if topics else 0,
            "current_topic": self.get_current_topic(scope_key),
            "all_topics": self.get_all_topics(scope_key),
        }

    def clear(
        self, scope_id: str | None = None, *, user_id: str | None = None,
    ) -> None:
        """清空指定作用域的话题追踪"""
        scope_key = self._resolve_scope(scope_id, user_id)
        if scope_key in self._topics_by_scope:
            self._topics_by_scope[scope_key].clear()
        if scope_key in self._keywords_by_scope:
            self._keywords_by_scope[scope_key].clear()