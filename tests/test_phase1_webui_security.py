"""Phase 1 regression tests: WebUI security, shutdown, routes, TTS & MCP fixes."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from core.chat.scope_registry import ScopeExecutionRegistry
from core.config import build_web_uid
from core.security.secrets import SecretManager, UnavailableBackend
from webui import server as webui_server
from webui.routes import (
    bootstrap as bootstrap_routes,
    chat as chat_routes,
    mcp as mcp_routes,
    memory as memory_routes,
    model as model_routes,
    moments as moments_routes,
    persona as persona_routes,
    plugins as plugins_routes,
    system as system_routes,
    voice as voice_routes,
)
from webui.stores import (
    mcp_config,
    moments_store,
    settings_store,
    tts_store,
)
from webui.tts import TTSManager, TTSProvider, TTSStore, _speech_url


async def _make_client(app: web.Application) -> TestClient:
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


# ── 1. CSRF middleware ────────────────────────────────────────────────────────


class TestCsrfMiddleware:
    @pytest.mark.asyncio
    async def test_csrf_rules_and_allowances(self, monkeypatch):
        monkeypatch.delenv("MU_WEB_ALLOWED_ORIGINS", raising=False)
        app = web.Application(middlewares=[webui_server._csrf_middleware()])

        async def ok(_req):
            return web.json_response({"ok": True})

        app.router.add_get("/item", ok)
        app.router.add_post("/item", ok)
        app.router.add_put("/item", ok)
        app.router.add_patch("/item", ok)
        app.router.add_delete("/item", ok)

        client = await _make_client(app)
        try:
            # Safe method allowed even with cross-site headers
            r = await client.get(
                "/item",
                headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.test"},
            )
            assert r.status == 200

            # Unsafe methods without Origin/Sec-Fetch-Site allowed (local curl/scripts/tests)
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                r = await client.request(method, "/item")
                assert r.status == 200

            # Reject Sec-Fetch-Site: cross-site on unsafe methods
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                r = await client.request(
                    method, "/item", headers={"Sec-Fetch-Site": "cross-site"}
                )
                assert r.status == 403

            # Reject mismatched Origin on unsafe methods
            r = await client.post("/item", headers={"Origin": "https://evil.example"})
            assert r.status == 403

            # Reject Origin: null
            r = await client.post("/item", headers={"Origin": "null"})
            assert r.status == 403

            # Allow same-origin Origin header
            same_origin = f"http://{client.host}:{client.port}"
            r = await client.post(
                "/item",
                headers={"Origin": same_origin, "Sec-Fetch-Site": "same-origin"},
            )
            assert r.status == 200

            # Allow explicitly whitelisted origin via MU_WEB_ALLOWED_ORIGINS
            monkeypatch.setenv(
                "MU_WEB_ALLOWED_ORIGINS",
                "http://localhost:5173, https://trusted.example",
            )
            r = await client.post("/item", headers={"Origin": "http://localhost:5173"})
            assert r.status == 200
            r = await client.post("/item", headers={"Origin": "https://trusted.example"})
            assert r.status == 200
            r = await client.post("/item", headers={"Origin": "https://other.example"})
            assert r.status == 403

            # CRITICAL: Never reject based on Host or Content-Type headers
            r = await client.post(
                "/item",
                data="plain text body",
                headers={
                    "Host": "custom.local.alias:9999",
                    "Content-Type": "text/plain",
                },
            )
            assert r.status == 200
        finally:
            await client.close()


# ── 2. Server shutdown crash & resource cleanup ───────────────────────────────


class TestServerShutdown:
    @pytest.mark.asyncio
    async def test_run_web_clean_shutdown_no_attribute_error(self, monkeypatch):
        cleanup_calls: list[str] = []

        class FakeAppRunner:
            def __init__(self, app):
                self.app = app

            async def setup(self):
                cleanup_calls.append("web_setup")

            async def cleanup(self):
                cleanup_calls.append("web_cleanup")

        class FakeTCPSite:
            def __init__(self, runner, host, port):
                self.runner = runner

            async def start(self):
                cleanup_calls.append("site_start")

        class FakeProactiveRunner:
            def __init__(self, **kwargs):
                pass

            def start(self):
                cleanup_calls.append("proactive_start")

            async def stop(self):
                cleanup_calls.append("proactive_stop")

        class FakePoster:
            def __init__(self, **kwargs):
                self.stopped = False

            async def run(self):
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cleanup_calls.append("poster_cancelled")
                    raise

            def stop(self):
                self.stopped = True
                cleanup_calls.append("poster_stop")

        mcp_mock = SimpleNamespace(
            load_and_connect=AsyncMock(return_value=1),
            disconnect_all=AsyncMock(side_effect=lambda: cleanup_calls.append("mcp_disconnect_all")),
        )
        adapter_mock = SimpleNamespace(
            _message_handler=object(),
            stop_all=AsyncMock(side_effect=lambda: cleanup_calls.append("adapter_stop_all")),
        )
        pipeline_mock = SimpleNamespace(
            shutdown=AsyncMock(side_effect=lambda: cleanup_calls.append("pipeline_shutdown")),
        )
        comps = SimpleNamespace(
            mcp_manager=mcp_mock,
            adapter_manager=adapter_mock,
            handler=SimpleNamespace(pipeline=pipeline_mock),
            advanced_config={},
            proactive=SimpleNamespace(),
            conversation_store=SimpleNamespace(),
            chat_history=SimpleNamespace(),
            mood_manager=SimpleNamespace(),
            open_loop=SimpleNamespace(),
            memory_mgr=SimpleNamespace(),
            registry=SimpleNamespace(get=lambda: None),
            persona_loader=None,
        )

        monkeypatch.setattr(webui_server, "_seed_default_mcp_config", lambda: None)
        monkeypatch.setattr(webui_server, "_make_app", lambda app_c, host=None: web.Application())
        monkeypatch.setattr(webui_server, "_autostart_wechat_adapters", AsyncMock())
        monkeypatch.setattr(webui_server, "MomentsAutoPoster", FakePoster)
        monkeypatch.setattr(web, "AppRunner", FakeAppRunner)
        monkeypatch.setattr(web, "TCPSite", FakeTCPSite)

        import core.proactive_runner as pr_mod
        monkeypatch.setattr(pr_mod, "ProactiveRunner", FakeProactiveRunner)

        task = asyncio.create_task(webui_server.run_web(comps, host="127.0.0.1", port=0))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert "proactive_stop" in cleanup_calls
        assert "poster_stop" in cleanup_calls
        assert "poster_cancelled" in cleanup_calls
        assert "adapter_stop_all" in cleanup_calls
        assert "mcp_disconnect_all" in cleanup_calls
        assert "pipeline_shutdown" in cleanup_calls
        assert "web_cleanup" in cleanup_calls
        assert comps.moments_poster_task.done()


# ── 3, 4, 5. Chat NameErrors, Image XSS/Orphans, Scope Locking & Dedup ───────


class TestChatSecurityAndScope:
    @pytest.mark.asyncio
    async def test_chat_sticker_and_tts_no_name_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tts_store, "TTS_AUDIO_DIR", tmp_path / "tts_audio")

        class FakeTTSManager:
            async def synthesize(self, text: str, **_kw) -> bytes:
                return b"FAKE-MP3-BYTES"

        monkeypatch.setattr(tts_store, "_tts_manager", lambda: FakeTTSManager())

        resolved_stickers = []

        class FakeStickerService:
            def resolve(self, pack, emotion, filename):
                resolved_stickers.append((pack, emotion, filename))
                return tmp_path / filename

        class FakePipeline:
            async def process(self, user_id, content, persona_id, on_token=None, sticker=None, **_kw):
                assert sticker is not None
                assert sticker["pack"] == "default"
                return "[语音]你好呀", 10

        comps = SimpleNamespace(
            sticker_service=FakeStickerService(),
            handler=SimpleNamespace(pipeline=FakePipeline()),
            scope_registry=ScopeExecutionRegistry(),
        )
        routes = web.RouteTableDef()
        chat_routes.register(routes, comps)
        voice_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            resp = await client.post(
                "/api/chat",
                json={
                    "content": "hi",
                    "persona_id": "p1",
                    "sticker": {"pack": "default", "emotion": "happy", "filename": "a.png"},
                },
            )
            assert resp.status == 200
            text = await resp.text()
            assert "event: done" in text
            # Parse done payload
            done_line = [ln for ln in text.splitlines() if ln.startswith("data: ")][-1]
            payload = json.loads(done_line[len("data: "):])
            assert payload["reply"] == "你好呀"
            assert payload["voice_url"].startswith("/api/audio/p1/")
            assert resolved_stickers == [("default", "happy", "a.png")]

            # Audio file is retrievable via voice route
            audio_resp = await client.get(payload["voice_url"])
            assert audio_resp.status == 200
            assert await audio_resp.read() == b"FAKE-MP3-BYTES"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_image_upload_xss_extension_and_orphan_cleanup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chat_routes, "DATA_DIR", tmp_path)
        monkeypatch.setattr(chat_routes, "MAX_IMAGE_UPLOAD_SIZE", 64)

        class FakeVision:
            main_is_multimodal = False

            async def process(self, path, prompt):
                return "a cute cat"

        class FakeStore:
            def get(self, cid):
                if cid == "conv_ok":
                    return SimpleNamespace(
                        platform="web", account_id="", contact_id="p1", persona_id="p1"
                    )
                return None

        comps = SimpleNamespace(
            vision_manager=FakeVision(),
            conversation_store=FakeStore(),
            handler=SimpleNamespace(pipeline=SimpleNamespace(process=AsyncMock(return_value=("ok", 1)))),
            scope_registry=ScopeExecutionRegistry(),
            advanced_config={"debounce_seconds": 60},
        )
        routes = web.RouteTableDef()
        chat_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        attach_dir = tmp_path / "attachments" / "web"
        client = await _make_client(app)
        try:
            # 1) Malicious .html filename with image/png -> saved as .png (NEVER .html)
            form = FormData()
            form.add_field("image", b"\x89PNG\r\n", filename="evil.html", content_type="image/png")
            form.add_field("conversation_id", "conv_ok")
            r = await client.post("/api/upload/image", data=form)
            assert r.status == 200
            body = await r.json()
            assert body["image_url"].endswith(".png")
            assert not body["image_url"].endswith(".html")
            saved_files = list(attach_dir.iterdir())
            assert len(saved_files) == 1
            assert saved_files[0].suffix == ".png"
            # Clean up for next checks
            saved_files[0].unlink()

            # 2) Unsupported content type -> 415, 0 files left
            form = FormData()
            form.add_field("image", b"<script>alert(1)</script>", filename="x.html", content_type="text/html")
            r = await client.post("/api/upload/image", data=form)
            assert r.status == 415
            assert list(attach_dir.iterdir()) == []

            # 3) Oversized upload -> 413, 0 files left
            form = FormData()
            form.add_field("image", b"x" * 128, filename="big.jpg", content_type="image/jpeg")
            r = await client.post("/api/upload/image", data=form)
            assert r.status == 413
            assert list(attach_dir.iterdir()) == []

            # 4) Conversation not found AFTER image part -> 404, temp/saved file unlinked!
            form = FormData()
            form.add_field("image", b"abc", filename="pic.webp", content_type="image/webp")
            form.add_field("conversation_id", "missing_conv")
            r = await client.post("/api/upload/image", data=form)
            assert r.status == 404
            assert list(attach_dir.iterdir()) == []

            # 5) Duplicate image part -> first file unlinked, only one remains
            form = FormData()
            form.add_field("image", b"first", filename="a.gif", content_type="image/gif")
            form.add_field("image", b"second", filename="b.jpeg", content_type="image/jpeg")
            form.add_field("conversation_id", "conv_ok")
            r = await client.post("/api/upload/image", data=form)
            assert r.status == 200
            body = await r.json()
            assert body["image_url"].endswith(".jpg")
            remaining = list(attach_dir.iterdir())
            assert len(remaining) == 1
            assert remaining[0].read_bytes() == b"second"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_scope_serialization_dedup_pending_isolation_and_delete_last_404(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(chat_routes, "DATA_DIR", tmp_path)

        active_in_scope = 0
        max_concurrent = 0
        calls = []

        class SlowPipeline:
            async def process(self, user_id, content, persona_id, on_token=None, image=None, **_kw):
                nonlocal active_in_scope, max_concurrent
                active_in_scope += 1
                max_concurrent = max(max_concurrent, active_in_scope)
                calls.append((user_id, content, persona_id, image))
                await asyncio.sleep(0.08)
                active_in_scope -= 1
                return f"reply:{content}:{image or 'none'}", 1

        class FakeVision:
            main_is_multimodal = False

            async def process(self, path, prompt):
                return f"desc:{Path(path).name}"

        bindings = {
            "c1": SimpleNamespace(platform="web", account_id="", contact_id="p1", persona_id="p1"),
            "c2": SimpleNamespace(platform="web", account_id="", contact_id="p2", persona_id="p2"),
        }

        class FakeStore:
            def get(self, cid):
                return bindings.get(cid)

        history_msgs = {build_web_uid("p1"): [{"role": "user", "content": "a"}]}

        class FakeHistory:
            def delete_last_messages(self, uid):
                history_msgs.get(uid, []).clear()

            def get_messages(self, uid):
                return history_msgs.get(uid, [])

        comps = SimpleNamespace(
            vision_manager=FakeVision(),
            conversation_store=FakeStore(),
            chat_history=FakeHistory(),
            handler=SimpleNamespace(pipeline=SlowPipeline()),
            scope_registry=ScopeExecutionRegistry(),
            advanced_config={"debounce_seconds": 60},
        )
        routes = web.RouteTableDef()
        chat_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        async def _post_sse(payload: dict, headers: dict | None = None):
            resp = await client.post("/api/chat", json=payload, headers=headers)
            body = await resp.text()
            return resp.status, body

        client = await _make_client(app)
        try:
            # 1) Concurrent requests on same scope are serialized even when _memory_scope returns None
            (s1, _), (s2, _) = await asyncio.gather(
                _post_sse({"content": "m1", "conversation_id": "c1"}),
                _post_sse({"content": "m2", "conversation_id": "c1"}),
            )
            assert s1 == 200 and s2 == 200
            assert len(calls) == 2
            assert max_concurrent == 1

            # 2) X-Request-ID deduplication works
            calls.clear()
            sd1, _ = await _post_sse(
                {"content": "dup", "conversation_id": "c1"},
                headers={"X-Request-ID": "req-abc"},
            )
            sd2, _ = await _post_sse(
                {"content": "dup", "conversation_id": "c1"},
                headers={"X-Request-ID": "req-abc"},
            )
            assert sd1 == 200 and sd2 == 200
            assert len(calls) == 1

            # 3) pending_images isolated per effective_scope (c1 vs c2)
            calls.clear()
            f1 = FormData()
            f1.add_field("image", b"img1", filename="1.png", content_type="image/png")
            f1.add_field("conversation_id", "c1")
            up1 = await (await client.post("/api/upload/image", data=f1)).json()

            f2 = FormData()
            f2.add_field("image", b"img2", filename="2.png", content_type="image/png")
            f2.add_field("conversation_id", "c2")
            up2 = await (await client.post("/api/upload/image", data=f2)).json()

            sc1, _ = await _post_sse({"content": "ask1", "conversation_id": "c1"})
            sc2, _ = await _post_sse({"content": "ask2", "conversation_id": "c2"})
            assert sc1 == 200 and sc2 == 200
            assert calls[0][3] == up1["image_url"]
            assert calls[1][3] == up2["image_url"]

            # 4) DELETE /api/history/last returns 404 for unknown conversation_id
            r404 = await client.delete("/api/history/last?conversation_id=nope")
            assert r404.status == 404

            # 5) DELETE /api/history/last takes the same effective_scope lock as /api/chat
            locked_seen = False

            async def _checked_delete():
                nonlocal locked_seen
                await asyncio.sleep(0.02)
                locked_seen = comps.scope_registry.is_busy(build_web_uid("p1"))
                r_del = await client.delete("/api/history/last?conversation_id=c1")
                return r_del.status

            (sc_lock, _), del_status = await asyncio.gather(
                _post_sse({"content": "hold", "conversation_id": "c1"}),
                _checked_delete(),
            )
            assert sc_lock == 200
            assert del_status == 200
            assert locked_seen is True
        finally:
            await client.close()


# ── 6. Persona routes, path traversal, avatar upload, conversation deletion ──


class TestPersonaAndConversations:
    @pytest.mark.asyncio
    async def test_tags_routes_not_shadowed_and_persona_id_validation(self, tmp_path, monkeypatch):
        monkeypatch.setattr(persona_routes, "AVATAR_DIR", tmp_path / "avatars")
        monkeypatch.setattr(persona_routes, "AVATAR_MAX_SIZE", 32)
        (tmp_path / "avatars").mkdir(parents=True, exist_ok=True)
        existing_avatar = tmp_path / "avatars" / "p1.png"
        existing_avatar.write_bytes(b"OLD-AVATAR")
        other_avatar = tmp_path / "avatars" / "victim.png"
        other_avatar.write_bytes(b"VICTIM")

        personas = {
            "p1": SimpleNamespace(id="p1", name="小慕", avatar="/avatars/p1.png"),
            "p2": SimpleNamespace(id="p2", name="小雨", avatar=""),
        }

        class FakeLoader:
            USER_FIELDS = {"name", "avatar"}
            ADVANCED_FIELDS = set()

            def get(self, pid):
                return personas.get(pid)

            def list_all(self):
                return list(personas.values())

            def add(self, p):
                personas[p.id] = p

            def update(self, pid, **fields):
                for k, v in fields.items():
                    setattr(personas[pid], k, v)
                return personas[pid]

            def delete(self, pid):
                return personas.pop(pid, None) is not None

        comps = SimpleNamespace(
            persona_loader=FakeLoader(),
            conversation_store=SimpleNamespace(list=lambda: []),
        )
        routes = web.RouteTableDef()
        persona_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            # 1) /api/persona/tags and /api/persona/tags/preview NOT shadowed by {persona_id}
            r_tags = await client.get("/api/persona/tags")
            assert r_tags.status == 200
            tags_data = await r_tags.json()
            assert "tags" in tags_data and "max_tags" in tags_data

            r_prev = await client.post("/api/persona/tags/preview", json={"tags": []})
            assert r_prev.status == 200
            assert "speaking" in (await r_prev.json())

            # 2) Strict persona_id regex validation (400 on invalid)
            for bad_id in ("../evil", "a*b", "bad.id", "x" * 65, "has space"):
                r = await client.post("/api/persona", json={"id": bad_id, "name": "Test"})
                assert r.status == 400, bad_id

            # Path-traversal/glob attempt on delete avatar MUST return 400 and keep victim.png
            r = await client.delete("/api/persona/*/avatar")
            assert r.status == 400
            assert other_avatar.exists()

            r = await client.delete("/api/persona/bad.id")
            assert r.status == 400

            r = await client.post("/api/persona/bad.id/avatar")
            assert r.status == 400

            # 3) Oversized avatar upload (>2MB / patched 32B) returns 413 and preserves old avatar
            form = FormData()
            form.add_field("file", b"X" * 64, filename="big.jpg", content_type="image/jpeg")
            r = await client.post("/api/persona/p1/avatar", data=form)
            assert r.status == 413
            assert existing_avatar.exists()
            assert existing_avatar.read_bytes() == b"OLD-AVATAR"
            assert not list((tmp_path / "avatars").glob(".tmp_*"))

            # Valid avatar upload replaces old avatar cleanly
            form = FormData()
            form.add_field("file", b"NEW-JPG", filename="ok.jpg", content_type="image/jpeg")
            r = await client.post("/api/persona/p1/avatar", data=form)
            assert r.status == 200
            assert (tmp_path / "avatars" / "p1.jpg").read_bytes() == b"NEW-JPG"
            assert not existing_avatar.exists()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_delete_conversation_legacy_mapping_and_shared_key_guard(self):
        deleted_users: list[str] = []

        class FakeHistory:
            def delete_user(self, uid):
                deleted_users.append(uid)

        class FakeConvStore:
            def __init__(self, items):
                self._items = dict(items)

            def get(self, cid):
                return self._items.get(cid)

            def delete(self, cid):
                return self._items.pop(cid, None) is not None

            def list(self):
                return list(self._items.values())

        store = FakeConvStore({
            "legacy": SimpleNamespace(
                conversation_id="legacy", platform="web", account_id="",
                contact_id="default", persona_id="girlfriend_001",
            ),
            "c_a": SimpleNamespace(
                conversation_id="c_a", platform="web", account_id="",
                contact_id="p1", persona_id="p1",
            ),
            "c_b": SimpleNamespace(
                conversation_id="c_b", platform="web", account_id="",
                contact_id="p1_alt", persona_id="p1",
            ),
        })
        comps = SimpleNamespace(conversation_store=store, chat_history=FakeHistory())
        routes = web.RouteTableDef()
        persona_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            # 1) Legacy web:default deletes "web_user", NOT "web::girlfriend_001"
            r = await client.delete("/api/conversations/legacy")
            assert r.status == 200
            assert deleted_users == ["web_user"]

            # 2) Deleting first of two conversations sharing web::p1 MUST NOT delete history
            deleted_users.clear()
            r = await client.delete("/api/conversations/c_a")
            assert r.status == 200
            assert deleted_users == []

            # 3) Deleting the last conversation for web::p1 DOES delete history
            r = await client.delete("/api/conversations/c_b")
            assert r.status == 200
            assert deleted_users == [build_web_uid("p1")]
        finally:
            await client.close()


# ── 7. Other WebUI routes ─────────────────────────────────────────────────────


class TestOtherWebUIRoutes:
    @pytest.mark.asyncio
    async def test_system_backup_oversized_closes_before_unlink(self, tmp_path, monkeypatch):
        monkeypatch.setattr(system_routes, "MAX_BACKUP_UPLOAD_SIZE", 16)
        monkeypatch.setattr(system_routes, "DATA_DIR", tmp_path)
        routes = web.RouteTableDef()
        comps = SimpleNamespace(sticker_service=MagicMock(), registry=None, mcp_manager=None)
        system_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            for endpoint in ("/api/backup/inspect", "/api/restore"):
                form = FormData()
                form.add_field("backup", b"Z" * 64, filename="big.zip", content_type="application/zip")
                r = await client.post(endpoint, data=form)
                assert r.status == 413
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_plugins_sticker_import_size_and_invalid_multipart(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plugins_routes, "DATA_DIR", tmp_path)
        monkeypatch.setattr(plugins_routes, "MAX_STICKER_IMPORT_SIZE", 16)
        routes = web.RouteTableDef()
        comps = SimpleNamespace(sticker_service=MagicMock())
        plugins_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            # Invalid multipart -> 400
            r = await client.post(
                "/api/stickers/import",
                data="not multipart",
                headers={"Content-Type": "application/json"},
            )
            assert r.status == 400

            # Oversized upload -> 413 and temp file removed
            form = FormData()
            form.add_field("pack", "mypack")
            form.add_field("file", b"X" * 64, filename="huge.zip", content_type="application/zip")
            r = await client.post("/api/stickers/import", data=form)
            assert r.status == 413
            assert not list(tmp_path.glob("tmp-sticker-import-*.zip"))
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_moments_invalid_json_returns_400(self, tmp_path, monkeypatch):
        monkeypatch.setattr(moments_store, "_MOMENTS_PATH", tmp_path / "moments.json")
        routes = web.RouteTableDef()
        moments_routes.register(routes, SimpleNamespace())
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            r1 = await client.post("/api/moments", data="{bad", headers={"Content-Type": "application/json"})
            assert r1.status == 400
            r2 = await client.post(
                "/api/moments/mom_aaaaaaaaaaaa/replies",
                data="{bad",
                headers={"Content-Type": "application/json"},
            )
            assert r2.status == 400
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_mcp_invalid_json_and_disconnect_on_delete(self, tmp_path, monkeypatch):
        cfg = tmp_path / "mcp_servers.json"
        cfg.write_text(
            json.dumps({"servers": [{"name": "srv1", "command": "python", "args": []}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr(mcp_config, "_MCP_SERVERS_PATH", cfg)
        disconnected = []

        async def _disc(srv):
            disconnected.append(srv["name"])

        comps = SimpleNamespace(
            mcp_manager=SimpleNamespace(disconnect_server=_disc, get_status=lambda: {})
        )
        routes = web.RouteTableDef()
        mcp_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            r_post = await client.post(
                "/api/mcp/servers", data="{bad", headers={"Content-Type": "application/json"}
            )
            assert r_post.status == 400
            r_put = await client.put(
                "/api/mcp/servers/srv1", data="{bad", headers={"Content-Type": "application/json"}
            )
            assert r_put.status == 400

            r_del = await client.delete("/api/mcp/servers/srv1")
            assert r_del.status == 200
            assert disconnected == ["srv1"]
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_memory_vector_endpoints_run_off_event_loop_thread(self):
        loop_tid = threading.get_ident()
        observed_tids: dict[str, int] = {}

        class FakeMemoryMgr:
            def embedding_status(self):
                observed_tids["status"] = threading.get_ident()
                return {"ready": True}

            def semantic_search(self, user_id, query, top_k=5):
                observed_tids["search"] = threading.get_ident()
                return [{"memory_id": "m1", "content": query, "score": 0.9}]

            def reindex_all(self, user_id=None, force=False):
                observed_tids["reindex"] = threading.get_ident()
                return {"indexed": 1, "skipped": 0, "failed": 0}

        routes = web.RouteTableDef()
        memory_routes.register(routes, SimpleNamespace(memory_mgr=FakeMemoryMgr()))
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            assert (await client.get("/api/memory/status")).status == 200
            assert (await client.get("/api/memory/search?q=hello")).status == 200
            assert (await client.post("/api/memory/reindex", json={"force": True})).status == 200
            assert observed_tids["status"] != loop_tid
            assert observed_tids["search"] != loop_tid
            assert observed_tids["reindex"] != loop_tid
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_bootstrap_test_allows_custom_base_url(self, monkeypatch):
        called = {}

        async def fake_test(*, base_url, api_key, model_name):
            called.update(base_url=base_url, api_key=api_key, model_name=model_name)
            return {"ok": True, "code": "ok", "message": "连接成功"}

        monkeypatch.setattr(bootstrap_routes, "test_provider_connection", fake_test)
        routes = web.RouteTableDef()
        bootstrap_routes.register(routes, SimpleNamespace())
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            # Unknown provider WITH custom base_url -> allowed!
            r = await client.post(
                "/api/bootstrap/test",
                json={
                    "provider": "my_custom_proxy",
                    "base_url": "https://proxy.example.com/v1",
                    "api_key": "sk-test",
                    "model_name": "gpt-4o-mini",
                },
            )
            assert r.status == 200
            assert called == {
                "base_url": "https://proxy.example.com/v1",
                "api_key": "sk-test",
                "model_name": "gpt-4o-mini",
            }

            # Unknown provider WITHOUT base_url -> 400
            r2 = await client.post(
                "/api/bootstrap/test",
                json={"provider": "unknown_without_url", "api_key": "sk-test"},
            )
            assert r2.status == 400
        finally:
            await client.close()

    def test_settings_apply_live_syncs_proactive_attributes(self):
        proactive = SimpleNamespace(
            enabled=True,
            _active_start=7,
            _active_end=23,
            _interval_min=30,
            _interval_max=180,
        )
        app = SimpleNamespace(
            registry=SimpleNamespace(available_models=[]),
            advanced_config={},
            proactive=proactive,
        )
        settings_store._apply_live(
            app,
            {
                "proactive_enabled": False,
                "proactive_active_start": 9,
                "proactive_active_end": 21,
                "proactive_interval_min": 45,
                "proactive_interval_max": 120,
            },
        )
        assert proactive.enabled is False
        assert proactive._active_start == 9
        assert proactive._active_end == 21
        assert proactive._interval_min == 45
        assert proactive._interval_max == 120

    @pytest.mark.asyncio
    async def test_model_switch_role_and_delete_propagate_to_all_components(
        self, tmp_path, monkeypatch
    ):
        settings_path = tmp_path / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "default_model": "m1",
                    "models": {
                        "m1": {
                            "provider": "openai",
                            "model_name": "gpt-a",
                            "base_url": "https://a.test/v1",
                            "api_key": "sk-a",
                            "multimodal": "no",
                        },
                        "m2": {
                            "provider": "openai",
                            "model_name": "gpt-b",
                            "base_url": "https://b.test/v1",
                            "api_key": "sk-b",
                            "multimodal": "yes",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(settings_store, "SETTINGS_PATH", settings_path)

        class FakeLLM:
            def __init__(self, key, model_name, base_url):
                self.key = key
                self.model_name = model_name
                self.base_url = base_url

            async def chat(self, **_kw):
                return SimpleNamespace(content=f"from-{self.key}-{self.model_name}")

        class FakeRegistry:
            def __init__(self):
                self._models = {}
                self._default = None
                self.load_config(settings_path)

            def load_config(self, path):
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                self._default = data.get("default_model")
                self._models = {
                    k: FakeLLM(k, v["model_name"], v["base_url"])
                    for k, v in (data.get("models") or {}).items()
                }

            def reload_entry(self, key, cfg):
                llm = FakeLLM(key, cfg["model_name"], cfg["base_url"])
                self._models[key] = llm
                self._default = key
                return llm

            @property
            def available_models(self):
                return list(self._models.keys())

            def get(self, name=None):
                target = name or self._default
                return self._models[target]

        registry = FakeRegistry()
        activate_calls = []

        class FakePipeline:
            def __init__(self):
                self._llm = registry.get()

            def set_llm(self, llm):
                self._llm = llm

        class FakeHandler:
            def __init__(self):
                self.pipeline = FakePipeline()

            def activate_default_model(self):
                llm = registry.get()
                activate_calls.append(llm.model_name)
                self.pipeline.set_llm(llm)
                return llm

        class FakeVision:
            def __init__(self):
                self._main_model = registry.get()
                self.declared = "no"
                self.image_chain = ""

            def update_main_model(self, llm):
                self._main_model = llm

            def set_multimodal_declared(self, val):
                self.declared = val

        class FakeLifeSummary:
            def __init__(self):
                self._llm = registry.get()
                self._persona_loader = object()
                self._memory_mgr = object()
                self._mood_engine = object()

            def configure_diary_generation(self, *, llm=None, persona_loader=None, memory_mgr=None, mood_engine=None):
                self._llm = llm
                self._persona_loader = persona_loader
                self._memory_mgr = memory_mgr
                self._mood_engine = mood_engine

        class FakeProactive:
            def __init__(self):
                self._llm_generate = None

            def set_llm_generator(self, fn):
                self._llm_generate = fn

        poster = SimpleNamespace(_generate_fn=None)
        life_summary = FakeLifeSummary()
        kept_mem_mgr = life_summary._memory_mgr
        kept_mood = life_summary._mood_engine
        proactive = FakeProactive()
        vision = FakeVision()
        handler = FakeHandler()

        comps = SimpleNamespace(
            registry=registry,
            handler=handler,
            vision_manager=vision,
            life_summary=life_summary,
            proactive=proactive,
            moments_poster=poster,
            persona_loader=life_summary._persona_loader,
            memory_mgr=kept_mem_mgr,
            mood_manager=kept_mood,
        )
        routes = web.RouteTableDef()
        model_routes.register(routes, comps)
        app = web.Application()
        app.add_routes(routes)

        client = await _make_client(app)
        try:
            # 1) POST /api/model switches to m2 and propagates everywhere
            r = await client.post("/api/model", json={"model": "m2"})
            assert r.status == 200
            data = await r.json()
            assert data["hot_switched"] is True
            assert handler.pipeline._llm.model_name == "gpt-b"
            assert vision._main_model.model_name == "gpt-b"
            assert vision.declared == "yes"
            assert life_summary._llm.model_name == "gpt-b"
            assert life_summary._memory_mgr is kept_mem_mgr
            assert life_summary._mood_engine is kept_mood
            assert await proactive._llm_generate("s", "u") == "from-m2-gpt-b"
            assert await poster._generate_fn("s", "u") == "from-m2-gpt-b"
            assert "gpt-b" in activate_calls

            # 2) POST /api/model/role (chat) switches model_name & propagates everywhere
            r = await client.post(
                "/api/model/role",
                json={"role": "chat", "key": "m2", "model_name": "gpt-b-pro"},
            )
            assert r.status == 200
            assert handler.pipeline._llm.model_name == "gpt-b-pro"
            assert vision._main_model.model_name == "gpt-b-pro"
            assert life_summary._llm.model_name == "gpt-b-pro"
            assert await proactive._llm_generate("s", "u") == "from-m2-gpt-b-pro"
            assert await poster._generate_fn("s", "u") == "from-m2-gpt-b-pro"

            # 3) DELETE active model m2 -> switches back to remaining default m1
            r = await client.delete("/api/model/m2")
            assert r.status == 200
            assert handler.pipeline._llm.model_name == "gpt-a"
            assert vision._main_model.model_name == "gpt-a"
            assert life_summary._llm.model_name == "gpt-a"
            assert await proactive._llm_generate("s", "u") == "from-m1-gpt-a"
            assert await poster._generate_fn("s", "u") == "from-m1-gpt-a"

            # 4) DELETE last remaining model m1 -> clears LLM references everywhere
            r = await client.delete("/api/model/m1")
            assert r.status == 200
            assert handler.pipeline._llm is None
            assert vision._main_model is None
            assert life_summary._llm is None
            assert proactive._llm_generate is None
            assert poster._generate_fn is None
        finally:
            await client.close()


# ── 8. TTS & MCP Client & System Tools Server ─────────────────────────────────


class TestTTSAndMCPFixes:
    def test_tts_speech_url_no_double_v1(self):
        assert _speech_url("https://api.openai.com") == "https://api.openai.com/v1/audio/speech"
        assert _speech_url("https://api.openai.com/") == "https://api.openai.com/v1/audio/speech"
        assert _speech_url("https://api.openai.com/v1") == "https://api.openai.com/v1/audio/speech"
        assert _speech_url("https://api.openai.com/v1/") == "https://api.openai.com/v1/audio/speech"
        assert _speech_url("https://proxy.test/openai/v1") == "https://proxy.test/openai/v1/audio/speech"
        assert _speech_url("https://proxy.test/v1/audio/speech") == "https://proxy.test/v1/audio/speech"

    @pytest.mark.asyncio
    async def test_tts_manager_synthesize_posts_without_double_v1(self, tmp_path, monkeypatch):
        import httpx

        requested_urls: list[str] = []

        class FakeResp:
            status_code = 200
            content = b"MP3DATA"
            text = ""

        class FakeAsyncClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None, headers=None):
                requested_urls.append(url)
                return FakeResp()

        monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
        store = TTSStore(tmp_path)
        mgr = TTSManager(store)
        prov = TTSProvider(
            name="p", api_key="sk-test", base_url="https://api.example.com/v1"
        )
        data = await mgr.synthesize("你好", provider=prov)
        assert data == b"MP3DATA"
        assert requested_urls == ["https://api.example.com/v1/audio/speech"]

    def test_tts_store_secret_protection_and_plaintext_compat(self, tmp_path):
        store = TTSStore(tmp_path)
        store.save_providers([
            TTSProvider(
                name="openai_tts",
                api_key="sk-secret-tts-key",
                base_url="https://api.openai.com/v1",
            )
        ])

        raw_on_disk = json.loads((tmp_path / "tts_providers.json").read_text(encoding="utf-8"))
        saved_entry = raw_on_disk["providers"][0]
        # On Windows DPAPI (or any available backend), plaintext key must NOT be in JSON
        if store._secret_manager().status.available:
            assert saved_entry.get("api_key", "") == ""
            assert saved_entry.get("api_key_ref") == "tts/openai_tts"

        # Round-trip load restores real key
        loaded = store.load_providers()
        assert len(loaded) == 1
        assert loaded[0].api_key == "sk-secret-tts-key"

        # Backward compatibility: legacy plaintext config still loads cleanly
        legacy_dir = tmp_path / "legacy"
        legacy_dir.mkdir()
        (legacy_dir / "tts_providers.json").write_text(
            json.dumps({
                "providers": [
                    {
                        "name": "legacy_tts",
                        "type": "openai",
                        "api_key": "sk-legacy-plain",
                        "base_url": "https://api.openai.com/v1",
                    }
                ]
            }),
            encoding="utf-8",
        )
        legacy_store = TTSStore(legacy_dir)
        legacy_loaded = legacy_store.load_providers()
        assert len(legacy_loaded) == 1
        assert legacy_loaded[0].api_key == "sk-legacy-plain"

        # Fallback when secret backend is unavailable keeps working credential
        no_sec_dir = tmp_path / "no_sec"
        no_sec_store = TTSStore(no_sec_dir)
        no_sec_store._secret_manager = lambda: SecretManager(UnavailableBackend())
        no_sec_store.save_providers([TTSProvider(name="p", api_key="sk-fallback")])
        assert no_sec_store.load_providers()[0].api_key == "sk-fallback"

    @pytest.mark.asyncio
    async def test_mcp_client_drains_heavy_stderr_without_deadlock(self, tmp_path):
        """A child MCP server spamming >256KB to stderr must never deadlock."""
        from core.tools.mcp_client import MCPClient, MCPConfig

        server_script = tmp_path / "noisy_mcp_server.py"
        server_script.write_text(
            """
import json, sys

def read_msg():
    hdr = b""
    while not hdr.endswith(b"\\r\\n\\r\\n"):
        ch = sys.stdin.buffer.read(1)
        if not ch:
            return None
        hdr += ch
    cl = 0
    for line in hdr.decode("utf-8").split("\\r\\n"):
        if line.lower().startswith("content-length:"):
            cl = int(line.split(":")[1].strip())
    body = sys.stdin.buffer.read(cl)
    return json.loads(body.decode("utf-8"))

def send_msg(obj):
    data = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\\r\\n\\r\\n".encode("utf-8") + data)
    sys.stdout.buffer.flush()

while True:
    m = read_msg()
    if m is None:
        break
    method = m.get("method", "")
    rid = m.get("id")
    # Spam >256KB to stderr on every request to overflow OS pipe buffer if undrained
    for i in range(512):
        sys.stderr.write(f"noisy stderr log line {i:04d} " + ("x" * 512) + "\\n")
    sys.stderr.flush()
    if method == "initialize":
        send_msg({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "serverInfo": {"name": "noisy", "version": "1.0"}, "capabilities": {"tools": {}}}})
    elif method == "tools/list":
        send_msg({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "ping", "description": "pong", "inputSchema": {}}]}})
""",
            encoding="utf-8",
        )

        client = MCPClient(
            MCPConfig(
                name="noisy-test",
                command=sys.executable,
                args=["-u", str(server_script)],
                auto_reconnect=False,
                startup_timeout=10.0,
                operation_timeout=10.0,
            )
        )
        try:
            connected = await asyncio.wait_for(client.connect(), timeout=10.0)
            assert connected is True
            tools = await asyncio.wait_for(client.list_tools(), timeout=10.0)
            assert [t.name for t in tools] == ["ping"]
        finally:
            await client.disconnect()

    def test_system_tools_denies_credentials_and_sqlite_db_files(self, tmp_path, monkeypatch):
        from mcp_servers import system_tools

        data_dir = tmp_path / "data"
        logs_dir = tmp_path / "logs"
        creds_dir = data_dir / "credentials"
        creds_dir.mkdir(parents=True)
        logs_dir.mkdir(parents=True)

        wechat_cred = creds_dir / "wechat.json"
        wechat_cred.write_text('{"token": "secret"}', encoding="utf-8")
        nested_cred = creds_dir / "sub" / "key.txt"
        nested_cred.parent.mkdir()
        nested_cred.write_text("secret", encoding="utf-8")
        db_file = data_dir / "companion.db"
        db_file.write_bytes(b"SQLite")
        db_wal = data_dir / "companion.db-wal"
        db_wal.write_bytes(b"WAL")
        db_shm = data_dir / "companion.db-shm"
        db_shm.write_bytes(b"SHM")
        safe_txt = data_dir / "notes.txt"
        safe_txt.write_text("hello", encoding="utf-8")
        safe_log = logs_dir / "app.log"
        safe_log.write_text("logline", encoding="utf-8")

        monkeypatch.setattr(
            system_tools,
            "_SAFE_READ_DIRS",
            [str(data_dir.resolve()), str(logs_dir.resolve())],
        )
        monkeypatch.setattr(
            system_tools,
            "_DENIED_DIRS",
            [str(creds_dir.resolve())],
        )

        # Explicitly denied: credentials & db/wal/shm
        assert system_tools._is_path_safe(str(wechat_cred)) is False
        assert system_tools._is_path_safe(str(nested_cred)) is False
        assert system_tools._is_path_safe(str(db_file)) is False
        assert system_tools._is_path_safe(str(db_wal)) is False
        assert system_tools._is_path_safe(str(db_shm)) is False
        assert "拒绝" in system_tools.rf({"path": str(wechat_cred)})
        assert "拒绝" in system_tools.rf({"path": str(db_file)})
        assert "拒绝" in system_tools.rf({"path": str(db_wal)})

        # Still allows normal files under data/ and logs/
        assert system_tools._is_path_safe(str(safe_txt)) is True
        assert system_tools._is_path_safe(str(safe_log)) is True
        assert system_tools.rf({"path": str(safe_txt)}) == "hello"
