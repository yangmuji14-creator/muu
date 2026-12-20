"""Phase 2 core architecture decoupling tests.

Covers:
1. Zero adapters -> webui layer inversions (AST scan).
2. Zero top-level circular imports across the 4 fixed pairs.
3. AppComponents typed fields & refresh_active_llm unified hot-swap bus (incl. None & _UNSET).
4. Unified SQLite connections via core.storage.db.get_connection / get_db across 4 modules.
5. Re-export shims (webui.tts -> core.multimodal.tts, core.provider_models -> core.llm.provider_models).
6. Extracted adapters/segmenter.py, adapters/wechat_auth.py, adapters/cli_runner.py, and DebounceManager compat.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _collect_imports(file_path: Path, *, top_level_only: bool = False) -> set[str]:
    """Parse a Python file with AST and return all imported module targets."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    nodes = tree.body if top_level_only else list(ast.walk(tree))
    imported: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                imported.add("." * node.level + mod)
            elif mod:
                imported.add(mod)
            for alias in node.names:
                if mod:
                    imported.add(f"{mod}.{alias.name}")
    return imported


# ============================================================================
# 1. Layer boundary: zero adapters -> webui imports
# ============================================================================

class TestLayerBoundaries:
    def test_zero_adapters_to_webui_imports(self):
        adapters_dir = ROOT / "adapters"
        violations: list[tuple[str, str]] = []
        for py_file in sorted(adapters_dir.rglob("*.py")):
            for target in _collect_imports(py_file, top_level_only=False):
                if target == "webui" or target.startswith("webui."):
                    violations.append((str(py_file.relative_to(ROOT)), target))
        assert violations == [], f"Layer inversion adapters -> webui found: {violations}"

    def test_setup_wizard_uses_core_llm_provider_models(self):
        imports = _collect_imports(ROOT / "setup_wizard.py", top_level_only=False)
        assert "core.llm.provider_models" in imports
        assert "core.provider_models" not in imports


# ============================================================================
# 2. Circular dependency elimination (4 fixed pairs)
# ============================================================================

class TestCircularDependencyElimination:
    def test_affection_schema_does_not_import_storage(self):
        schema_imports = _collect_imports(ROOT / "core/social/affection/schema.py")
        assert not any("storage" in imp for imp in schema_imports), schema_imports

    def test_chat_commands_init_and_handler_no_top_level_cycle(self):
        init_top = _collect_imports(ROOT / "core/chat/commands/__init__.py", top_level_only=True)
        handler_top = _collect_imports(ROOT / "core/chat/commands/handler.py", top_level_only=True)

        assert not any("handler" in imp for imp in init_top), init_top
        assert "core.chat.commands" not in handler_top, handler_top

        # Backward-compat runtime exports still work
        from core.chat.commands import COMMANDS, Colors, CommandHandler
        from core.chat.commands.handler import CommandHandler as DirectHandler

        assert CommandHandler is DirectHandler
        assert Colors is not None
        assert COMMANDS is not None

    def test_pipeline_and_tool_handler_no_cycle(self):
        tool_imports = _collect_imports(ROOT / "core/chat/tool_handler.py", top_level_only=False)
        assert not any(
            imp == "core.chat.pipeline" or imp.startswith("core.chat.pipeline.")
            for imp in tool_imports
        ), tool_imports

    def test_debounce_and_core_app_no_cycle_and_backward_compat(self):
        debounce_imports = _collect_imports(ROOT / "adapters/debounce.py", top_level_only=False)
        app_top_imports = _collect_imports(ROOT / "core/app.py", top_level_only=True)

        assert not any(
            imp == "core.app" or imp.startswith("core.app.")
            for imp in debounce_imports
        ), debounce_imports
        assert not any(
            imp == "adapters.debounce" or imp.startswith("adapters.debounce.")
            for imp in app_top_imports
        ), app_top_imports

        from adapters.debounce import DebounceManager

        fake_pipeline = object()
        fake_manager = object()
        fake_app = object()

        # New 3-arg signature
        dm_new = DebounceManager(2.0, fake_pipeline, fake_manager)
        assert dm_new.manager is fake_manager
        assert not hasattr(dm_new, "app")

        # Legacy 4-arg positional signature
        dm_pos = DebounceManager(2.0, fake_pipeline, fake_app, fake_manager)
        assert dm_pos.manager is fake_manager
        assert not hasattr(dm_pos, "app")

        # Legacy keyword signature (app=None)
        dm_kw = DebounceManager(timeout=2.0, pipeline=fake_pipeline, app=None, manager=fake_manager)
        assert dm_kw.manager is fake_manager
        assert not hasattr(dm_kw, "app")


# ============================================================================
# 3. AppComponents typed fields & refresh_active_llm hot-swap bus
# ============================================================================

class TestAppComponentsHotSwap:
    def test_app_components_declares_explicit_optional_fields(self):
        from core.app import AppComponents

        field_names = {f.name for f in dataclasses.fields(AppComponents)}
        for expected in (
            "pipeline",
            "sticker_service",
            "debounce_manager",
            "moments_poster",
            "scope_registry",
        ):
            assert expected in field_names

    async def test_refresh_active_llm_propagates_to_all_subsystems_and_none(self):
        from core.app import AppComponents

        class FakeLLM:
            def __init__(self, name: str, multimodal: str = "yes"):
                self.model_name = name
                self.multimodal_declared = multimodal

            async def chat(self, messages, system_prompt="", max_tokens=200, temperature=0.95):
                return SimpleNamespace(content=f"{self.model_name}:{messages[0]['content']}")

        llm1 = FakeLLM("model-v1", multimodal="yes")
        llm2 = FakeLLM("model-v2", multimodal="no")

        class FakePipeline:
            def __init__(self):
                self._llm = None
                self._enricher = SimpleNamespace(_llm=None)
                self._dialogue_thinker = SimpleNamespace(_llm=None)
                self._persona_checker = SimpleNamespace(_llm=None)
                self.set_llm_calls = []

            def set_llm(self, llm):
                self.set_llm_calls.append(llm)
                self._llm = llm
                self._enricher._llm = llm
                self._dialogue_thinker._llm = llm
                self._persona_checker._llm = llm

        class FakeVision:
            def __init__(self):
                self._main_model = None
                self._multimodal_declared = "auto"

            def update_main_model(self, model, multimodal_declared=None):
                self._main_model = model
                if multimodal_declared is not None:
                    self._multimodal_declared = multimodal_declared

        class FakeMemoryMgr:
            def __init__(self):
                self.llm = None

            def set_llm(self, llm):
                self.llm = llm

        class FakeEmotionAnalyzer:
            def __init__(self):
                self.llm = None

            def set_llm(self, llm):
                self.llm = llm

        existing_mem = object()
        existing_mood = object()

        class FakeLifeSummary:
            def __init__(self):
                self._memory_mgr = existing_mem
                self._mood_engine = existing_mood
                self.diary_calls = []

            def configure_diary_generation(self, *, llm, persona_loader, memory_mgr, mood_engine):
                self.diary_calls.append((llm, persona_loader, memory_mgr, mood_engine))

        class FakeProactive:
            def __init__(self):
                self.gen = None

            def set_llm_generator(self, fn):
                self.gen = fn

        class FakeAdapter:
            def __init__(self):
                self._main_model = None

        class FakeAdapterManager:
            def __init__(self, adapters):
                self._list = adapters

            def list_adapters(self):
                return list(self._list)

        class FakeRegistry:
            def __init__(self, current=None):
                self._current = current
                self.available_models = ["default"] if current is not None else []

            def get(self):
                if self._current is None:
                    raise KeyError("no default model")
                return self._current

        pipeline = FakePipeline()
        vision = FakeVision()
        mem = FakeMemoryMgr()
        emo = FakeEmotionAnalyzer()
        life = FakeLifeSummary()
        proactive = FakeProactive()
        poster = SimpleNamespace(_generate_fn=None)
        adapter1 = FakeAdapter()
        adapter2 = FakeAdapter()
        registry = FakeRegistry(llm1)
        persona_loader = object()

        app = AppComponents(
            registry=registry,
            memory_mgr=mem,
            persona_loader=persona_loader,
            conversation_store=None,
            personality_engine=None,
            chat_history=None,
            llm_emotion_analyzer=emo,
            mood_manager=object(),
            proactive=proactive,
            open_loop=None,
            identity=None,
            life_summary=life,
            unified_storage=None,
            handler=SimpleNamespace(pipeline=pipeline),
            advanced_config={},
            vision_manager=vision,
            pipeline=pipeline,
            moments_poster=poster,
            adapter_manager=FakeAdapterManager([adapter1, adapter2]),
        )

        # 1. Default _UNSET resolves from registry.get()
        resolved = app.refresh_active_llm()
        assert resolved is llm1
        assert pipeline._llm is llm1
        assert pipeline._enricher._llm is llm1
        assert pipeline._dialogue_thinker._llm is llm1
        assert pipeline._persona_checker._llm is llm1
        assert emo.llm is llm1
        assert mem.llm is llm1
        assert vision._main_model is llm1
        assert vision._multimodal_declared == "yes"
        assert life.diary_calls[-1] == (llm1, persona_loader, existing_mem, existing_mood)
        assert callable(proactive.gen)
        assert await proactive.gen("sys", "hello") == "model-v1:hello"
        assert callable(poster._generate_fn)
        assert await poster._generate_fn("sys", "post") == "model-v1:post"
        assert adapter1._main_model is llm1
        assert adapter2._main_model is llm1

        # 2. Explicit swap to llm2
        resolved2 = app.refresh_active_llm(llm2)
        assert resolved2 is llm2
        assert vision._main_model is llm2
        assert vision._multimodal_declared == "no"
        assert adapter1._main_model is llm2

        # 3. Explicit clear to None
        cleared = app.refresh_active_llm(None)
        assert cleared is None
        assert pipeline._llm is None
        assert emo.llm is None
        assert mem.llm is None
        assert vision._main_model is None
        assert life.diary_calls[-1] == (None, persona_loader, existing_mem, existing_mood)
        assert proactive.gen is None
        assert poster._generate_fn is None
        assert adapter1._main_model is None
        assert adapter2._main_model is None

        # 4. Empty/KeyError registry resolves to None safely
        registry._current = None
        registry.available_models = ["stale_key"]
        assert app.refresh_active_llm() is None

    def test_chat_handler_activate_default_model_delegates_to_app_refresh(self):
        from core.chat.handler import ChatHandler

        handler = object.__new__(ChatHandler)
        mock_app = MagicMock()
        sentinel_llm = object()
        mock_app.refresh_active_llm.return_value = sentinel_llm
        handler._app = mock_app

        result = handler.activate_default_model()
        assert result is sentinel_llm
        mock_app.refresh_active_llm.assert_called_once_with()

    def test_component_builder_uses_data_dir_for_default_root(self):
        from core.app import ComponentBuilder
        from core.config import DATA_DIR, ROOT

        builder = ComponentBuilder(ROOT, {})
        assert Path(builder._data_dir) == DATA_DIR


# ============================================================================
# 4. Unified SQLite connections
# ============================================================================

class TestUnifiedSQLiteConnections:
    def test_four_modules_share_unified_connection_and_honor_db_path(self, tmp_path):
        from core.emotion.mood import MoodEngine
        from core.personality.engine import PersonalityEngine
        from core.social.affection.storage import UnifiedAffectionStorage
        from core.social.relationship.events import RelationshipEvent, RelationshipEventStorage
        from core.storage.db import close_db, get_connection, get_db_path

        dir_a = tmp_path / "dir_a"
        dir_b = tmp_path / "dir_b"

        try:
            aff_a = UnifiedAffectionStorage(dir_a)
            rel_a = RelationshipEventStorage(dir_a)
            mood_a = MoodEngine(dir_a)
            pers_a = PersonalityEngine(dir_a)

            expected_conn_a = get_connection(get_db_path(dir_a))
            assert aff_a._conn is expected_conn_a
            assert rel_a._conn is expected_conn_a
            assert mood_a._conn is expected_conn_a
            assert pers_a._conn is expected_conn_a

            # Distinct db_path gets a distinct connection
            mood_b = MoodEngine(dir_b)
            expected_conn_b = get_connection(get_db_path(dir_b))
            assert mood_b._conn is expected_conn_b
            assert mood_b._conn is not expected_conn_a

            # CRUD works across all 4 modules on shared companion.db
            aff_a.update("u1", "positive", 2)
            assert aff_a.get_level("u1") > 50.0

            rel_a.save(RelationshipEvent(id="ev1", user_id="u1", event_type="memory", title="test"))
            assert len(rel_a.load_by_user("u1")) == 1

            mood_a.reset("u1")
            assert mood_a.get_mood("u1").mood.value == "neutral"

            pers_a.update_from_llm("u1", personality_shift={"trust": "up"})
            assert pers_a.get_state("u1").total_interactions == 1

            # Closing one engine does not break subsequent operations on sibling engine
            mood_a.close()
            assert pers_a.get_state("u1").total_interactions == 1
            assert aff_a.get_level("u1") > 50.0
        finally:
            close_db()


# ============================================================================
# 5. Shims & extracted modules
# ============================================================================

class TestShimsAndExtractedModules:
    def test_tts_shim_reexports_canonical_symbols(self):
        import core.multimodal.tts as canonical
        import webui.tts as shim

        for sym in (
            "TTSManager",
            "TTSProvider",
            "TTSStore",
            "_speech_url",
            "parse_voice_markers",
            "strip_voice_markers",
            "tts_secret_ref",
        ):
            assert getattr(shim, sym) is getattr(canonical, sym), sym

        assert canonical._speech_url("https://api.example.com/v1") == "https://api.example.com/v1/audio/speech"

    def test_provider_models_shim_reexports_canonical_symbols(self):
        import core.llm.provider_models as canonical
        import core.provider_models as shim

        for sym in (
            "PROVIDER_APIS",
            "get_provider_config",
            "get_fallback_models",
            "fetch_models",
            "fetch_or_fallback",
        ):
            assert getattr(shim, sym) is getattr(canonical, sym), sym

        assert "deepseek-chat" in canonical.get_fallback_models("deepseek")

    async def test_message_segmenter_split_and_send(self):
        from adapters.segmenter import MessageSegmenter

        text = "第一句话！第二句话？第三句话。第四句话！第五句话？第六句话。第七句话！"
        bounded = MessageSegmenter.split_bounded(text, max_segments=6)
        assert 1 <= len(bounded) <= 6

        by_len = MessageSegmenter.split_by_length("这是一段比较长的测试回复内容，需要按长度切分成多个小段落来发送。", max_length=12)
        assert len(by_len) >= 2

        sent: list[str] = []

        async def _send(seg: str) -> None:
            sent.append(seg)

        await MessageSegmenter.send_segments(["a", "b", "c"], _send, fixed_delay=0.0)
        assert sent == ["a", "b", "c"]

    def test_wechat_auth_extracted_and_reexported(self):
        import adapters.wechat as wechat
        import adapters.wechat_auth as auth

        assert wechat.SessionExpiredError is auth.SessionExpiredError
        assert wechat._validate_account_id is auth.validate_account_id
        assert wechat._extract_raw_wechat_id is auth.extract_raw_wechat_id
        assert auth.validate_account_id("default") == "default"
        assert auth.validate_account_id("work_1") == "work_1"
        with pytest.raises(ValueError):
            auth.validate_account_id("../bad")
        assert auth.extract_raw_wechat_id("wechat::acc1::wxid_123") == "wxid_123"
        assert auth.extract_raw_wechat_id("wechat_wxid_old") == "wxid_old"

    def test_core_app_run_with_adapters_delegates_to_cli_runner(self):
        import adapters.cli_runner as cli_runner
        import core.app as app_mod

        assert inspect.iscoroutinefunction(cli_runner.run_with_adapters)
        src = inspect.getsource(app_mod.run_with_adapters)
        assert "adapters.cli_runner" in src
