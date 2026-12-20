"""Backward-compatibility re-export shim for TTS module.

Canonical implementation now lives in ``core.multimodal.tts``.
"""

from core.multimodal.tts import (  # noqa: F401
    TTSManager,
    TTSProvider,
    TTSStore,
    _VOICE_RE,
    _atomic_write,
    _speech_url,
    parse_voice_markers,
    strip_voice_markers,
    tts_secret_ref,
)

__all__ = [
    "TTSManager",
    "TTSProvider",
    "TTSStore",
    "_VOICE_RE",
    "_atomic_write",
    "_speech_url",
    "parse_voice_markers",
    "strip_voice_markers",
    "tts_secret_ref",
]
