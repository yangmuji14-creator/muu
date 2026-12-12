"""Phase 1 regression tests for core engine fixes.

Covers:
1. core/llm/base.py (cold-start env, retry kwargs preservation, empty choices guard, stream_events retries)
2. core/storage/{db,backup}.py + 6 SQLite repos (connection leak fixes, thread-local affection storage,
   nested SAVEPOINT transactions, close_all_connections, backup busy_timeout/lock errors/extra files)
3. core/memory/{manager,life_summary}.py (async subject forwarding, loguru formatting,
   configure_diary_generation _UNSET sentinel, no premature periodic save in generate_diary)
4. core/chat/{pipeline,tool_handler,scope_registry}.py (event_bus memory_user_id, summarization guard
   & exact-count consume, slash-command persistence & error rollback, no ANSI print, on_event forwarding,
   text-fallback tool syntax buffering/stripping + streamed follow-up, asyncio.shield on dedup waiter)
5. core/dialogue/topic_tracker.py, core/emotion/llm_analyzer.py, core/proactive.py,
   core/config.py, core/multimodal/vision.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import threading
import types
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from loguru import logger

import core.llm.base as llm_base_mod
from core.chat.pipeline import ChatPipeline, ERROR_REPLY_MARK
from core.chat.scope_registry import ScopeExecutionRegistry
from core.chat.tool_handler import call_llm_with_tools
from core.config import load_advanced
from core.dialogue.topic_tracker import TopicTracker
from core.emotion.analyzer import EmotionType
from core.emotion.llm_analyzer import LLMEmotionAnalyzer
from core.llm.base import BaseLLM, LLMResponse, LLMStreamEvent
from core.memory.chat_history import ChatHistoryStorage
from core.memory.life_summary import LifeSummaryEngine, LifeSummaryStorage
from core.memory.manager import MemoryManager
from core.memory.storage import MemoryStorage
from core.memory.vector_store import VectorStore
from core.multimodal.vision import VisionManager
from core.persona.loader import Persona
from core.personality.engine import PersonalityEngine
from core.proactive import ProactiveMessenger
from core.social.affection.storage import UnifiedAffectionStorage
from core.social.relationship.events import RelationshipEventStorage
from core.storage import backup as backup_mod
from core.storage import db as db_mod


# =========================================================================== #
# 1. core/llm/base.py
# =========================================================================== #


class _DummyLLM(BaseLLM):
    def _build_model_id(self) -> str:
        return f"dummy/{self.model_name}"


def _make_llm(**overrides) -> _DummyLLM:
    cfg = {
        "model_name": "m1",
        "api_key": "sk-test",
        "base_url": "https://example.invalid/v1",
        "max_tokens": 512,
        "temperature": 0.9,
        "max_retries": 2,
    }
    cfg.update(overrides)
    return _DummyLLM(**cfg)


def _make_resp(content: str = "ok"):
    msg = types.SimpleNamespace(content=content, tool_calls=None)
    choice = types.SimpleNamespace(message=msg, finish_reason="stop")
    usage = types.SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3)
    return types.SimpleNamespace(choices=[choice], usage=usage)


def _make_chunk(content=None, no_choices=False, usage=None):
    if no_choices:
        return types.SimpleNamespace(choices=[], usage=usage)
    delta = types.SimpleNamespace(content=content, reasoning_content=None, tool_calls=None)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)], usage=usage)


async def _aiter(items):
    for item in items:
        yield item


class TestLLMBaseFixes:
    def test_local_model_cost_map_env_set(self) -> None:
        assert os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP") == "True"

    async def test_chat_retry_preserves_caller_kwargs(self, monkeypatch) -> None:
        seen: list[dict] = []

        async def fake_sleep(_):
            return None

        async def fake_acompletion(**kwargs):
            seen.append(dict(kwargs))
            if len(seen) == 1:
                raise RuntimeError("429 rate limit")
            return _make_resp("ok")

        monkeypatch.setattr(llm_base_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(llm_base_mod.litellm, "acompletion", fake_acompletion)

        llm = _make_llm(max_retries=2, max_tokens=512, temperature=0.9)
        res = await llm.chat(
            [{"role": "user", "content": "hi"}],
            max_tokens=77,
            temperature=0.15,
            timeout=15,
        )
        assert res.content == "ok"
        assert len(seen) == 2
        # Both attempts must retain caller overrides, never falling back to defaults.
        for call in seen:
            assert call["max_tokens"] == 77
            assert call["temperature"] == 0.15
            assert call["timeout"] == 15

    async def test_chat_stream_retry_preserves_kwargs_and_guards_empty_choices(self, monkeypatch) -> None:
        seen: list[dict] = []

        async def fake_sleep(_):
            return None

        async def fake_acompletion(**kwargs):
            seen.append(dict(kwargs))
            if len(seen) == 1:
                raise RuntimeError("connection timeout")
            return _aiter([
                _make_chunk("你"),
                _make_chunk(no_choices=True, usage=types.SimpleNamespace(total_tokens=5)),
                _make_chunk("好"),
            ])

        monkeypatch.setattr(llm_base_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(llm_base_mod.litellm, "acompletion", fake_acompletion)

        llm = _make_llm(max_retries=2)
        tokens = [
            tok async for tok in llm.chat_stream(
                [{"role": "user", "content": "hi"}],
                max_tokens=88,
                temperature=0.25,
                timeout=20,
            )
        ]
        assert tokens == ["你", "好"]
        assert len(seen) == 2
        for call in seen:
            assert call["max_tokens"] == 88
            assert call["temperature"] == 0.25
            assert call["timeout"] == 20

    async def test_chat_stream_events_retries_transient_errors(self, monkeypatch) -> None:
        slept: list[float] = []
        seen: list[dict] = []

        async def fake_sleep(delay):
            slept.append(delay)

        async def fake_acompletion(**kwargs):
            seen.append(dict(kwargs))
            if len(seen) == 1:
                raise RuntimeError("HTTP 429 rate limit")
            if len(seen) == 2:
                raise RuntimeError("HTTP 503 server error")
            return _aiter([_make_chunk("recovered")])

        monkeypatch.setattr(llm_base_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(llm_base_mod.litellm, "acompletion", fake_acompletion)

        llm = _make_llm(max_retries=2)
        events = [
            ev async for ev in llm.chat_stream_events(
                [{"role": "user", "content": "hi"}],
                max_tokens=99,
            )
        ]
        assert [ev.content for ev in events if ev.kind == "content"] == ["recovered"]
        assert len(seen) == 3
        assert len(slept) == 2
        assert slept[0] >= 1.0
        assert slept[1] >= 2.0
        for call in seen:
            assert call["max_tokens"] == 99
            assert call["stream_options"] == {"include_usage": True}


# =========================================================================== #
# 2. SQLite Storage, Backup & 6 Repos
# =========================================================================== #


class TestSQLiteStorageFixes:
    def test_init_db_closes_temporary_connections_in_all_five_repos(self, tmp_path, monkeypatch) -> None:
        opened: list[sqlite3.Connection] = []
        real_open = db_mod.open_db

        def spy_open(path):
            conn = real_open(path)
            opened.append(conn)
            return conn

        monkeypatch.setattr(db_mod, "open_db", spy_open)

        repos = [
            MemoryStorage(tmp_path / "m"),
            VectorStore(tmp_path / "v" / "companion.db"),
            LifeSummaryStorage(tmp_path / "l"),
            PersonalityEngine(tmp_path / "p"),
            RelationshipEventStorage(tmp_path / "r"),
        ]
        try:
            # First connection for each repo is created inside _init_db() and must be closed.
            closed_count = sum(1 for c in opened if getattr(c, "_closed", False))
            assert closed_count >= 5
        finally:
            for repo in repos:
                if hasattr(repo, "close"):
                    repo.close()
            db_mod.close_all_connections()

    def test_affection_storage_thread_local_cross_thread_access(self, tmp_path) -> None:
        store = UnifiedAffectionStorage(tmp_path)
        errors: list[Exception] = []
        results: list[float] = []

        def worker(idx: int):
            try:
                lvl = store.update(f"user_{idx}", "positive", "high", persona_id="p1")
                results.append(lvl)
                assert store.get_level(f"user_{idx}", "p1") == pytest.approx(lvl)
            except Exception as exc:
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        try:
            assert errors == []
            assert len(results) == 4
            for i in range(4):
                assert store.get_level(f"user_{i}", "p1") > 50.0
        finally:
            store.close()

    def test_get_db_nested_savepoint_outer_rollback_reverts_inner(self, tmp_path) -> None:
        db_path = tmp_path / "nested.db"
        with db_mod.get_db(db_path) as conn:
            conn.execute("CREATE TABLE items (v TEXT)")

        with pytest.raises(RuntimeError, match="outer boom"):
            with db_mod.get_db(db_path) as outer:
                outer.execute("INSERT INTO items VALUES ('outer')")
                with db_mod.get_db(db_path) as inner:
                    inner.execute("INSERT INTO items VALUES ('inner')")
                raise RuntimeError("outer boom")

        with db_mod.get_db(db_path) as check:
            rows = [r[0] for r in check.execute("SELECT v FROM items").fetchall()]
        assert rows == []
        db_mod.close_all_connections()

    def test_get_db_nested_savepoint_inner_rollback_preserves_outer(self, tmp_path) -> None:
        db_path = tmp_path / "nested2.db"
        with db_mod.get_db(db_path) as conn:
            conn.execute("CREATE TABLE items (v TEXT)")

        with db_mod.get_db(db_path) as outer:
            outer.execute("INSERT INTO items VALUES ('keep_me')")
            try:
                with db_mod.get_db(db_path) as inner:
                    inner.execute("INSERT INTO items VALUES ('discard_me')")
                    raise ValueError("inner fail")
            except ValueError:
                pass

        with db_mod.get_db(db_path) as check:
            rows = [r[0] for r in check.execute("SELECT v FROM items").fetchall()]
        assert rows == ["keep_me"]
        db_mod.close_all_connections()

    def test_close_all_connections_closes_and_reopens_cleanly(self, tmp_path) -> None:
        db_path = tmp_path / "reg.db"
        c1 = db_mod.get_connection(db_path)
        c2 = db_mod.open_db(tmp_path / "direct.db")
        closed = db_mod.close_all_connections()
        assert closed >= 2
        assert getattr(c1, "_closed", False) is True
        assert getattr(c2, "_closed", False) is True
        # Subsequent get_connection reopens cleanly.
        c3 = db_mod.get_connection(db_path)
        assert c3 is not c1
        assert c3.execute("SELECT 1").fetchone()[0] == 1
        db_mod.close_all_connections()


class TestBackupFixes:
    def test_snapshot_database_sets_busy_timeout_and_connect_timeout(self, tmp_path, monkeypatch) -> None:
        src = tmp_path / "src.db"
        dst = tmp_path / "dst.db"
        c = sqlite3.connect(src)
        c.execute("CREATE TABLE t (x INT)")
        c.commit()
        c.close()

        connect_calls: list[dict] = []
        pragmas: list[str] = []
        real_connect = sqlite3.connect

        class _ProxyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                pragmas.append(sql)
                return self._inner.execute(sql, *args, **kwargs)

            def backup(self, target):
                return self._inner.backup(target._inner)

            def close(self):
                return self._inner.close()

        def spy_connect(path, *args, **kwargs):
            connect_calls.append({"path": path, "kwargs": dict(kwargs)})
            return _ProxyConn(real_connect(path, *args, **kwargs))

        monkeypatch.setattr(backup_mod.sqlite3, "connect", spy_connect)
        backup_mod._snapshot_database(src, dst)
        assert all(call["kwargs"].get("timeout") == 15.0 for call in connect_calls)
        assert any("busy_timeout=15000" in p for p in pragmas)

    def test_backup_raises_on_lock_error_and_removes_partial_zip(self, tmp_path, monkeypatch) -> None:
        data = tmp_path / "data"
        config = tmp_path / "config"
        data.mkdir()
        config.mkdir()
        c = sqlite3.connect(data / "companion.db")
        c.execute("CREATE TABLE t (x INT)")
        c.commit()
        c.close()

        def locked_snapshot(src, dst):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(backup_mod, "_snapshot_database", locked_snapshot)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            backup_mod.create_backup(data, config)
        # Must NOT leave a partial/incomplete zip behind.
        assert list((data / "backups").glob("*.zip")) == []

    def test_backup_includes_attachments_moments_and_tts_providers(self, tmp_path) -> None:
        data = tmp_path / "data"
        config = tmp_path / "config"
        (data / "attachments" / "img").mkdir(parents=True)
        config.mkdir()
        (data / "attachments" / "img" / "photo.png").write_bytes(b"png")
        (data / "moments.json").write_text('{"items": []}', encoding="utf-8")
        (config / "tts_providers.json").write_text('{"providers": []}', encoding="utf-8")

        archive_path = backup_mod.create_backup(data, config)
        manifest = backup_mod.inspect_backup(archive_path)
        assert "data/attachments/img/photo.png" in manifest["included"]
        assert "data/moments.json" in manifest["included"]
        assert "config/tts_providers.json" in manifest["included"]
        with zipfile.ZipFile(archive_path) as zf:
            names = set(zf.namelist())
            assert "data/attachments/img/photo.png" in names
            assert "data/moments.json" in names
            assert "config/tts_providers.json" in names


# =========================================================================== #
# 3. Memory & Life Summary
# =========================================================================== #


class TestMemoryAndLifeSummaryFixes:
    async def test_async_add_memory_forwards_subject(self, tmp_path) -> None:
        mgr = MemoryManager(tmp_path)
        try:
            mem = await mgr.add_memory("u1", "我最喜欢下雨天喝热茶", level=3, subject="self")
            assert mem is not None
            assert mem.subject == "self"
            loaded = mgr.get_memory("u1", mem.id)
            assert loaded is not None
            assert loaded.subject == "self"
        finally:
            mgr._storage.close()

    def test_rank_from_vector_store_loguru_formatting(self, tmp_path) -> None:
        class _FakeEmbedder:
            available = True

            def embed(self, text):
                return [1.0, 0.0, 0.0]

            def embed_batch(self, texts):
                return [[1.0, 0.0, 0.0] for _ in texts]

        vs = VectorStore(tmp_path / "companion.db")
        mgr = MemoryManager(tmp_path, embedder=_FakeEmbedder(), vector_store=vs)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="DEBUG")
        try:
            m1 = mgr.add_memory_sync("u1", "我喜欢喝手冲咖啡", level=4)
            m2 = mgr.add_memory_sync("u1", "我养了一只布偶猫", level=4)
            assert m1 and m2
            # Case 1: incomplete index (delete one vector)
            vs.delete("u1", m2.id)
            mgr.get_context_prompt("u1", query="咖啡")
            # Case 2: stale dimensions (store 2D vector vs 3D query)
            vs.add("u1", m1.id, m1.content, [1.0, 0.0])
            vs.add("u1", m2.id, m2.content, [1.0, 0.0])
            mgr.get_context_prompt("u1", query="咖啡")

            joined = "\n".join(messages)
            assert "%s" not in joined
            assert "%d" not in joined
            assert "u1" in joined
        finally:
            logger.remove(sink_id)
            vs.close()
            mgr._storage.close()

    def test_configure_diary_generation_preserves_unset_dependencies(self, tmp_path) -> None:
        engine = LifeSummaryEngine(tmp_path)
        mm = object()
        me = object()
        pl = object()
        llm1 = object()
        llm2 = object()

        engine.configure_diary_generation(
            llm=llm1, persona_loader=pl, memory_mgr=mm, mood_engine=me,
        )
        # Reconfiguring only llm must preserve memory_mgr, mood_engine, persona_loader.
        engine.configure_diary_generation(llm=llm2)
        assert engine._llm is llm2
        assert engine._persona_loader is pl
        assert engine._memory_mgr is mm
        assert engine._mood_engine is me

        # Explicit None still clears when intended.
        engine.configure_diary_generation(memory_mgr=None)
        assert engine._memory_mgr is None

    async def test_generate_diary_does_not_prematurely_persist_on_cancel(self, tmp_path) -> None:
        class _CancellingLLM:
            async def chat(self, *args, **kwargs):
                raise asyncio.CancelledError()

        engine = LifeSummaryEngine(tmp_path)
        engine.configure_diary_generation(llm=_CancellingLLM())

        with pytest.raises(asyncio.CancelledError):
            await engine.generate_diary("u1", "p1", 60, ["准备面试"], [])

        # Nothing should have been prematurely saved to SQLite, and cooldown must not be consumed.
        assert engine.get_latest("u1", "p1") is None
        assert engine.should_generate("u1", 60, "p1") is True


# =========================================================================== #
# 4. Pipeline, Tool Handler & Scope Registry
# =========================================================================== #


def _make_persona(name="慕"):
    return Persona(
        id="p1",
        name=name,
        personality=["温柔"],
        background="测试角色",
        speaking_style="自然",
        relationship_level=50,
    )


class _SimplePersonaLoader:
    def __init__(self, persona=None):
        self._p = persona or _make_persona()

    def get(self, persona_id):
        return self._p if persona_id == "p1" else None


class _FakeLLMForPipeline:
    def __init__(self, reply="好的呀", fail=False, delay=0.0):
        self.model_name = "fake-model"
        self.max_tokens = 512
        self._reply = reply
        self._fail = fail
        self._delay = delay
        self.calls: list[dict] = []

    async def chat(self, messages, system_prompt=None, **kwargs):
        self.calls.append({"messages": messages, "system_prompt": system_prompt, "kwargs": kwargs})
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail:
            raise RuntimeError("boom")
        return LLMResponse(content=self._reply, model=self.model_name)


class TestPipelineFixes:
    def _build_pipeline(self, tmp_path, llm, *, config=None, topic_tracker=None):
        history = ChatHistoryStorage(tmp_path)
        memory_mgr = MemoryManager(tmp_path)
        affection = UnifiedAffectionStorage(tmp_path)
        personality = PersonalityEngine(tmp_path)
        emotion = LLMEmotionAnalyzer(None)
        tracker = topic_tracker if topic_tracker is not None else TopicTracker()
        pipeline = ChatPipeline(
            llm=llm,
            memory_mgr=memory_mgr,
            persona_loader=_SimplePersonaLoader(),
            personality_engine=personality,
            chat_history=history,
            llm_emotion_analyzer=emotion,
            relationship_tracker=None,
            mood_manager=None,
            config=config or {"brain_enabled": False, "auto_extract_memory": False},
            topic_tracker=tracker,
            affection_storage=affection,
        )
        return pipeline, history, memory_mgr, affection, personality, tracker

    async def test_empty_message_uses_logger_not_ansi_print(self, tmp_path, capsys) -> None:
        pipeline, _, mm, aff, pe, _ = self._build_pipeline(tmp_path, _FakeLLMForPipeline())
        try:
            reply, _ = await pipeline.process("web::p1", "   ", "p1")
            assert reply == ""
            captured = capsys.readouterr()
            assert "\033[" not in captured.out
            assert "请输入消息" not in captured.out
        finally:
            await pipeline.shutdown()
            mm._storage.close()
            aff.close()
            pe.close()

    async def test_publish_history_changed_uses_memory_user_id(self, tmp_path, monkeypatch) -> None:
        published: list[tuple[str, str]] = []
        import core.runtime.event_bus as eb

        monkeypatch.setattr(
            eb, "publish_history_changed",
            lambda key, **kw: published.append((key, kw.get("platform", ""))),
        )
        pipeline, _, mm, aff, pe, _ = self._build_pipeline(tmp_path, _FakeLLMForPipeline("你好呀"))
        try:
            await pipeline.process("web::p1", "今天好开心", "p1")
            await pipeline.process("web::p1", "再聊一句", "p1", scope_id="scope_custom_123")
            assert published[0][0] == "web::p1"
            assert published[1][0] == "scope_custom_123"
        finally:
            await pipeline.shutdown()
            mm._storage.close()
            aff.close()
            pe.close()

    async def test_slash_command_persists_reply_and_rolls_back_on_error(self, tmp_path) -> None:
        ok_llm = _FakeLLMForPipeline("命令已完成")
        pipeline, history, mm, aff, pe, _ = self._build_pipeline(tmp_path, ok_llm)
        try:
            reply, _ = await pipeline.process("web::p1", "/status", "p1")
            assert reply == "命令已完成"
            msgs = history.get_messages("web::p1")
            assert [m["role"] for m in msgs] == ["user", "assistant"]
            assert msgs[1]["content"] == "命令已完成"

            # Now simulate LLM failure on slash command: user turn must be rolled back.
            pipeline._llm = _FakeLLMForPipeline(fail=True)
            err_reply, _ = await pipeline.process("web::p1", "/broken", "p1")
            assert err_reply and not err_reply.startswith(ERROR_REPLY_MARK)
            msgs_after = history.get_messages("web::p1")
            assert len(msgs_after) == 2  # no orphaned "/broken" user turn
        finally:
            await pipeline.shutdown()
            mm._storage.close()
            aff.close()
            pe.close()

    async def test_main_path_error_rolls_back_orphaned_user_turn(self, tmp_path) -> None:
        fail_llm = _FakeLLMForPipeline(fail=True)
        pipeline, history, mm, aff, pe, _ = self._build_pipeline(tmp_path, fail_llm)
        try:
            reply, _ = await pipeline.process("web::p1", "你好啊今天怎么样", "p1")
            assert reply and not reply.startswith(ERROR_REPLY_MARK)
            assert history.get_messages("web::p1") == []
        finally:
            await pipeline.shutdown()
            mm._storage.close()
            aff.close()
            pe.close()

    async def test_summarize_memories_inflight_guard_and_exact_count_consume(self, tmp_path, monkeypatch) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        summarize_calls = 0

        class _SlowSummarizer:
            def __init__(self, llm):
                pass

            async def summarize(self, items):
                nonlocal summarize_calls
                summarize_calls += 1
                started.set()
                await release.wait()
                return f"总结了 {len(items)} 条对话"

        import core.chat.pipeline as pipeline_mod
        monkeypatch.setattr(pipeline_mod, "MemorySummarizer", _SlowSummarizer)

        llm = _FakeLLMForPipeline("嗯嗯")
        pipeline, history, mm, aff, pe, _ = self._build_pipeline(
            tmp_path, llm,
            config={"brain_enabled": False, "auto_extract_memory": False, "summarize_threshold": 2},
        )
        try:
            # Seed 2 short memories so first turn hits threshold (3 items >= 2)
            history.add_short_memory("u_sum", "q1", "a1")
            history.add_short_memory("u_sum", "q2", "a2")
            # Turn 1 triggers background summarization on 3 items
            await pipeline.process("u_sum", "第三条消息", "p1")
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # Turn 2 arrives while summarization is still in flight -> must NOT spawn a 2nd summary,
            # and its short memory must survive after turn 1's summarization finishes!
            await pipeline.process("u_sum", "总结期间的新消息", "p1")
            assert len(history.get_short_memories("u_sum")) == 4

            release.set()
            # Wait for the background summarization task to complete before shutdown cancels tasks
            for _ in range(50):
                if "u_sum" not in pipeline._summarizing_users:
                    break
                await asyncio.sleep(0.01)
            await pipeline.shutdown()

            assert summarize_calls == 1
            remaining = history.get_short_memories("u_sum")
            assert len(remaining) == 1
            assert remaining[0]["user"] == "总结期间的新消息"
        finally:
            mm._storage.close()
            aff.close()
            pe.close()

    async def test_pipeline_scopes_topic_tracker_per_memory_user(self, tmp_path) -> None:
        tracker = TopicTracker()
        pipeline, _, mm, aff, pe, _ = self._build_pipeline(
            tmp_path, _FakeLLMForPipeline("好的"), topic_tracker=tracker,
        )
        try:
            await pipeline.process("u1", "python", "p1", scope_id="scope_A")
            await pipeline.process("u2", "bakery", "p1", scope_id="scope_B")
            assert "python" in tracker.get_current_topic("scope_A")
            assert "bakery" in tracker.get_current_topic("scope_B")
            assert "bakery" not in tracker.get_current_topic("scope_A")
            assert "python" not in tracker.get_current_topic("scope_B")
        finally:
            await pipeline.shutdown()
            mm._storage.close()
            aff.close()
            pe.close()


class TestToolHandlerFixes:
    async def test_tool_less_branch_forwards_on_event(self) -> None:
        recorded_events = []
        seen_on_event = []

        pipeline = types.SimpleNamespace(_tool_registry=None, _mcp_manager=None)

        async def fake_llm_call(messages, system_prompt, on_token=None, on_event=None, max_tokens=None):
            seen_on_event.append(on_event)
            if on_event:
                on_event("phase", {"name": "reply"})
            return "hello"

        pipeline._llm_call = fake_llm_call
        cb = lambda kind, payload: recorded_events.append((kind, payload))
        out = await call_llm_with_tools(pipeline, [], "S", on_event=cb)
        assert out == "hello"
        assert seen_on_event == [cb]
        assert recorded_events == [("phase", {"name": "reply"})]

    @pytest.mark.parametrize(
        "raw_chunks",
        [
            ["【工", "具调用：", 'clock(format="date")', "】"],
            ["```", "tool\n", '{"name":"clock","arguments":{"format":"date"}}\n', "```"],
            ["/ca", "ll ", 'clock(format="date")'],
        ],
    )
    async def test_text_fallback_tool_syntax_not_leaked_and_followup_streamed(self, raw_chunks) -> None:
        class _Tool:
            name = "clock"
            description = "time"
            parameters = {"type": "object", "properties": {}, "required": []}

            async def execute(self, **kwargs):
                return types.SimpleNamespace(output="2026-12-12", success=True)

        class _Reg:
            available = True

            def get(self, name):
                return _Tool() if name == "clock" else None

            def list_tools(self):
                return [_Tool()]

            def get_function_specs(self):
                return []

        streamed_tokens: list[str] = []
        streamed_events: list[tuple[str, dict]] = []
        call_index = 0

        pipeline = types.SimpleNamespace(_tool_registry=_Reg(), _mcp_manager=None)

        async def fake_llm_call(messages, system_prompt, on_token=None, on_event=None, max_tokens=None):
            nonlocal call_index
            call_index += 1
            if call_index == 1:
                for ch in raw_chunks:
                    if on_token:
                        on_token(ch)
                return "".join(raw_chunks)
            # Follow-up call must receive real on_token & on_event
            assert on_token is not None
            assert on_event is not None
            on_event("phase", {"name": "reply"})
            for ch in ["今天是", "12月12日"]:
                on_token(ch)
            return "今天是12月12日"

        pipeline._llm_call = fake_llm_call

        out = await call_llm_with_tools(
            pipeline,
            [{"role": "user", "content": "今天几号"}],
            "S",
            on_token=streamed_tokens.append,
            on_event=lambda k, p: streamed_events.append((k, p)),
        )
        assert out == "今天是12月12日"
        joined_tokens = "".join(streamed_tokens)
        assert "工具调用" not in joined_tokens
        assert "```tool" not in joined_tokens
        assert "/call" not in joined_tokens
        assert joined_tokens == "今天是12月12日"
        assert ("tool_start", {"name": "clock"}) in streamed_events
        assert ("tool_end", {"name": "clock", "success": True}) in streamed_events
        assert ("phase", {"name": "reply"}) in streamed_events


class TestScopeRegistryShieldFix:
    async def test_cancelling_duplicate_waiter_does_not_cancel_shared_task(self) -> None:
        registry = ScopeExecutionRegistry()
        started = asyncio.Event()
        release = asyncio.Event()
        runs = 0

        async def work():
            nonlocal runs
            runs += 1
            started.set()
            await release.wait()
            return "final-answer"

        t1 = asyncio.create_task(registry.submit("scope1", "req1", work))
        await asyncio.wait_for(started.wait(), timeout=2.0)

        t2 = asyncio.create_task(registry.submit("scope1", "req1", work))
        await asyncio.sleep(0)

        # Cancel the duplicate waiter t2; t1's underlying execution must survive!
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2

        release.set()
        assert await asyncio.wait_for(t1, timeout=2.0) == "final-answer"
        assert runs == 1


# =========================================================================== #
# 5. TopicTracker, LLMEmotionAnalyzer, Proactive, Config, Vision
# =========================================================================== #


class TestScopingProactiveConfigVisionFixes:
    def test_topic_tracker_isolated_per_scope_with_default_compat(self) -> None:
        tracker = TopicTracker()
        tracker.update("quantum")
        tracker.update("surfing", scope_id="u_surf")
        tracker.update("calculus", scope_id="u_exam")

        assert "quantum" in tracker.get_current_topic()
        assert "surfing" in tracker.get_current_topic("u_surf")
        assert "calculus" in tracker.get_current_topic("u_exam")
        assert "surfing" not in tracker.get_topic_context("u_exam")

        with tracker.scope("u_surf"):
            assert "surfing" in tracker.get_current_topic()
            assert "surfing" in tracker.get_topic_context()

        tracker.clear("u_surf")
        assert tracker.get_current_topic("u_surf") == ""
        assert "calculus" in tracker.get_current_topic("u_exam")

    async def test_emotion_analyzer_scoped_trajectories_and_degraded_cooldown(self) -> None:
        class _FailThenRecoverLLM:
            def __init__(self):
                self.calls = 0
                self.should_fail = True

            async def chat(self, *args, **kwargs):
                self.calls += 1
                if self.should_fail:
                    raise RuntimeError("llm down")
                return LLMResponse(
                    content=json.dumps({
                        "emotion": "开心",
                        "intensity": 0.9,
                        "emotion_understanding": "很开心",
                        "affection_impact": {"direction": "positive", "level": "high", "reason": "good"},
                    }, ensure_ascii=False),
                    model="fake",
                )

        llm = _FailThenRecoverLLM()
        analyzer = LLMEmotionAnalyzer(llm, degraded_cooldown=30.0)

        # 3 failures enter degraded mode
        for _ in range(3):
            await analyzer.analyze("我很难过", user_id="u_sad")
        assert analyzer._degraded is True
        assert llm.calls == 3

        # During cooldown window, LLM is skipped (falls back to keyword analysis)
        res, _ = await analyzer.analyze("我好开心呀", user_id="u_happy")
        assert llm.calls == 3
        assert res.emotion is EmotionType.HAPPY

        # Trajectories are isolated per user_id
        assert analyzer.get_trajectory("u_sad").get_dominant_emotion() is EmotionType.SAD
        assert analyzer.get_trajectory("u_happy").get_dominant_emotion() is EmotionType.HAPPY
        assert analyzer.trajectory.get_dominant_emotion() is None

        # After cooldown expires, probe runs and recovers
        llm.should_fail = False
        analyzer._degraded_until = 0.0
        res2, _ = await analyzer.analyze("太棒了", user_id="u_happy")
        assert llm.calls == 4
        assert analyzer._degraded is False
        assert res2.emotion is EmotionType.HAPPY

    def test_proactive_clamps_inverted_interval_and_supports_overnight_window(self) -> None:
        m = ProactiveMessenger(
            persona_loader=types.SimpleNamespace(get=lambda _: None),
            memory_mgr=types.SimpleNamespace(get_memories=lambda *a, **k: []),
            affection_storage=types.SimpleNamespace(get_level=lambda *a, **k: 60),
            config={
                "proactive_interval_min": 180,
                "proactive_interval_max": 30,
                "proactive_active_start": 22,
                "proactive_active_end": 6,
            },
        )
        # Inverted min/max must not raise ValueError in random.randint
        picked = m._pick_next_interval()
        assert timedelta(minutes=30) <= picked <= timedelta(minutes=180)
        # Even if mutated directly
        m._interval_min = 90
        m._interval_max = 10
        picked2 = m._pick_next_interval()
        assert timedelta(minutes=10) <= picked2 <= timedelta(minutes=90)

        # Overnight window 22:00 ~ 06:00
        assert m._is_in_active_window(datetime(2026, 1, 1, 22, 0)) is True
        assert m._is_in_active_window(datetime(2026, 1, 1, 23, 59)) is True
        assert m._is_in_active_window(datetime(2026, 1, 1, 0, 0)) is True
        assert m._is_in_active_window(datetime(2026, 1, 1, 5, 59)) is True
        assert m._is_in_active_window(datetime(2026, 1, 1, 6, 0)) is False
        assert m._is_in_active_window(datetime(2026, 1, 1, 12, 0)) is False
        assert m._is_in_active_window(datetime(2026, 1, 1, 21, 59)) is False

    def test_config_load_advanced_includes_four_keys_and_overrides(self, tmp_path, monkeypatch) -> None:
        import core.config as cfg_mod

        monkeypatch.setattr(cfg_mod, "CONFIG_DIR", tmp_path)
        defaults = load_advanced()
        assert defaults["brain_runtime_tokens"] == 300
        assert defaults["reply_token_budget"] == 600
        assert defaults["proactive_tick_seconds"] == 120
        assert defaults["proactive_quiet_minutes"] == 15

        (tmp_path / "settings.json").write_text(
            json.dumps({
                "advanced": {
                    "brain_runtime_tokens": 450,
                    "reply_token_budget": 800,
                    "proactive_tick_seconds": 60,
                    "proactive_quiet_minutes": 10,
                }
            }),
            encoding="utf-8",
        )
        loaded = load_advanced()
        assert loaded["brain_runtime_tokens"] == 450
        assert loaded["reply_token_budget"] == 800
        assert loaded["proactive_tick_seconds"] == 60
        assert loaded["proactive_quiet_minutes"] == 10

    async def test_vision_openai_uses_async_context_manager_and_syncs_multimodal(self, monkeypatch) -> None:
        lifecycle: list[str] = []

        class _FakeCompletions:
            async def create(self, **kwargs):
                lifecycle.append("create")
                msg = types.SimpleNamespace(content="一只橘猫")
                return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

        class _FakeAsyncOpenAI:
            def __init__(self, **kwargs):
                lifecycle.append("init")
                self.chat = types.SimpleNamespace(completions=_FakeCompletions())

            async def __aenter__(self):
                lifecycle.append("enter")
                return self

            async def __aexit__(self, exc_type, exc, tb):
                lifecycle.append("exit")
                return False

        fake_openai = types.ModuleType("openai")
        fake_openai.AsyncOpenAI = _FakeAsyncOpenAI
        monkeypatch.setitem(sys.modules, "openai", fake_openai)

        m1 = types.SimpleNamespace(model_name="deepseek-chat", multimodal_declared="no")
        m2 = types.SimpleNamespace(model_name="gpt-4o", multimodal_declared="yes")
        vm = VisionManager(main_model=m1, multimodal_declared="no")
        assert vm.main_is_multimodal is False

        vm.update_main_model(m2)
        assert vm.main_is_multimodal is True
        assert vm._multimodal_declared == "yes"

        desc = await vm._openai_vision_call("gpt-4o", "", "sk-test", [{"role": "user", "content": "hi"}])
        assert desc == "一只橘猫"
        assert lifecycle == ["init", "enter", "create", "exit"]
