"""Life Summary 数据模型与字段兼容工具。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

# 日记回灌 prompt 时的节选长度（字符）。实测三条日记 60–196 字，
# 120 字足够带出一个具体场景，又不会把 300 token 的运行时预算撑爆。
DIARY_PROMPT_SNIPPET_CHARS = 120


def _coerce_str_list(value) -> list[str]:
    """把「可能是 JSON 数组文本 / 逗号分隔文本」的值还原成字符串列表。

    LifeSummary 的列表字段在 JSON 模式是 list，在 SQLite 模式是 JSON 文本
    （例如 '[]'）。若不做还原，', '.join('[]') 会得到 '[, ]'。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = [str(v).strip() for v in value if str(v).strip()]
        # set 无序：排序保证输出确定性
        return sorted(items) if isinstance(value, set) else items
    if isinstance(value, dict):
        # 直接传 dict（不是 JSON 文本）：取 values。落到下面的 str() 分支会
        # 得到 `["x': 1", "'y': 2"]` 这种被 Python repr 切碎的垃圾。
        return [str(v).strip() for v in value.values() if str(v).strip()]
    text = str(value).strip()
    if not text or text in ("[]", "{}", "null", "None"):
        return []
    if text[:1] in "[{":
        try:
            data = json.loads(text)
        except Exception:
            # 以 [/{ 开头但不是合法 JSON 的脏串（如 "[目标1，目标2]" 中文逗号）：
            # 剥掉括号引号后按逗号切，避免把整串连括号当单元素带进 prompt
            stripped = text.strip("[]{}\"' ")
            return [s.strip() for s in stripped.split(",") if s.strip()] or [text]
        if isinstance(data, list):
            return [str(v).strip() for v in data if str(v).strip()]
        if isinstance(data, dict):
            return [str(v).strip() for v in data.values() if str(v).strip()]
        return [text]  # pragma: no cover - 以 [/{ 开头的合法 JSON 只会是 list/dict
    return [s.strip() for s in text.split(",") if s.strip()]


@dataclass
class LifeSummary:
    """人生摘要（同时兼容 JSON 和 SQLite 模式）"""
    # 标识
    id: str = ""
    user_id: str = ""
    persona_id: str = ""

    # 摘要类型
    summary_type: str = "periodic"  # periodic / milestone / initial

    # 摘要内容
    summary: str = ""               # 自然语言摘要（新 API）
    recent_status: str = ""         # 近期状态
    current_goals: list[str] = field(default_factory=list)
    project_progress: str = ""      # 项目进展（旧 API 字符串）
    project_progress_list: list[str] = field(default_factory=list)  # 新 API 列表
    interest_changes: str = ""      # 兴趣变化（旧 API 字符串）
    interest_changes_list: list[str] = field(default_factory=list)  # 新 API 列表
    emotional_trends: str = ""      # 情绪趋势（旧 API 字段名）
    emotion_trend: str = ""         # 情绪趋势（新 API 字段名）
    relationship_changes: str = ""

    # 关键事件
    key_events: list[str] = field(default_factory=list)

    # 元数据
    conversation_count: int = 0     # 旧 API
    message_count: int = 0          # 新 API
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    summary_text: str = ""          # 完整摘要文本（供 prompt 使用，旧 API）

    def __post_init__(self):
        """向后兼容：同步 emotion_trend ← emotional_trends"""
        # 列表字段容错：DB / JSON 里这些字段存的是 JSON 文本（如 '[]'）。
        # 不还原成 list 的话，', '.join('[]') 会逐字符拆成 '[, ]' 这种垃圾，
        # 进而被拼进摘要/独白文本（"对了他最近[, ]"）。
        for _attr in ("current_goals", "project_progress_list", "interest_changes_list", "key_events"):
            _raw = getattr(self, _attr, None)
            if isinstance(_raw, str):
                setattr(self, _attr, _coerce_str_list(_raw))
        if not self.emotion_trend and self.emotional_trends:
            self.emotion_trend = self.emotional_trends
        if not self.emotional_trends and self.emotion_trend:
            self.emotional_trends = self.emotion_trend
        # 向后兼容：同步 message_count ← conversation_count
        if self.conversation_count > 0 and self.message_count == 0:
            self.message_count = self.conversation_count
        if self.message_count > 0 and self.conversation_count == 0:
            self.conversation_count = self.message_count
        # 自动生成 id
        if not self.id and self.user_id:
            self.id = f"ls_{self.user_id[:4]}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        # 同步 summary_text
        if not self.summary_text and self.summary:
            self.summary_text = self.summary
        if not self.summary and self.summary_text:
            self.summary = self.summary_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "persona_id": self.persona_id,
            "summary_type": self.summary_type,
            "summary": self.summary,
            "recent_status": self.recent_status,
            "current_goals": self.current_goals,
            "project_progress": self.project_progress,
            "project_progress_list": self.project_progress_list,
            "interest_changes": self.interest_changes,
            "interest_changes_list": self.interest_changes_list,
            "emotional_trends": self.emotional_trends,
            "emotion_trend": self.emotion_trend,
            "relationship_changes": self.relationship_changes,
            "key_events": self.key_events,
            "conversation_count": self.conversation_count,
            "message_count": self.message_count,
            "created_at": self.created_at,
            "summary_text": self.summary_text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LifeSummary":
        return cls(
            id=data.get("id", ""),
            user_id=data.get("user_id", ""),
            persona_id=data.get("persona_id", ""),
            summary_type=data.get("summary_type", "periodic"),
            summary=data.get("summary", ""),
            recent_status=data.get("recent_status", ""),
            current_goals=data.get("current_goals", []),
            project_progress=data.get("project_progress", ""),
            project_progress_list=data.get("project_progress_list", []),
            interest_changes=data.get("interest_changes", ""),
            interest_changes_list=data.get("interest_changes_list", []),
            emotional_trends=data.get("emotional_trends", ""),
            emotion_trend=data.get("emotion_trend", ""),
            relationship_changes=data.get("relationship_changes", ""),
            key_events=data.get("key_events", []),
            conversation_count=data.get("conversation_count", 0),
            message_count=data.get("message_count", 0),
            created_at=data.get("created_at", datetime.now().isoformat()),
            summary_text=data.get("summary_text", ""),
        )

    def to_prompt(self, include_diary: bool = False) -> str:
        """生成摘要 prompt（新 API）

        ``include_diary=True`` 时额外附上最近一篇日记的**节选**。
        """
        profile: list[str] = []
        if self.summary and self.summary_type != "diary":
            profile.append(self.summary)
        if self.recent_status:
            profile.append(f"近期状态：{self.recent_status}")
        if self.current_goals:
            profile.append(f"当前目标：{', '.join(self.current_goals)}")
        if self.interest_changes or self.interest_changes_list:
            items = self.interest_changes_list or [self.interest_changes]
            profile.append(f"兴趣变化：{', '.join(items)}")
        if self.emotion_trend or self.emotional_trends:
            profile.append(f"情绪趋势：{self.emotion_trend or self.emotional_trends}")

        parts: list[str] = []
        if profile:
            parts.append("【用户长期画像】")
            parts.extend(profile)
        if include_diary:
            snippet = self.diary_snippet()
            if snippet:
                parts.append(f"【我最近写的日记（节选）】\n{snippet}")
        merged = "\n".join(parts).strip()
        return merged

    def diary_snippet(self, limit: int = DIARY_PROMPT_SNIPPET_CHARS) -> str:
        """取日记开头一段，尽量在句末断开，避免 prompt 里出现半句话。"""
        if not self.summary or self.summary_type != "diary":
            return ""
        text = " ".join(self.summary.split())
        if len(text) <= limit:
            return text
        cut = text[:limit]
        for separator in ("。", "！", "？", "…"):
            index = cut.rfind(separator)
            if index >= limit // 2:
                return cut[: index + 1]
        return cut + "…"

    def to_prompt_section(self) -> str:
        """生成 Prompt 段落（旧 API）"""
        if self.summary_text:
            return f"【用户近期状态摘要】\n{self.summary_text}"
        lines = ["【用户近期状态摘要】"]
        if self.recent_status:
            lines.append(f"- 近期状态：{self.recent_status}")
        if self.current_goals:
            lines.append(f"- 当前目标：{'、'.join(self.current_goals)}")
        if self.project_progress:
            lines.append(f"- 项目进展：{self.project_progress}")
        if self.interest_changes:
            lines.append(f"- 兴趣变化：{self.interest_changes}")
        if self.emotional_trends or self.emotion_trend:
            lines.append(f"- 情绪趋势：{self.emotional_trends or self.emotion_trend}")
        if self.relationship_changes:
            lines.append(f"- 关系变化：{self.relationship_changes}")
        if self.key_events:
            lines.append(f"- 关键事件：{'、'.join(self.key_events[-5:])}")
        return "\n".join(lines)


__all__ = [
    "DIARY_PROMPT_SNIPPET_CHARS",
    "LifeSummary",
    "_coerce_str_list",
]
