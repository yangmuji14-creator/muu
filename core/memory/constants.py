"""记忆子系统共享常量与基础分词工具。

集中管理相似度阈值、衰减/归档默认参数、部分更新列白名单以及关键词抽取逻辑，
消除 ``dynamic_gate`` 与 ``manager`` 之间的循环导入，并让 ``retriever``、
``maintenance``、``lifecycle_manager`` 共用同一份单一事实来源。
"""

from __future__ import annotations

import re

# ── 语义召回与闸门校准常量 ────────────────────────────────────────────────

MIN_SEMANTIC_SIMILARITY: float = 0.35
"""绝对下限：低于这个相似度且没有关键词重叠的候选直接丢弃。"""

RELATIVE_SIMILARITY_RATIO: float = 0.9
"""相对闸门：候选相似度需达到「最佳候选 × 0.9」才保留。"""

DYNAMIC_GATE_ABS_MIN: float = 0.2
DYNAMIC_GATE_ABS_MAX: float = 0.6
DYNAMIC_GATE_REL_MIN: float = 0.75
DYNAMIC_GATE_REL_MAX: float = 0.98

DEFAULT_USER_SCOPE: str = "__default__"

# ── 衰减与维护常量 ────────────────────────────────────────────────────────

DECAY_FLUSH_INTERVAL: float = 300.0
"""衰减值写回数据库的最小间隔（秒）。"""

RECALL_CANDIDATE_LIMIT: int = 200
"""每轮召回进入语义打分候选池的最大条数。"""

DEFAULT_BASE_DECAY_RATE: float = 0.01
DEFAULT_FORGET_THRESHOLD: float = 1.0
ARCHIVE_AGE_DAYS: int = 90
LOW_ACCESS_THRESHOLD: int = 3
HIGH_EMOTION_INTENSITY: float = 0.7

# 部分更新列白名单（防止全行 INSERT OR REPLACE 引发并发 lost update）
DECAY_COLUMNS: tuple[str, ...] = ("forget_score", "last_accessed")
CLEANUP_COLUMNS: tuple[str, ...] = ("forget_score", "archived", "last_accessed")
ACCESS_COLUMNS: tuple[str, ...] = ("access_count", "last_accessed")

# ── 分类展示名 ────────────────────────────────────────────────────────────

CATEGORY_NAMES: dict[str, str] = {
    "personal": "个人信息",
    "emotion": "情感",
    "event": "事件",
    "preference": "偏好",
    "relationship": "关系",
    "opinion": "观点",
}

# ── 关键词抽取 ────────────────────────────────────────────────────────────

# Extract meaningful tokens: 2+ char Chinese phrases, 2+ letter English words, numbers
TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[a-zA-Z]{2,}|\d+", re.UNICODE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+", re.UNICODE)


def keyword_tokens(text: str | None) -> set[str]:
    """抽取用于「关键词重叠」判定的 token（中文补 2-gram）。"""
    if not text:
        return set()
    tokens: set[str] = set(TOKEN_RE.findall(text))
    for chunk in _CJK_RE.findall(text):
        if len(chunk) < 2:
            continue
        tokens.update(chunk[i : i + 2] for i in range(len(chunk) - 1))
    return tokens


__all__ = [
    "ACCESS_COLUMNS",
    "ARCHIVE_AGE_DAYS",
    "CATEGORY_NAMES",
    "CLEANUP_COLUMNS",
    "DECAY_COLUMNS",
    "DECAY_FLUSH_INTERVAL",
    "DEFAULT_BASE_DECAY_RATE",
    "DEFAULT_FORGET_THRESHOLD",
    "DEFAULT_USER_SCOPE",
    "DYNAMIC_GATE_ABS_MAX",
    "DYNAMIC_GATE_ABS_MIN",
    "DYNAMIC_GATE_REL_MAX",
    "DYNAMIC_GATE_REL_MIN",
    "HIGH_EMOTION_INTENSITY",
    "LOW_ACCESS_THRESHOLD",
    "MIN_SEMANTIC_SIMILARITY",
    "RECALL_CANDIDATE_LIMIT",
    "RELATIVE_SIMILARITY_RATIO",
    "TOKEN_RE",
    "_CJK_RE",
    "keyword_tokens",
]
