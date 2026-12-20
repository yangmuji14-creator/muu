"""Unified reply message segmentation for external adapters.

Consolidates the segmentation logic previously duplicated between
``adapters/wechat.py`` and ``adapters/debounce.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from core.config import CONFIG_DIR
from core.emotion.expression import MessageSegmenter as _CoreMessageSegmenter


class MessageSegmenter:
    """Unified reply segmenter shared by WeChatAdapter and DebounceManager."""

    DEFAULT_MAX_LENGTH = 16
    DEFAULT_MAX_SEGMENTS = 6
    DEFAULT_DELAY_SECONDS = 0.8
    DEFAULT_TYPING_DELAY = 1.5
    MAX_DELAY_SECONDS = 3.0
    _PUNCT_RE = re.compile(r"(。|！|？|，|\n|\.|\!|\?|,)")

    @classmethod
    def load_max_length(
        cls,
        config_dir: Path | None = None,
        default: int = DEFAULT_MAX_LENGTH,
    ) -> int:
        """Read ``advanced.segment_max_length`` from settings.json with safe fallback."""
        base = config_dir or CONFIG_DIR
        try:
            settings_path = Path(base) / "settings.json"
            if settings_path.exists():
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                raw = (settings.get("advanced") or {}).get("segment_max_length", default)
                val = int(raw)
                if val > 0:
                    return val
        except Exception:
            pass
        return default

    @classmethod
    def split_by_length(
        cls,
        reply: str,
        *,
        max_length: int | None = None,
        config_dir: Path | None = None,
    ) -> list[str]:
        """Split reply into chunks bounded by ``max_length`` via core segmenter."""
        if not reply:
            return []
        limit = (
            max_length
            if (max_length is not None and max_length > 0)
            else cls.load_max_length(config_dir=config_dir)
        )
        if len(reply) <= limit:
            return [reply]
        try:
            segmented = _CoreMessageSegmenter.segment(reply, max_segment_length=limit)
            segs = [s for s in segmented.segments if s and s.strip()]
            return segs or [reply]
        except Exception:
            return [reply]

    @classmethod
    def split_bounded(
        cls,
        reply: str,
        *,
        max_segments: int = DEFAULT_MAX_SEGMENTS,
    ) -> list[str]:
        """Split reply at sentence punctuation, grouping to at most ``max_segments`` chunks."""
        if not reply:
            return []
        max_segs = max(1, int(max_segments))
        raw = cls._PUNCT_RE.split(reply)
        sentences: list[str] = []
        i = 0
        while i < len(raw):
            if i + 1 < len(raw):
                delim = raw[i + 1]
                if delim in ("，", ","):
                    sentence = raw[i].strip()
                else:
                    sentence = (raw[i] + delim).strip()
                i += 2
            else:
                sentence = raw[i].strip()
                i += 1
            if sentence:
                sentences.append(sentence)

        if not sentences:
            return [reply]

        group_size = max(1, (len(sentences) + max_segs - 1) // max_segs)
        segments: list[str] = []
        for j in range(0, len(sentences), group_size):
            segment = "".join(sentences[j:j + group_size]).strip()
            if segment:
                segments.append(segment)
        return segments or [reply]

    @classmethod
    def typing_delay(
        cls,
        index: int,
        total_segments: int,
        default_delay: float = DEFAULT_TYPING_DELAY,
    ) -> float:
        """Estimate natural inter-segment typing delay (clamped to MAX_DELAY_SECONDS)."""
        try:
            fn = getattr(_CoreMessageSegmenter, "get_typing_delay", None)
            delay = float(fn(index, total_segments)) if callable(fn) else default_delay
        except Exception:
            delay = default_delay
        return max(0.0, min(delay, cls.MAX_DELAY_SECONDS))

    @classmethod
    async def send_segments(
        cls,
        segments: list[str],
        send_fn: Callable[[str], Awaitable[None]],
        *,
        delay_fn: Callable[[int, int], float] | None = None,
        fixed_delay: float | None = None,
    ) -> None:
        """Send pre-split segments sequentially with inter-segment delays."""
        total = len(segments)
        for idx, seg in enumerate(segments):
            if idx > 0:
                if fixed_delay is not None:
                    delay = fixed_delay
                elif delay_fn is not None:
                    delay = delay_fn(idx, total)
                else:
                    delay = cls.typing_delay(idx, total)
                if delay > 0:
                    await asyncio.sleep(delay)
            await send_fn(seg)


__all__ = ["MessageSegmenter"]
