"""动态记忆闸门 — 根据情绪/上下文调整相似度阈值

不再硬编码单一静态阈值，而是基于 ``core.memory.constants`` 中的校准基准动态计算：
  - 用户新手期：阈值宽松（更多背景噪声，帮助理解对话模式）
  - 长期用户：阈值严格（只要最相关的记忆）
  - 焦虑/低落情绪：加载更多相关记忆（寻求安慰）
  - 放松/欢快情绪：阈值宽松（容纳更多话题变化）

状态按 ``user_id`` 隔离，单用户调用/测试不传 ``user_id`` 时自动落入默认作用域。
"""

from __future__ import annotations

import threading
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from .constants import (
    DEFAULT_USER_SCOPE,
    DYNAMIC_GATE_ABS_MAX,
    DYNAMIC_GATE_ABS_MIN,
    DYNAMIC_GATE_REL_MAX,
    DYNAMIC_GATE_REL_MIN,
    MIN_SEMANTIC_SIMILARITY,
    RELATIVE_SIMILARITY_RATIO,
)


@dataclass
class DynamicThreshold:
    """动态阈值计算结果"""
    absolute_min: float  # 绝对下限
    relative_ratio: float  # 相对比率（与最佳候选的差距容限）
    reason: str  # 调整原因（日志用）


class DynamicGateSystem:
    """动态闸门系统（按 ``user_id`` 隔离情绪与交互轮次状态）"""

    MAX_RECENT_EMOTIONS = 10

    def __init__(
        self,
        base_absolute: float | None = None,
        base_relative: float | None = None,
    ):
        """基础阈值默认取 ``core.memory.constants`` 的校准常量（可显式覆盖）。"""
        calibrated_abs, calibrated_rel = self._calibrated_bases()
        self._base_absolute = (
            float(base_absolute) if base_absolute is not None else calibrated_abs
        )
        self._base_relative = (
            float(base_relative) if base_relative is not None else calibrated_rel
        )
        self._lock = threading.Lock()
        self._recent_emotions_by_user: dict[str, list[str]] = {
            DEFAULT_USER_SCOPE: [],
        }
        self._interaction_counts: dict[str, int] = {}
        # 单用户向后兼容视图：指向默认作用域的列表
        self._recent_emotions: list[str] = self._recent_emotions_by_user[
            DEFAULT_USER_SCOPE
        ]

    @staticmethod
    def _calibrated_bases() -> tuple[float, float]:
        return float(MIN_SEMANTIC_SIMILARITY), float(RELATIVE_SIMILARITY_RATIO)

    @staticmethod
    def _scope(user_id: str | None) -> str:
        return str(user_id) if user_id else DEFAULT_USER_SCOPE

    def compute_threshold(
        self,
        user_interaction_count: int,
        current_emotion: Optional[str] = None,
        conversation_topic_consistency: float = 0.5,
        *,
        user_id: Optional[str] = None,
    ) -> DynamicThreshold:
        """根据用户状态计算动态阈值。

        Args:
            user_interaction_count: 用户与 AI 的交互轮次
            current_emotion: 当前情绪（"happy", "anxious", "sad", "calm", None）；
                若为 None 且传入了 ``user_id``，则自动回退到该用户的最近情绪趋势
            conversation_topic_consistency: 当前对话与历史话题的相关度（0-1）
            user_id: 可选用户 ID，用于按用户隔离情绪趋势状态

        Returns:
            DynamicThreshold 对象
        """
        base_absolute = self._base_absolute
        base_relative = self._base_relative

        effective_emotion = current_emotion
        if effective_emotion is None and user_id is not None:
            effective_emotion = self.get_emotion_trend(user_id=user_id)

        # 1. 新手期调整（前 20 次对话）
        if user_interaction_count < 20:
            base_absolute *= 0.85  # 宽松 15%
            reason = f"新手期 ({user_interaction_count}/20)"
        # 2. 长期用户调整（>100 次对话）
        elif user_interaction_count > 100:
            base_absolute *= 1.15  # 严格 15%
            reason = f"长期用户 ({user_interaction_count})"
        else:
            reason = f"常规用户 ({user_interaction_count})"

        # 3. 情绪驱动调整
        if effective_emotion in ("anxious", "sad"):
            # 焦虑/低落：加载更多相关背景
            base_absolute *= 0.8  # 阈值下降 20%
            base_relative *= 0.95  # 相对宽松
            reason += f" | 情绪:{effective_emotion}(宽松)"
        elif effective_emotion in ("happy", "excited"):
            # 欢快：可以接受更多话题变化
            base_absolute *= 0.9
            base_relative *= 0.92
            reason += f" | 情绪:{effective_emotion}(轻松)"
        elif effective_emotion == "calm":
            # 平静：保持中立
            reason += " | 情绪:calm"

        # 4. 对话连贯性调整
        if conversation_topic_consistency > 0.8:
            # 话题高度一致：收紧绝对下限与相对比率
            base_absolute *= 1.08
            base_relative *= 1.04
            reason += " | 话题连贯(严格)"
        elif conversation_topic_consistency < 0.4:
            # 话题差异大：宽松过滤（容纳更多跳跃）
            base_absolute *= 0.85
            base_relative *= 0.88
            reason += " | 话题多样(宽松)"

        # 阈值上下限保护
        absolute_min = max(
            DYNAMIC_GATE_ABS_MIN, min(DYNAMIC_GATE_ABS_MAX, base_absolute)
        )
        relative_ratio = max(
            DYNAMIC_GATE_REL_MIN, min(DYNAMIC_GATE_REL_MAX, base_relative)
        )

        logger.debug(
            f"Dynamic threshold: abs={absolute_min:.3f}, "
            f"rel={relative_ratio:.3f} [{reason}]"
        )

        return DynamicThreshold(
            absolute_min=absolute_min,
            relative_ratio=relative_ratio,
            reason=reason,
        )

    def update_emotion(self, emotion: str, user_id: str | None = None) -> None:
        """记录指定用户（或默认作用域）的最近情绪，用于趋势分析。"""
        if not emotion:
            return
        scope = self._scope(user_id)
        with self._lock:
            history = self._recent_emotions_by_user.setdefault(scope, [])
            history.append(emotion)
            if len(history) > self.MAX_RECENT_EMOTIONS:
                history.pop(0)

    def get_emotion_trend(self, user_id: str | None = None) -> Optional[str]:
        """推断指定用户（或默认作用域）的最近情绪趋势。"""
        scope = self._scope(user_id)
        with self._lock:
            history = list(self._recent_emotions_by_user.get(scope, ()))
        if not history:
            return None
        counts = Counter(history)
        trend, _ = counts.most_common(1)[0]
        return trend

    def get_interaction_count(self, user_id: str | None = None) -> int:
        """获取指定用户累计记录的交互轮次。"""
        scope = self._scope(user_id)
        with self._lock:
            return self._interaction_counts.get(scope, 0)

    def next_interaction_count(self, user_id: str | None = None) -> int:
        """递增并返回指定用户的交互轮次计数。"""
        scope = self._scope(user_id)
        with self._lock:
            count = self._interaction_counts.get(scope, 0) + 1
            self._interaction_counts[scope] = count
            return count

    def reset_user(self, user_id: str | None = None) -> None:
        """清空指定用户作用域的动态闸门状态。"""
        scope = self._scope(user_id)
        with self._lock:
            if scope == DEFAULT_USER_SCOPE:
                self._recent_emotions.clear()
            else:
                self._recent_emotions_by_user.pop(scope, None)
            self._interaction_counts.pop(scope, None)
