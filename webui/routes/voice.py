"""语音服务商与音频路由域。"""

from __future__ import annotations

import re

from aiohttp import web
from loguru import logger

from core.multimodal.tts import TTSProvider
from webui.stores.tts_store import (
    _serve_audio_bytes,
    _tts_cache_dir,
    _tts_manager,
    _tts_store,
)


def register(routes, app_components):

    def _providers_public() -> list[dict]:
        out = []
        for p in _tts_store().load_providers():
            d = p.to_dict()
            d["has_api_key"] = bool(d.pop("api_key", ""))
            out.append(d)
        return out

    @routes.get("/api/voice-providers")
    async def get_voice_providers(_request):
        store = _tts_store()
        active = store.active_provider()
        return web.json_response({
            "providers": _providers_public(),
            "active": active.name if active else None,
        })

    @routes.post("/api/voice-providers")
    async def post_voice_provider(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求格式不正确"}, status=400)
        name = str(body.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "服务商名称不能为空"}, status=400)
        store = _tts_store()
        providers = store.load_providers()
        if any(p.name == name for p in providers):
            return web.json_response({"error": "服务商已存在"}, status=409)
        providers.append(TTSProvider.from_dict(body))
        store.save_providers(providers)
        return web.json_response({"ok": True})

    @routes.put("/api/voice-providers/{name}")
    async def put_voice_provider(request):
        name = request.match_info["name"]
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求格式不正确"}, status=400)
        store = _tts_store()
        providers = store.load_providers()
        found = next((p for p in providers if p.name == name), None)
        if found is None:
            return web.json_response({"error": "not found"}, status=404)
        updated = TTSProvider.from_dict({**found.to_dict(), **body, "name": name})
        idx = providers.index(found)
        # 未传新 api_key 时保留旧 key（前端 masked，不发回明文）
        if not body.get("api_key") and found.api_key:
            updated.api_key = found.api_key
        providers[idx] = updated
        store.save_providers(providers)
        return web.json_response({"ok": True})

    @routes.delete("/api/voice-providers/{name}")
    async def delete_voice_provider(request):
        name = request.match_info["name"]
        store = _tts_store()
        providers = store.load_providers()
        nxt = [p for p in providers if p.name != name]
        if len(nxt) == len(providers):
            return web.json_response({"error": "not found"}, status=404)
        store.save_providers(nxt)
        return web.json_response({"ok": True})

    @routes.post("/api/voice-providers/{name}/test")
    async def test_voice_provider(request):
        name = request.match_info["name"]
        store = _tts_store()
        prov = next((p for p in store.load_providers() if p.name == name), None)
        if prov is None:
            return web.json_response({"error": "not found"}, status=404)
        try:
            data = await _tts_manager().synthesize("你好，我是慕。", provider=prov)
        except Exception as e:
            logger.warning(f"voice provider {name} test failed: {e}")
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return web.json_response({"ok": True, "bytes": len(data)})

    @routes.get("/api/audio/synthesize")
    async def synthesize_audio(request):
        """按给文字 + 可选音色合成一段语音（供试听 / 前端预合成用）。"""
        text = request.query.get("text", "").strip()
        if not text:
            return web.json_response({"error": "text 不能为空"}, status=400)
        if len(text) > 500:
            return web.json_response({"error": "text 过长"}, status=400)
        voice = request.query.get("voice", "").strip() or None
        try:
            data = await _tts_manager().synthesize(text, voice=voice)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        return _serve_audio_bytes(request, data)

    @routes.get("/api/audio/{persona_id}/{fname}")
    async def get_audio_file(request):
        fname = request.match_info["fname"]
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]+", fname)
            or ".." in fname
            or fname.startswith(".")
        ):
            return web.json_response({"error": "invalid name"}, status=400)
        path = _tts_cache_dir() / fname
        if not path.is_file():
            return web.json_response({"error": "not found"}, status=404)
        return _serve_audio_bytes(request, path.read_bytes())
