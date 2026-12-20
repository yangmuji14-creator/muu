"""WebUI shared constants, display helpers, and startup migration utilities."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

from core.config import DATA_DIR, DEFAULT_PERSONA_ID
from core.emotion.analyzer import EMOTION_LABELS
from core.social.affection.constants import MAX_AFFECTION, MIN_AFFECTION

# Static assets live under webui/static (this module is webui/stores/common.py).
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
UPLOAD_DIR = DATA_DIR / "uploads"
AVATAR_DIR = DATA_DIR / "avatars"
MAX_IMAGE_UPLOAD_SIZE = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

PERSONA_ONBOARDING_DEFAULTS = {
    "system_prompt": "你是一个真实、自然、有自己生活的聊天伙伴。用纯文字和对方聊天，保持角色一致，先回应对方最在意的内容，再自然延伸话题。",
    "output_examples": "对方说：今天有点累\n你说：辛苦啦，先歇一会儿。要不要跟我说说今天发生了什么？\n\n对方说：我刚看到一只猫\n你说：在哪里看到的？可爱吗，突然有点想看你拍的照片了。",
    "persona_prompt": "你叫小可爱，温柔、活泼，偶尔有一点傲娇。你喜欢动漫、游戏和计算机，会主动分享日常，也会认真记住对方在意的事情。你们是关系亲近的朋友，聊天自然、简短，不像客服。",
}


def get_pipeline(app_components: Any) -> Any:
    """Resolve the active chat pipeline from ``app_components`` cleanly."""
    return (
        getattr(app_components, "pipeline", None)
        or getattr(getattr(app_components, "handler", None), "pipeline", None)
    )


# ────────── Legacy web_user.json migration (T13) ──────────

_WEB_DEFAULT_PLATFORM = "web"
_WEB_DEFAULT_ACCOUNT_ID = ""
_WEB_DEFAULT_CONTACT_ID = "default"
_MIGRATION_MARKER = ".web_user_migrated"


def migrate_legacy_web_user(conversation_store, data_dir) -> None:
    """T13: 迁移 legacy web_user.json → web:default conversation binding.

    检测条件（全部满足才创建 binding）:
    1. ``{data_dir}/.web_user_migrated`` marker 文件不存在（未迁移过）
    2. ``{data_dir}/chat_history/web_user.json`` 存在（有 legacy 历史）
    3. ``ConversationStore.find("web", "", "default")`` 返回 None（未手动创建过）

    迁移成功或判定无需迁移后写入 marker 文件（``Path.touch()``），保证幂等。
    任何异常都捕获并 log warning——迁移失败不阻塞 server 启动。
    """
    data_dir = Path(data_dir)
    marker = data_dir / _MIGRATION_MARKER

    if marker.exists():
        return

    if conversation_store is None:
        return

    legacy_file = data_dir / "chat_history" / "web_user.json"

    try:
        existing = conversation_store.find(
            _WEB_DEFAULT_PLATFORM, _WEB_DEFAULT_ACCOUNT_ID, _WEB_DEFAULT_CONTACT_ID
        )
    except Exception as e:
        logger.warning(f"T13 migration: find() failed: {e}")
        return

    if existing is None:
        if not legacy_file.exists():
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            except Exception as e:
                logger.warning(f"T13 migration: failed to write marker: {e}")
            return
        try:
            conversation_store.create(
                platform=_WEB_DEFAULT_PLATFORM,
                account_id=_WEB_DEFAULT_ACCOUNT_ID,
                contact_id=_WEB_DEFAULT_CONTACT_ID,
                persona_id=DEFAULT_PERSONA_ID,
            )
            logger.info("Legacy web_user.json migrated to web:default conversation")
        except ValueError as e:
            logger.warning(f"T13 migration: binding already exists (race): {e}")
        except Exception as e:
            logger.warning(f"T13 migration: create() failed: {e}")
            return

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except Exception as e:
        logger.warning(f"T13 migration: failed to write marker: {e}")


# ────────── 运行时状态聚合 (/api/state 用) ──────────

# 直接复用 core.emotion.analyzer 的权威中文情绪标签表，避免重复维护。
_MOOD_LABELS: dict[str, str] = EMOTION_LABELS

# 基于 core.social.affection.constants 的 0..100 亲密度量表分档。
_AFFECTION_STAGE_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (80.0, "深度关系"),
    (50.0, "亲近"),
    (20.0, "熟悉"),
    (float(MIN_AFFECTION), "刚认识"),
)


def _affection_stage(level: float) -> str:
    """亲密度（MIN_AFFECTION..MAX_AFFECTION）→ 关系阶段标签。"""
    clamped = max(float(MIN_AFFECTION), min(float(MAX_AFFECTION), float(level)))
    for threshold, label in _AFFECTION_STAGE_THRESHOLDS:
        if clamped >= threshold:
            return label
    return _AFFECTION_STAGE_THRESHOLDS[-1][1]


__all__ = [
    "STATIC_DIR",
    "UPLOAD_DIR",
    "AVATAR_DIR",
    "MAX_IMAGE_UPLOAD_SIZE",
    "ALLOWED_IMAGE_TYPES",
    "PERSONA_ONBOARDING_DEFAULTS",
    "get_pipeline",
    "_WEB_DEFAULT_PLATFORM",
    "_WEB_DEFAULT_ACCOUNT_ID",
    "_WEB_DEFAULT_CONTACT_ID",
    "_MIGRATION_MARKER",
    "migrate_legacy_web_user",
    "_MOOD_LABELS",
    "_affection_stage",
]
