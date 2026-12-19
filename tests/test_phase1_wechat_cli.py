"""Phase 1 regression tests: WeChat adapter, debounce, routes, app, handler, main."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import signal
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from adapters.base import AdapterConfig, AdapterMessage, BaseAdapter
from adapters.debounce import DebounceManager
from adapters.manager import AdapterManager
from adapters.wechat import (
    WeChatAdapter,
    _acquire_signal_suppression,
    _release_signal_suppression,
    _safe_attachment_path,
    _sanitize_attachment_component,
)
from core.app import ComponentBuilder, make_message_handler, run_with_adapters
from core.chat.handler import ChatHandler
from core.chat.scope_registry import ScopeExecutionRegistry
from core.memory.life_summary import LifeSummaryEngine
from core.multimodal.vision import VisionManager
from core.proactive import ProactiveMessenger
from webui.routes import wechat as wechat_route_mod
from webui.stores import settings_store as ss
from webui.stores import wechat_accounts as wa
from webui.server import _make_app


# ============================================================================
# Helpers
# ============================================================================

class _RecordingAdapter(BaseAdapter):
    def __init__(self, platform: str = "wechat", account_id: str = "default"):
        super().__init__(AdapterConfig(platform=platform, enabled=True, account_id=account_id))
        self.sent: list[tuple[str, str]] = []
        self.stopped = False
        self._main_model = None

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.stopped = True

    async def send(self, user_id: str, content: str, **kwargs) -> bool:
        self.sent.append((user_id, content))
        return True

    async def reply(self, message: AdapterMessage, content: str, **kwargs) -> bool:
        return await self.send(message.user_id, content, **kwargs)


class _DummyLLM:
    def __init__(self, model_name: str = "test-model", reply: str = "ok", multimodal_declared: str = "no"):
        self.model_name = model_name
        self.reply = reply
        self.multimodal_declared = multimodal_declared
        self.calls: list[dict] = []

    async def chat(self, messages, system_prompt="", max_tokens=200, temperature=0.95):
        self.calls.append({
            "messages": messages,
            "system_prompt": system_prompt,
            "max_tokens": max_tokens,
            "temperature": temperature,
        })
        return SimpleNamespace(content=self.reply)


# ============================================================================
# 1. Multi-account WeChat debounce (adapters/debounce.py)
# ============================================================================

class TestMultiAccountDebounce:
    async def test_flush_routes_to_matching_wechat_account(self):
        manager = AdapterManager()
        acc1 = _RecordingAdapter("wechat", "acc1")
        acc2 = _RecordingAdapter("wechat", "acc2")
        manager.register(acc1, account_id="acc1")
        manager.register(acc2, account_id="acc2")

        class FakePipeline:
            async def process(self, user_id, content, persona_id, scope_id=None):
                return f"reply:{content}", 50

        debounce = DebounceManager(timeout=10.0, pipeline=FakePipeline(), app=None, manager=manager)
        await debounce.add_message("wechat", "wechat::acc1::wxid_a", "你好1", persona_id="p1")
        await debounce.add_message("wechat", "wechat::acc2::wxid_b", "你好2", persona_id="p2")

        await debounce.flush_all()

        assert acc1.sent == [("wechat::acc1::wxid_a", "reply:你好1")]
        assert acc2.sent == [("wechat::acc2::wxid_b", "reply:你好2")]

    async def test_flush_legacy_user_id_falls_back_to_single_adapter(self):
        manager = AdapterManager()
        only = _RecordingAdapter("wechat", "default")
        manager.register(only, account_id="default")

        class FakePipeline:
            async def process(self, user_id, content, persona_id):
                return f"hi:{content}", 50

        debounce = DebounceManager(timeout=10.0, pipeline=FakePipeline(), app=None, manager=manager)
        await debounce.add_message("wechat", "legacy_wxid", "ping", persona_id="p1")
        await debounce.flush_all()

        assert only.sent == [("legacy_wxid", "hi:ping")]


# ============================================================================
# 2. WeChat adapter 4 core bugs (adapters/wechat.py)
# ============================================================================

class TestWeChatAdapterFixes:
    async def test_voice_message_sends_handler_reply_back(self, tmp_path, monkeypatch):
        monkeypatch.setattr("adapters.wechat.DATA_DIR", tmp_path)
        adapter = WeChatAdapter(account_id="acc1")

        replied: list[str] = []

        class FakeVoiceMsg:
            from_user = "wxid_voice"
            message_id = "msg_voice_1"
            context_token = "ctx_1"

            def save(self, path: str) -> None:
                Path(path).write_bytes(b"ID3fake-mp3")

            def reply_text(self, text: str) -> None:
                replied.append(text)

        seen_messages: list[AdapterMessage] = []

        async def handler(msg: AdapterMessage) -> str:
            seen_messages.append(msg)
            return "收到你的语音啦~"

        adapter.set_handler(handler)
        await adapter._on_voice_message(FakeVoiceMsg())

        assert len(seen_messages) == 1
        assert seen_messages[0].metadata["is_voice"] is True
        assert replied == ["收到你的语音啦~"]

    async def test_voice_message_falls_back_to_send_when_no_reply_text(self, tmp_path, monkeypatch):
        monkeypatch.setattr("adapters.wechat.DATA_DIR", tmp_path)
        adapter = WeChatAdapter(account_id="acc1")
        send_mock = AsyncMock(return_value=True)
        adapter.send = send_mock

        class FakeVoiceMsgNoReplyText:
            from_user = "wxid_voice2"
            message_id = "msg_voice_2"
            context_token = "ctx_2"

            def save(self, path: str) -> None:
                Path(path).write_bytes(b"audio")

        async def handler(_msg: AdapterMessage) -> str:
            return "收到语音~"

        adapter.set_handler(handler)
        await adapter._on_voice_message(FakeVoiceMsgNoReplyText())

        send_mock.assert_awaited_once_with(
            "wechat::acc1::wxid_voice2",
            "收到语音~",
            context_token="ctx_2",
        )

    async def test_image_message_single_routing_no_duplicate_vision_call(self, tmp_path, monkeypatch):
        monkeypatch.setattr("adapters.wechat.DATA_DIR", tmp_path)
        adapter = WeChatAdapter(account_id="acc1")
        adapter._image_text_wait = 0.05

        assert not hasattr(adapter, "_call_vision")

        replied: list[str] = []

        class FakeImgMsg:
            from_user = "wxid_img"
            message_id = "img_1"
            context_token = "ctx_img"

            def save(self, path: str) -> None:
                Path(path).write_bytes(b"\xff\xd8\xff\xe0fakejpg")

            def reply_text(self, text: str) -> None:
                replied.append(text)

        handler_calls: list[AdapterMessage] = []
        done_event = asyncio.Event()

        async def handler(msg: AdapterMessage) -> str:
            handler_calls.append(msg)
            done_event.set()
            return "好看的小猫！"

        adapter.set_handler(handler)
        await adapter._on_image_message(FakeImgMsg())

        # Follow-up text within wait window should merge into the single handler call
        text_msg = SimpleNamespace(
            from_user="wxid_img",
            message_id="txt_1",
            text="看我家猫",
            context_token="ctx_txt",
            reply_text=lambda t: replied.append(t),
            reply_typing=lambda: None,
        )
        await adapter._on_inbound_message(text_msg)

        await asyncio.wait_for(done_event.wait(), timeout=2.0)
        # Allow _send_segmented to complete
        await asyncio.sleep(0.05)

        assert len(handler_calls) == 1
        meta = handler_calls[0].metadata
        assert meta["is_image"] is True
        assert meta["image_text"] == "看我家猫"
        assert "_vision_result" not in meta
        assert Path(meta["image_path"]).exists()
        assert replied == ["好看的小猫！"]

    def test_signal_suppression_refcount_prevents_multi_account_race(self):
        original = signal.signal
        try:
            _acquire_signal_suppression()
            patched_fn = signal.signal
            assert patched_fn is not original

            # Second account starts while first is running
            _acquire_signal_suppression()
            assert signal.signal is patched_fn

            # First account stops — signal.signal must stay suppressed
            _release_signal_suppression()
            assert signal.signal is patched_fn

            # Second account stops — real original signal.signal must be restored
            _release_signal_suppression()
            assert signal.signal is original
        finally:
            signal.signal = original

    def test_signal_suppression_concurrent_threads_restore_original(self):
        original = signal.signal
        t1_acquired = threading.Event()
        t2_acquired = threading.Event()
        t1_released = threading.Event()

        def worker1():
            _acquire_signal_suppression()
            t1_acquired.set()
            t2_acquired.wait(timeout=2.0)
            _release_signal_suppression()
            t1_released.set()

        def worker2():
            t1_acquired.wait(timeout=2.0)
            _acquire_signal_suppression()
            t2_acquired.set()
            t1_released.wait(timeout=2.0)
            _release_signal_suppression()

        th1 = threading.Thread(target=worker1)
        th2 = threading.Thread(target=worker2)
        th1.start()
        th2.start()
        th1.join(timeout=5.0)
        th2.join(timeout=5.0)

        try:
            assert signal.signal is original
        finally:
            signal.signal = original

    async def test_attachment_filenames_are_sanitized(self, tmp_path, monkeypatch):
        monkeypatch.setattr("adapters.wechat.DATA_DIR", tmp_path)

        sanitized = _sanitize_attachment_component("../../evil:dir*name?<|>\x00")
        assert "/" not in sanitized
        assert "\\" not in sanitized
        assert ".." not in sanitized
        for ch in '<>:"|?*':
            assert ch not in sanitized

        base = tmp_path / "attachments" / "wechat"
        base.mkdir(parents=True, exist_ok=True)
        path = Path(_safe_attachment_path(base, "../../etc/passwd", "..\\..\\a:b*c?", ".jpg"))
        assert path.resolve().is_relative_to(base.resolve())
        assert path.parent.resolve() == base.resolve()

        # Verify through actual _on_voice_message and _on_image_message
        adapter = WeChatAdapter(account_id="acc1")
        adapter._image_text_wait = 0.0
        saved_paths: list[Path] = []

        class MaliciousMsg:
            from_user = "../../evil/user:1*"
            message_id = "..\\..\\msg|id?"
            context_token = ""

            def save(self, p: str) -> None:
                saved_paths.append(Path(p))
                Path(p).write_bytes(b"data")

            def reply_text(self, _text: str) -> None:
                pass

        await adapter._on_voice_message(MaliciousMsg())
        await adapter._on_image_message(MaliciousMsg())
        await asyncio.sleep(0.05)

        assert len(saved_paths) == 2
        voice_dir = (tmp_path / "attachments" / "wechat" / "voices").resolve()
        img_dir = (tmp_path / "attachments" / "wechat").resolve()
        assert saved_paths[0].resolve().is_relative_to(voice_dir)
        assert saved_paths[1].resolve().is_relative_to(img_dir)


# ============================================================================
# 3. WeChat WebUI routes (webui/routes/wechat.py)
# ============================================================================

class TestWeChatRoutes:
    @pytest.fixture()
    def wechat_env(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "settings.json"
        creds_dir = tmp_path / "credentials"
        creds_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(ss, "SETTINGS_PATH", settings_path)
        monkeypatch.setattr(wa, "WECHAT_CREDS_DIR", creds_dir)
        # Keep DATA_DIR/AVATAR_DIR isolated
        monkeypatch.setattr("webui.server.DATA_DIR", tmp_path)
        monkeypatch.setattr("webui.server.AVATAR_DIR", tmp_path / "avatars")

        settings_path.write_text(
            json.dumps({
                "advanced": {
                    "adapters": {
                        "wechat": {
                            "accounts": [
                                {"id": "acc1", "enabled": True, "auto_start": True, "persona_id": "p1"},
                            ]
                        }
                    }
                }
            }),
            encoding="utf-8",
        )

        llm = _DummyLLM(model_name="gpt-main")
        registry = SimpleNamespace(
            available_models=["main"],
            get=lambda name=None: llm,
        )
        adapter_manager = AdapterManager()
        app_components = SimpleNamespace(
            registry=registry,
            adapter_manager=adapter_manager,
            advanced_config={},
            persona_loader=None,
            conversation_store=None,
            handler=SimpleNamespace(pipeline=SimpleNamespace()),
        )
        return SimpleNamespace(
            settings_path=settings_path,
            creds_dir=creds_dir,
            llm=llm,
            adapter_manager=adapter_manager,
            app_components=app_components,
        )

    async def test_logout_unregisters_adapter_and_cleans_sync_file(self, wechat_env):
        creds_file = wechat_env.creds_dir / "wechat_acc1.json"
        sync_file = wechat_env.creds_dir / "wechat_acc1.json.sync"
        creds_file.write_text('{"token":"x"}', encoding="utf-8")
        sync_file.write_text("cursor-123", encoding="utf-8")

        adapter = _RecordingAdapter("wechat", "acc1")
        wechat_env.adapter_manager.register(adapter, account_id="acc1")

        aio_app = _make_app(wechat_env.app_components)
        async with TestClient(TestServer(aio_app)) as client:
            resp = await client.post("/api/wechat/logout/acc1")
            assert resp.status == 200
            assert adapter.stopped is True
            assert wechat_env.adapter_manager.get("wechat", "acc1") is None
            assert not creds_file.exists()
            assert not sync_file.exists()

            accounts_resp = await client.get("/api/wechat/accounts")
            assert accounts_resp.status == 200
            accounts = await accounts_resp.json()
            assert accounts[0]["adapter_running"] is False
            assert accounts[0]["has_credentials"] is False

    async def test_delete_account_cleans_sync_file_and_unregisters(self, wechat_env):
        creds_file = wechat_env.creds_dir / "wechat_acc1.json"
        sync_file = wechat_env.creds_dir / "wechat_acc1.json.sync"
        creds_file.write_text('{"token":"x"}', encoding="utf-8")
        sync_file.write_text("cursor-999", encoding="utf-8")

        adapter = _RecordingAdapter("wechat", "acc1")
        wechat_env.adapter_manager.register(adapter, account_id="acc1")

        aio_app = _make_app(wechat_env.app_components)
        async with TestClient(TestServer(aio_app)) as client:
            resp = await client.delete("/api/wechat/accounts/acc1")
            assert resp.status == 200
            assert adapter.stopped is True
            assert wechat_env.adapter_manager.get("wechat", "acc1") is None
            assert not creds_file.exists()
            assert not sync_file.exists()

    async def test_qr_login_injects_main_model_into_wechat_adapter(self, wechat_env, monkeypatch):
        created_adapters: list[dict] = []

        class FakeWeChatAdapter(_RecordingAdapter):
            def __init__(self, config=None, account_id="default", main_model=None):
                super().__init__("wechat", account_id)
                self._main_model = main_model
                self.on_session_expired = None
                self.started = False
                created_adapters.append({
                    "account_id": account_id,
                    "main_model": main_model,
                    "instance": self,
                })

            async def start(self) -> None:
                self.started = True

        fake_sdk = types.ModuleType("weixin_ilink")

        def fake_login(*, save_to, on_qrcode, on_status_change):
            on_qrcode("https://example.test/qr")
            on_status_change("confirmed")
            Path(save_to).write_text('{"token":"ok"}', encoding="utf-8")
            return {"token": "ok"}

        fake_sdk.login = fake_login
        monkeypatch.setitem(sys.modules, "weixin_ilink", fake_sdk)
        monkeypatch.setattr("adapters.wechat.WeChatAdapter", FakeWeChatAdapter)

        aio_app = _make_app(wechat_env.app_components)
        async with TestClient(TestServer(aio_app)) as client:
            resp = await client.get("/api/wechat/login/acc1/qrcode")
            body = await resp.text()
            assert resp.status == 200
            assert '"ok": true' in body

        assert len(created_adapters) == 1
        assert created_adapters[0]["account_id"] == "acc1"
        assert created_adapters[0]["main_model"] is wechat_env.llm
        assert created_adapters[0]["instance"].started is True


# ============================================================================
# 4. core/app.py fixes
# ============================================================================

class TestCoreAppFixes:
    def test_build_proactive_passes_chat_history(self, tmp_path):
        builder = ComponentBuilder(tmp_path, {})
        fake_history = object()
        proactive = builder.build_proactive(
            persona_loader=object(),
            memory_mgr=object(),
            unified_storage=object(),
            mood_manager=object(),
            open_loop=object(),
            chat_history=fake_history,
        )
        assert isinstance(proactive, ProactiveMessenger)
        assert proactive._chat_history is fake_history

    async def test_make_message_handler_image_routing_respects_image_mode_and_scope(self, tmp_path, monkeypatch):
        monkeypatch.setattr("core.config.DATA_DIR", tmp_path)
        img_dir = tmp_path / "attachments" / "wechat"
        img_dir.mkdir(parents=True, exist_ok=True)
        img_file = img_dir / "pic.jpg"
        img_file.write_bytes(b"jpg")

        pipeline_calls: list[dict] = []

        class FakePipeline:
            async def process(
                self,
                user_id,
                content,
                persona_id,
                scope_id=None,
                image=None,
                image_desc=None,
                image_path=None,
                attach_image=False,
            ):
                pipeline_calls.append({
                    "user_id": user_id,
                    "content": content,
                    "persona_id": persona_id,
                    "scope_id": scope_id,
                    "image": image,
                    "image_desc": image_desc,
                    "image_path": image_path,
                    "attach_image": attach_image,
                })
                return "人设回复", 60

        vision_calls: list[tuple[str, str]] = []

        class FakeVisionManager:
            def __init__(self, *, main_is_multimodal: bool, image_mode: str):
                self.main_is_multimodal = main_is_multimodal
                self.image_mode = image_mode

            async def process(self, path, prompt):
                vision_calls.append((path, prompt))
                return "[图片描述] 一只橘猫"

            @staticmethod
            def single_line_description(text: str) -> str:
                return VisionManager.single_line_description(text)

        scope_registry = ScopeExecutionRegistry()
        fake_store = SimpleNamespace(
            find=lambda *a, **k: SimpleNamespace(conversation_id="conv_1", persona_id="p1"),
            create=lambda **k: SimpleNamespace(conversation_id="conv_1", persona_id="p1"),
            update_persona=lambda *a, **k: None,
        )
        msg = AdapterMessage(
            user_id="wechat::acc1::wxid_1",
            content=f"/img {img_file}",
            platform="wechat",
            metadata={"is_image": True, "image_path": str(img_file), "image_text": "你看"},
        )

        # Case A: auto + multimodal main model -> direct attach_image=True, ZERO vision_manager.process calls
        app = SimpleNamespace(
            advanced_config={},
            persona_loader=None,
            conversation_store=fake_store,
            vision_manager=FakeVisionManager(main_is_multimodal=True, image_mode="auto"),
            scope_registry=scope_registry,
            chat_history=None,
        )
        handler = make_message_handler(app, FakePipeline(), debounce=SimpleNamespace(add_message=AsyncMock()))
        reply = await handler(msg)
        assert reply == "人设回复"
        assert len(vision_calls) == 0
        assert len(pipeline_calls) == 1
        assert pipeline_calls[-1]["attach_image"] is True
        assert pipeline_calls[-1]["image_path"] == str(img_file)
        assert pipeline_calls[-1]["image"] == "/attachments/wechat/pic.jpg"

        # Case B: image_mode="vision" even with multimodal main model -> calls vision_manager.process ONCE
        app.vision_manager = FakeVisionManager(main_is_multimodal=True, image_mode="vision")
        reply = await handler(msg)
        assert reply == "人设回复"
        assert len(vision_calls) == 1
        assert pipeline_calls[-1]["attach_image"] is False
        assert pipeline_calls[-1]["image_desc"] == "一只橘猫"

        # Case C: image_mode="direct" even with text-only main model -> attach_image=True, no vision_manager.process
        app.vision_manager = FakeVisionManager(main_is_multimodal=False, image_mode="direct")
        reply = await handler(msg)
        assert reply == "人设回复"
        assert len(vision_calls) == 1  # unchanged!
        assert pipeline_calls[-1]["attach_image"] is True

    async def test_make_message_handler_serializes_same_scope_via_registry(self, tmp_path, monkeypatch):
        monkeypatch.setattr("core.config.DATA_DIR", tmp_path)
        img_file = tmp_path / "attachments" / "wechat" / "a.jpg"
        img_file.parent.mkdir(parents=True, exist_ok=True)
        img_file.write_bytes(b"jpg")

        active = 0
        max_concurrent = 0

        class SlowPipeline:
            async def process(self, user_id, content, persona_id, **kwargs):
                nonlocal active, max_concurrent
                active += 1
                max_concurrent = max(max_concurrent, active)
                await asyncio.sleep(0.05)
                active -= 1
                return "ok", 50

        app = SimpleNamespace(
            advanced_config={},
            persona_loader=None,
            conversation_store=SimpleNamespace(
                find=lambda *a, **k: SimpleNamespace(conversation_id="c1", persona_id="p1"),
                create=lambda **k: SimpleNamespace(conversation_id="c1", persona_id="p1"),
                update_persona=lambda *a, **k: None,
            ),
            vision_manager=SimpleNamespace(
                main_is_multimodal=True,
                image_mode="auto",
                single_line_description=VisionManager.single_line_description,
            ),
            scope_registry=ScopeExecutionRegistry(),
            chat_history=None,
        )
        handler = make_message_handler(app, SlowPipeline(), debounce=SimpleNamespace(add_message=AsyncMock()))
        msg = AdapterMessage(
            user_id="wechat::acc1::wxid_1",
            content="/img a.jpg",
            platform="wechat",
            metadata={"is_image": True, "image_path": str(img_file), "image_text": ""},
        )
        await asyncio.gather(handler(msg), handler(msg))
        assert max_concurrent == 1

    async def test_run_with_adapters_handles_missing_model_debounce_spinner_and_shutdown(self, monkeypatch):
        processed: list[str] = []
        shutdown_called = False
        mcp_disconnected = False
        spinner_tasks: list[asyncio.Task] = []

        class FakePipeline:
            async def process(self, user_id, text, persona_id, on_token=None, scope_id=None):
                processed.append(text)
                if text == "boom":
                    raise RuntimeError("boom")
                return f"ok:{text}", 55

            async def shutdown(self):
                nonlocal shutdown_called
                shutdown_called = True

        class FakeMCP:
            tools_count = 0

            async def load_and_connect(self, _dir):
                return 0

            async def disconnect_all(self):
                nonlocal mcp_disconnected
                mcp_disconnected = True

        # Drive fake CLI inputs: two messages separated by a short None (should NOT flush early),
        # then wait past debounce_seconds (0.15s) to flush merged, then /quit.
        inputs = iter(["第一句", None, "第二句", None, None, "/quit"])

        class FakeCLIAdapter(BaseAdapter):
            def __init__(self, config=None, account_id="default"):
                super().__init__(AdapterConfig(platform="cli", account_id=account_id))
                self.timeouts: list[float] = []

            async def start(self) -> None:
                pass

            async def stop(self) -> None:
                pass

            async def send(self, user_id: str, content: str, **kwargs) -> bool:
                return True

            async def reply(self, message: AdapterMessage, content: str, **kwargs) -> bool:
                return True

            async def get_input(self, timeout: float = 1.0) -> str | None:
                self.timeouts.append(timeout)
                assert timeout > 0
                try:
                    val = next(inputs)
                except StopIteration:
                    return "/quit"
                if val is None:
                    # First None is shorter than debounce (0.04s < 0.15s),
                    # subsequent Nones advance time past 0.15s.
                    await asyncio.sleep(0.08)
                return val

        async def tracked_spinner(stop_event: asyncio.Event, _name: str):
            spinner_tasks.append(asyncio.current_task())
            try:
                while not stop_event.is_set():
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                raise

        monkeypatch.setattr("adapters.cli.CLIAdapter", FakeCLIAdapter)
        monkeypatch.setattr("core.chat.display.spinner_task", tracked_spinner)

        # Registry with no configured model (get() returns None)
        app = SimpleNamespace(
            registry=SimpleNamespace(available_models=[], get=lambda: None),
            advanced_config={"debounce_seconds": 0.15},
            handler=SimpleNamespace(pipeline=FakePipeline(), current_persona_id="p1"),
            persona_loader=SimpleNamespace(get=lambda _pid: SimpleNamespace(name="测试")),
            unified_storage=SimpleNamespace(get_level=lambda *a, **k: 50),
            mcp_manager=FakeMCP(),
            adapter_manager=None,
        )

        await run_with_adapters(app, [])

        assert processed == ["第一句\n第二句"]
        assert shutdown_called is True
        assert mcp_disconnected is True
        assert all(t.done() for t in spinner_tasks)

    async def test_run_with_adapters_cancels_and_awaits_spinner_on_error(self, monkeypatch):
        spinner_cancelled = False
        shutdown_called = False
        mcp_disconnected = False

        class FailingPipeline:
            async def process(self, *args, **kwargs):
                await asyncio.sleep(0.02)
                raise RuntimeError("pipeline boom")

            async def shutdown(self):
                nonlocal shutdown_called
                shutdown_called = True

        class FakeMCP:
            tools_count = 0

            async def load_and_connect(self, _dir):
                return 0

            async def disconnect_all(self):
                nonlocal mcp_disconnected
                mcp_disconnected = True

        class FakeCLIAdapter(BaseAdapter):
            def __init__(self, config=None, account_id="default"):
                super().__init__(AdapterConfig(platform="cli", account_id=account_id))
                self._sent = False

            async def start(self) -> None:
                pass

            async def stop(self) -> None:
                pass

            async def send(self, user_id: str, content: str, **kwargs) -> bool:
                return True

            async def reply(self, message: AdapterMessage, content: str, **kwargs) -> bool:
                return True

            async def get_input(self, timeout: float = 1.0) -> str | None:
                assert timeout > 0
                if not self._sent:
                    self._sent = True
                    return "hi"
                return "/quit"

        async def tracked_spinner(stop_event: asyncio.Event, _name: str):
            nonlocal spinner_cancelled
            try:
                while True:
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                spinner_cancelled = True
                raise

        monkeypatch.setattr("adapters.cli.CLIAdapter", FakeCLIAdapter)
        monkeypatch.setattr("core.chat.display.spinner_task", tracked_spinner)

        # Registry whose get() raises ValueError (no models configured)
        def _raise_no_model():
            raise ValueError("Model 'None' not found")

        app = SimpleNamespace(
            registry=SimpleNamespace(available_models=[], get=_raise_no_model),
            advanced_config={"debounce_seconds": 0},
            handler=SimpleNamespace(pipeline=FailingPipeline(), current_persona_id="p1"),
            persona_loader=SimpleNamespace(get=lambda _pid: SimpleNamespace(name="测试")),
            unified_storage=SimpleNamespace(get_level=lambda *a, **k: 50),
            mcp_manager=FakeMCP(),
            adapter_manager=None,
        )

        with pytest.raises(RuntimeError, match="pipeline boom"):
            await run_with_adapters(app, [])

        assert spinner_cancelled is True
        assert shutdown_called is True
        assert mcp_disconnected is True


# ============================================================================
# 5. core/chat/handler.py fixes
# ============================================================================

class TestChatHandlerFixes:
    def _make_handler(self, tmp_path, llm=None, config=None):
        available = ["m1"] if llm is not None else []

        class FakeRegistry:
            def __init__(self, model):
                self._model = model
                self.available_models = ["m1"] if model is not None else []

            def get(self, _name=None):
                if self._model is None:
                    raise ValueError("No models configured")
                return self._model

        registry = FakeRegistry(llm)
        memory_mgr = SimpleNamespace(data_dir=tmp_path)
        persona_loader = SimpleNamespace(get=lambda _pid: SimpleNamespace(name="慕"))
        mood_manager = SimpleNamespace(get_mood=lambda _uid: None)
        chat_history = SimpleNamespace(add_message=lambda *a, **k: None)
        life_summary = LifeSummaryEngine(tmp_path)
        life_summary.configure_diary_generation(
            llm=llm,
            persona_loader=persona_loader,
            memory_mgr=memory_mgr,
            mood_engine=mood_manager,
        )
        proactive = ProactiveMessenger(
            persona_loader, memory_mgr, SimpleNamespace(get_level=lambda *a, **k: 50),
            mood_engine=mood_manager,
        )
        vision_manager = VisionManager(main_model=llm)

        handler = ChatHandler(
            registry=registry,
            memory_mgr=memory_mgr,
            persona_loader=persona_loader,
            personality_engine=None,
            chat_history=chat_history,
            llm_emotion_analyzer=None,
            proactive=proactive,
            mood_manager=mood_manager,
            config=config if config is not None else {},
            life_summary=life_summary,
            affection_storage=SimpleNamespace(get_level=lambda *a, **k: 50),
            vision_manager=vision_manager,
        )
        return handler, registry, life_summary, proactive, vision_manager

    async def test_activate_default_model_preserves_diary_deps_and_updates_poster_and_adapters(self, tmp_path):
        llm1 = _DummyLLM("model-1", reply="from-1")
        llm2 = _DummyLLM("model-2", reply="from-2", multimodal_declared="yes")
        handler, registry, life_summary, proactive, vision_manager = self._make_handler(tmp_path, llm=llm1)

        adapter_manager = AdapterManager()
        wx_adapter = _RecordingAdapter("wechat", "acc1")
        wx_adapter._main_model = llm1
        adapter_manager.register(wx_adapter, account_id="acc1")

        moments_poster = SimpleNamespace(_generate_fn=None)
        handler._app = SimpleNamespace(
            moments_poster=moments_poster,
            adapter_manager=adapter_manager,
        )

        # Switch to llm2
        registry._model = llm2
        activated = handler.activate_default_model()

        assert activated is llm2
        assert handler.pipeline._llm is llm2
        assert vision_manager._main_model is llm2
        assert life_summary._llm is llm2
        assert life_summary._memory_mgr is handler.memory_mgr
        assert life_summary._mood_engine is handler._mood_manager
        assert wx_adapter._main_model is llm2
        assert moments_poster._generate_fn is not None
        assert await moments_poster._generate_fn("sys", "usr") == "from-2"
        assert proactive._llm_generate is not None
        assert await proactive._llm_generate("sys", "usr") == "from-2"

    def test_activate_default_model_handles_all_models_deleted_gracefully(self, tmp_path):
        llm1 = _DummyLLM("model-1")
        handler, registry, life_summary, proactive, vision_manager = self._make_handler(tmp_path, llm=llm1)

        adapter_manager = AdapterManager()
        wx_adapter = _RecordingAdapter("wechat", "acc1")
        wx_adapter._main_model = llm1
        adapter_manager.register(wx_adapter, account_id="acc1")
        moments_poster = SimpleNamespace(_generate_fn=lambda *a, **k: "old")
        handler._app = SimpleNamespace(
            moments_poster=moments_poster,
            adapter_manager=adapter_manager,
        )

        # Delete all models
        registry._model = None
        registry.available_models = []

        activated = handler.activate_default_model()
        assert activated is None
        assert handler.pipeline._llm is None
        assert vision_manager._main_model is None
        assert life_summary._llm is None
        assert life_summary._memory_mgr is handler.memory_mgr
        assert life_summary._mood_engine is handler._mood_manager
        assert proactive._llm_generate is None
        assert moments_poster._generate_fn is None
        assert wx_adapter._main_model is None

    async def test_process_and_respond_cancels_and_awaits_spinner_on_exception(self, tmp_path, monkeypatch):
        handler, *_ = self._make_handler(tmp_path, llm=_DummyLLM())
        spinner_cancelled = False

        async def fake_spinner(stop_event: asyncio.Event, _name: str):
            nonlocal spinner_cancelled
            try:
                while True:
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                spinner_cancelled = True
                raise

        async def failing_process(*args, **kwargs):
            await asyncio.sleep(0.02)
            raise RuntimeError("llm failed")

        monkeypatch.setattr("core.chat.display.spinner_task", fake_spinner)
        handler.pipeline.process = failing_process

        with pytest.raises(RuntimeError, match="llm failed"):
            await handler._process_and_respond(
                "local_user", "hello", "慕", SimpleNamespace(end_level=50), [""],
            )
        assert spinner_cancelled is True

    @pytest.mark.parametrize("debounce_value", [0, -2])
    async def test_handler_run_handles_non_positive_debounce_safely(self, tmp_path, monkeypatch, debounce_value):
        handler, *_ = self._make_handler(
            tmp_path, llm=_DummyLLM(), config={"debounce_seconds": debounce_value},
        )
        processed: list[str] = []

        async def fake_process(user_id, text, persona_id, on_token=None, **kwargs):
            processed.append(text)
            return "回复", 50

        handler.pipeline.process = fake_process

        lines = iter(["你好", "/quit"])

        def fake_input(_prompt=""):
            try:
                return next(lines)
            except StopIteration:
                raise EOFError

        monkeypatch.setattr("builtins.input", fake_input)

        await asyncio.wait_for(handler.run(), timeout=3.0)
        assert processed == ["你好"]


# ============================================================================
# 6. main.py import-time side effect
# ============================================================================

class TestMainImportNoVenvReexec:
    def test_importing_main_does_not_reexec_even_without_cyber_no_venv(self, monkeypatch):
        main_path = Path(__file__).resolve().parent.parent / "main.py"
        monkeypatch.delenv("CYBER_NO_VENV", raising=False)
        # Simulate running outside a virtualenv
        monkeypatch.setattr(sys, "prefix", sys.base_prefix)

        exec_called = False

        def fail_run(*args, **kwargs):
            nonlocal exec_called
            exec_called = True
            raise AssertionError("subprocess.run must not be called on import main")

        def fail_execv(*args, **kwargs):
            nonlocal exec_called
            exec_called = True
            raise AssertionError("os.execv must not be called on import main")

        import subprocess
        import os

        monkeypatch.setattr(subprocess, "run", fail_run)
        monkeypatch.setattr(os, "execv", fail_execv)

        spec = importlib.util.spec_from_file_location("_test_imported_main", main_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        assert exec_called is False
        assert callable(mod._ensure_venv)
        assert callable(mod.main)
