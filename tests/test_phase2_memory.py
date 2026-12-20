"""Phase 2 tests: Memory subsystem modularization, SQLite unification,
zero circular imports, and config-gated wiring of the 4 optimization modules.
"""

from __future__ import annotations

import ast
import json
import threading
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

import core.config as config_mod
from core.memory.causal_linker import CausalLinker
from core.memory.constants import (
    MIN_SEMANTIC_SIMILARITY,
    RELATIVE_SIMILARITY_RATIO,
)
from core.memory.dynamic_gate import DynamicGateSystem
from core.memory.embedder import SentenceTransformerEmbedder
from core.memory.embedder_lite import LiteEmbedder
from core.memory.life_summary import (
    DIARY_PROMPT_SNIPPET_CHARS,
    LifeSummary,
    LifeSummaryEngine,
    LifeSummaryStorage,
    _coerce_str_list,
)
from core.memory.life_summary_models import (
    DIARY_PROMPT_SNIPPET_CHARS as MODELS_SNIPPET_CHARS,
    LifeSummary as ModelsLifeSummary,
    _coerce_str_list as models_coerce_str_list,
)
from core.memory.life_summary_storage import (
    LifeSummaryStorage as ExtractedLifeSummaryStorage,
)
from core.memory.lifecycle_manager import MemoryLifecycleManager
from core.memory.maintenance import MemoryMaintenance
from core.memory.manager import MemoryManager
from core.memory.models import Memory
from core.memory.retriever import MemoryRetriever
from core.memory.storage import MemoryStorage
from core.memory.vector_store import VectorStore
from core.storage import db as db_mod


def _unit(seed: int, dim: int = 8) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=dim).astype(np.float32)
    return (vec / np.linalg.norm(vec)).tolist()


def _vec_with_cos(base_vec: list[float], cos: float, ortho_seed: int = 77) -> list[float]:
    """Construct a unit vector with exact cosine similarity `cos` to `base_vec`."""
    a = np.array(base_vec, dtype=np.float32)
    a = a / np.linalg.norm(a)
    b = np.array(_unit(ortho_seed, len(base_vec)), dtype=np.float32)
    # Gram-Schmidt orthogonalization
    b = b - np.dot(b, a) * a
    b = b / np.linalg.norm(b)
    v = cos * a + np.sqrt(max(0.0, 1.0 - cos * cos)) * b
    return (v / np.linalg.norm(v)).tolist()


class _FixedEmbedder:
    """Deterministic fake embedder mapping substrings to fixed vectors."""

    def __init__(self, mapping: dict[str, list[float]], fallback: list[float], dim: int = 8):
        self._mapping = mapping
        self._fallback = fallback
        self.available = True
        self.dimension = dim
        self.dim = dim
        self.model_source = "fake://phase2"
        self.init_error = None

    def _vec(self, text: str) -> list[float]:
        for key, vec in self._mapping.items():
            if key in text:
                return vec
        return self._fallback

    def embed(self, text: str) -> list[float]:
        return self._vec(text)

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]


# =========================================================================== #
# 1. Zero Circular Imports Inside core/memory/
# =========================================================================== #


class TestZeroCircularImports:
    @staticmethod
    def _is_type_checking_guard(node: ast.If) -> bool:
        test = node.test
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return True
        if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
            return True
        return False

    @classmethod
    def _collect_runtime_memory_imports(cls, path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        imports: set[str] = set()

        def visit(node: ast.AST) -> None:
            if isinstance(node, ast.If) and cls._is_type_checking_guard(node):
                for stmt in node.orelse:
                    visit(stmt)
                return
            if isinstance(node, ast.ImportFrom):
                if node.level == 1 and node.module:
                    imports.add(node.module.split(".")[0])
                elif node.level == 0 and node.module and node.module.startswith("core.memory."):
                    imports.add(node.module.split(".")[2])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("core.memory."):
                        imports.add(alias.name.split(".")[2])
            for child in ast.iter_child_nodes(node):
                visit(child)

        visit(tree)
        return imports

    def test_no_circular_imports_in_core_memory_package(self) -> None:
        memory_dir = Path("core/memory")
        graph: dict[str, set[str]] = {}
        for py_file in sorted(memory_dir.glob("*.py")):
            if py_file.name == "__init__.py":
                continue
            graph[py_file.stem] = self._collect_runtime_memory_imports(py_file)

        # Standard DFS cycle detection
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {node: WHITE for node in graph}
        cycles: list[list[str]] = []

        def dfs(node: str, stack: list[str]) -> None:
            color[node] = GRAY
            stack.append(node)
            for neighbor in sorted(graph.get(node, ())):
                if neighbor not in graph:
                    continue
                if color[neighbor] == GRAY:
                    idx = stack.index(neighbor)
                    cycles.append(stack[idx:] + [neighbor])
                elif color[neighbor] == WHITE:
                    dfs(neighbor, stack)
            stack.pop()
            color[node] = BLACK

        for mod in sorted(graph):
            if color[mod] == WHITE:
                dfs(mod, [])

        assert cycles == [], f"Circular imports detected in core/memory: {cycles}"

    def test_dynamic_gate_has_zero_reference_to_manager(self) -> None:
        src = Path("core/memory/dynamic_gate.py").read_text(encoding="utf-8")
        assert ".manager" not in src
        assert "MemoryManager" not in src
        imports = self._collect_runtime_memory_imports(Path("core/memory/dynamic_gate.py"))
        assert "constants" in imports
        assert "manager" not in imports

    def test_constants_shared_between_manager_and_dynamic_gate(self) -> None:
        gate = DynamicGateSystem()
        assert gate._base_absolute == MIN_SEMANTIC_SIMILARITY == MemoryManager.MIN_SEMANTIC_SIMILARITY
        assert gate._base_relative == RELATIVE_SIMILARITY_RATIO == MemoryManager.RELATIVE_SIMILARITY_RATIO


# =========================================================================== #
# 2. Optimization Module Fixes (DynamicGate, Lifecycle, CausalLinker, LiteEmbedder)
# =========================================================================== #


class TestDynamicGateUserScoping:
    def test_emotions_and_counts_are_scoped_per_user(self) -> None:
        gate = DynamicGateSystem()
        gate.update_emotion("anxious", user_id="u_alice")
        gate.update_emotion("happy", user_id="u_bob")

        assert gate.get_emotion_trend(user_id="u_alice") == "anxious"
        assert gate.get_emotion_trend(user_id="u_bob") == "happy"
        assert gate.get_emotion_trend(user_id="u_carol") is None
        assert gate.get_emotion_trend() is None

        t_alice = gate.compute_threshold(50, current_emotion=None, user_id="u_alice")
        t_carol = gate.compute_threshold(50, current_emotion=None, user_id="u_carol")
        assert t_alice.absolute_min < t_carol.absolute_min

        assert gate.next_interaction_count("u_alice") == 1
        assert gate.next_interaction_count("u_alice") == 2
        assert gate.get_interaction_count("u_bob") == 0

        gate.reset_user("u_alice")
        assert gate.get_emotion_trend("u_alice") is None
        assert gate.get_interaction_count("u_alice") == 0
        assert gate.get_emotion_trend("u_bob") == "happy"

    def test_default_single_user_scope_backward_compatible(self) -> None:
        gate = DynamicGateSystem()
        gate.update_emotion("sad")
        gate.update_emotion("sad")
        gate.update_emotion("calm")
        assert gate.get_emotion_trend() == "sad"


class TestLifecycleManagerAlignment:
    def test_archive_uses_production_level_and_category_fields(self) -> None:
        mgr = MemoryLifecycleManager()
        old_ts = (datetime.now() - timedelta(days=150)).isoformat()
        m1 = Memory(
            id="m1",
            content="很久以前去吃过拉面",
            level=2,
            category="preference",
            created_at=old_ts,
            last_accessed=old_ts,
        )
        m2 = Memory(
            id="m2",
            content="那次有点失落",
            level=1,
            category="emotion",
            created_at=old_ts,
            last_accessed=old_ts,
        )

        summaries = mgr.archive_old_memories({"m1": m1.to_dict(), "m2": m2.to_dict()})
        by_topic = {s.topic: s for s in summaries}
        assert set(by_topic) == {"preference", "emotion"}
        assert by_topic["preference"].importance_score == pytest.approx(2 / 5.0)
        assert by_topic["emotion"].importance_score == pytest.approx(1 / 5.0)
        assert by_topic["emotion"].emotion_tags == ["emotion"]

    def test_archive_falls_back_to_legacy_importance_and_emotion_keys(self) -> None:
        mgr = MemoryLifecycleManager()
        old_ts = (datetime.now() - timedelta(days=150)).isoformat()
        legacy = {
            "id": "leg1",
            "content": "旧格式记忆",
            "created_at": old_ts,
            "access_count": 0,
            "importance": 0.35,
            "emotion": {"type": "calm", "intensity": 0.4},
        }
        summaries = mgr.archive_old_memories({"leg1": legacy})
        assert len(summaries) == 1
        assert summaries[0].topic == "calm"
        assert summaries[0].importance_score == pytest.approx(0.35)
        assert summaries[0].emotion_tags == ["calm"]


class TestCausalLinkerTightenedCriteria:
    def test_unrelated_turns_with_connectives_do_not_overlink(self) -> None:
        linker = CausalLinker()
        recent = (datetime.now() - timedelta(hours=1)).isoformat()
        candidates = [
            {"id": "c1", "content": "因为今天天气真好，我去公园散步了", "created_at": recent},
            {"id": "c2", "content": "我们昨天觉得这家餐厅不错", "created_at": recent},
        ]
        chains = linker.find_causal_chains(
            query_memory_id="q1",
            query_content="所以我今天买了一台新的笔记本电脑",
            candidate_memories=candidates,
        )
        assert chains == []

    def test_connective_with_meaningful_entity_overlap_links(self) -> None:
        linker = CausalLinker()
        recent = (datetime.now() - timedelta(hours=2)).isoformat()
        candidates = [
            {"id": "c1", "content": "因为昨天数据库迁移出了故障", "created_at": recent},
            {"id": "c2", "content": "因为昨天吃了一碗牛肉面", "created_at": recent},
        ]
        chains = linker.find_causal_chains(
            query_memory_id="q1",
            query_content="所以数据库发布被迫延期了",
            candidate_memories=candidates,
        )
        assert [c.cause_memory_id for c in chains] == ["c1"]

    def test_self_link_is_skipped(self) -> None:
        linker = CausalLinker()
        chains = linker.find_causal_chains(
            query_memory_id="m1",
            query_content="因为下雨所以感冒了",
            candidate_memories=[{"id": "m1", "content": "因为下雨所以感冒了"}],
        )
        assert chains == []


class TestLiteEmbedderSafety:
    def test_cache_returns_defensive_copy(self) -> None:
        emb = LiteEmbedder(cache_size=4)
        emb._cache_put("k1", [1.0, 2.0, 3.0])
        v1 = emb._cache_get("k1")
        assert v1 == [1.0, 2.0, 3.0]
        v1[0] = 999.0
        v2 = emb._cache_get("k1")
        assert v2 == [1.0, 2.0, 3.0]


# =========================================================================== #
# 3. Config Flags & End-to-End Wiring into MemoryManager
# =========================================================================== #


class TestConfigGatedMemoryWiring:
    def test_load_advanced_exposes_four_memory_flags_default_false(
        self, tmp_path, monkeypatch
    ) -> None:
        monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
        defaults = config_mod.load_advanced()
        assert defaults["memory_use_lite_embedder"] is False
        assert defaults["memory_use_dynamic_gate"] is False
        assert defaults["memory_use_causal_linker"] is False
        assert defaults["memory_use_lifecycle_manager"] is False

        (tmp_path / "settings.json").write_text(
            json.dumps({
                "advanced": {
                    "memory_use_lite_embedder": True,
                    "memory_use_dynamic_gate": True,
                    "memory_use_causal_linker": True,
                    "memory_use_lifecycle_manager": True,
                }
            }),
            encoding="utf-8",
        )
        loaded = config_mod.load_advanced()
        assert loaded["memory_use_lite_embedder"] is True
        assert loaded["memory_use_dynamic_gate"] is True
        assert loaded["memory_use_causal_linker"] is True
        assert loaded["memory_use_lifecycle_manager"] is True

    def test_lite_embedder_toggle(self, tmp_path) -> None:
        default_mgr = MemoryManager(tmp_path / "off", use_lite_embedder=False)
        assert default_mgr._embedder is None

        lite_mgr = MemoryManager(tmp_path / "on", use_lite_embedder=True)
        assert isinstance(lite_mgr._embedder, LiteEmbedder)

        upgraded_mgr = MemoryManager(
            tmp_path / "upgrade",
            embedder=SentenceTransformerEmbedder(),
            use_lite_embedder=True,
        )
        assert isinstance(upgraded_mgr._embedder, LiteEmbedder)

    def test_dynamic_gate_end_to_end_relaxes_and_tightens(self, tmp_path) -> None:
        q_vec = _unit(1)
        borderline_vec = _vec_with_cos(q_vec, 0.28, ortho_seed=11)
        emb = _FixedEmbedder({"查询": q_vec, "边界": borderline_vec}, fallback=_unit(99))
        vs = VectorStore(tmp_path / "companion.db")

        # Default (disabled): 0.28 < static 0.35 -> filtered out
        mgr_off = MemoryManager(
            tmp_path, embedder=emb, vector_store=vs, use_dynamic_gate=False,
        )
        mgr_off.add_memory_sync("u_gate", "边界回忆内容", level=4)
        assert mgr_off.get_context_prompt("u_gate", query="查询") == ""

        # Enabled: novice + anxious relaxes threshold below 0.28 -> recalled!
        mgr_on = MemoryManager(
            tmp_path, embedder=emb, vector_store=vs, use_dynamic_gate=True,
        )
        mgr_on.update_gate_emotion("u_gate", "anxious")
        prompt_relaxed = mgr_on.get_context_prompt(
            "u_gate", query="查询", interaction_count=5,
        )
        assert "边界回忆内容" in prompt_relaxed

        # Long-term user + high topic consistency tightens threshold above 0.28 -> dropped!
        prompt_strict = mgr_on.get_context_prompt(
            "u_gate",
            query="查询",
            current_emotion="calm",
            interaction_count=200,
            topic_consistency=0.95,
        )
        assert prompt_strict == ""
        vs.close()

    def test_causal_linker_end_to_end_on_write_and_recall(self, tmp_path) -> None:
        q_vec = _unit(2)
        # Similarity 0.26 is below 0.35 without causal boost,
        # but with ("下雨", "感冒") confidence 0.7 -> +0.14 boost -> 0.40 >= 0.35!
        rain_vec = _vec_with_cos(q_vec, 0.26, ortho_seed=19)
        emb = _FixedEmbedder({"感冒": q_vec, "下雨": rain_vec}, fallback=_unit(88))

        vs_off = VectorStore(tmp_path / "off" / "companion.db")
        mgr_off = MemoryManager(
            tmp_path / "off", embedder=emb, vector_store=vs_off, use_causal_linker=False,
        )
        m_rain_off = mgr_off.add_memory_sync("u1", "昨天下雨了，淋湿了外套", level=4)
        m_cold_off = mgr_off.add_memory_sync("u1", "今天感冒了很难受", level=4)
        assert m_rain_off and m_cold_off
        assert m_rain_off.id not in m_cold_off.related_memory_ids
        # Without causal boost, 0.26 < 0.35 so rain memory is NOT recalled for query "感冒"
        prompt_off = mgr_off.get_context_prompt("u1", query="感冒")
        assert "淋湿了外套" not in prompt_off
        vs_off.close()

        vs_on = VectorStore(tmp_path / "on" / "companion.db")
        mgr_on = MemoryManager(
            tmp_path / "on", embedder=emb, vector_store=vs_on, use_causal_linker=True,
        )
        m_rain_on = mgr_on.add_memory_sync("u1", "昨天下雨了，淋湿了外套", level=4)
        m_cold_on = mgr_on.add_memory_sync("u1", "今天感冒了很难受", level=4)
        assert m_rain_on and m_cold_on
        # Causal link persisted on write
        assert m_rain_on.id in m_cold_on.related_memory_ids
        reloaded = mgr_on.get_memory("u1", m_cold_on.id)
        assert reloaded is not None and m_rain_on.id in reloaded.related_memory_ids
        # Causal boost promotes rain memory above 0.35 on recall
        prompt_on = mgr_on.get_context_prompt("u1", query="感冒")
        assert "淋湿了外套" in prompt_on
        vs_on.close()

    def test_lifecycle_manager_end_to_end_maintenance_and_default_disabled(
        self, tmp_path
    ) -> None:
        old_ts = (datetime.now() - timedelta(days=180)).isoformat()

        # Disabled by default: run_lifecycle_maintenance is a safe no-op
        mgr_off = MemoryManager(tmp_path / "off", use_lifecycle_manager=False)
        mgr_off._storage.save("u1", [
            Memory(
                id="m_old", content="旧偏好记忆", level=2, category="preference",
                created_at=old_ts, last_accessed=old_ts,
            ),
        ])
        res_off = mgr_off.run_lifecycle_maintenance("u1")
        assert res_off["enabled"] is False
        assert res_off["archived"] == 0
        assert mgr_off.get_memory("u1", "m_old").archived is False

        # Enabled: archives low-level old memory, summarizes by category, protects level>=3
        mgr_on = MemoryManager(tmp_path / "on", use_lifecycle_manager=True)
        mgr_on._storage.save("u1", [
            Memory(
                id="m_old_low", content="很久前喜欢喝乌龙茶", level=2, category="preference",
                created_at=old_ts, last_accessed=old_ts,
            ),
            Memory(
                id="m_old_high", content="我的生日是五月二十日", level=5, category="personal",
                created_at=old_ts, last_accessed=old_ts,
            ),
        ])
        res_on = mgr_on.run_lifecycle_maintenance("u1")
        assert res_on["enabled"] is True
        assert res_on["archived"] == 1
        assert len(res_on["summaries"]) == 1
        assert res_on["summaries"][0].topic == "preference"
        assert res_on["summaries"][0].importance_score == pytest.approx(0.4)
        assert mgr_on.get_memory("u1", "m_old_low").archived is True
        assert mgr_on.get_memory("u1", "m_old_high").archived is False

    def test_config_file_flags_activate_modules_automatically(
        self, tmp_path, monkeypatch
    ) -> None:
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        (cfg_dir / "settings.json").write_text(
            json.dumps({
                "advanced": {
                    "memory_use_lite_embedder": True,
                    "memory_use_dynamic_gate": True,
                    "memory_use_causal_linker": True,
                    "memory_use_lifecycle_manager": True,
                }
            }),
            encoding="utf-8",
        )
        monkeypatch.setattr(config_mod, "CONFIG_DIR", cfg_dir)

        mgr = MemoryManager(tmp_path / "data")
        assert isinstance(mgr._embedder, LiteEmbedder)
        assert isinstance(mgr._dynamic_gate, DynamicGateSystem)
        assert isinstance(mgr._causal_linker, CausalLinker)
        assert isinstance(mgr._lifecycle_manager, MemoryLifecycleManager)


# =========================================================================== #
# 4. Facade Backward Compatibility & Decomposition
# =========================================================================== #


class TestFacadeDecomposition:
    def test_memory_manager_delegates_to_retriever_and_maintenance(self, tmp_path) -> None:
        mgr = MemoryManager(tmp_path)
        assert isinstance(mgr._retriever, MemoryRetriever)
        assert isinstance(mgr._maintenance, MemoryMaintenance)
        assert mgr._decay_flushed_at is mgr._maintenance._decay_flushed_at

    def test_life_summary_facade_reexports_extracted_classes(self) -> None:
        assert LifeSummary is ModelsLifeSummary
        assert LifeSummaryStorage is ExtractedLifeSummaryStorage
        assert DIARY_PROMPT_SNIPPET_CHARS == MODELS_SNIPPET_CHARS
        assert _coerce_str_list is models_coerce_str_list
        assert hasattr(LifeSummaryEngine, "generate_diary")


# =========================================================================== #
# 5. Unified SQLite Connections & Cross-Thread Safety
# =========================================================================== #


class TestUnifiedSQLiteConnections:
    def test_memory_repos_share_single_thread_local_connection(self, tmp_path) -> None:
        mem_store = MemoryStorage(tmp_path)
        vec_store = VectorStore(tmp_path / "companion.db")
        ls_store = LifeSummaryStorage(tmp_path)
        try:
            unified = db_mod.get_connection(tmp_path / "companion.db")
            assert mem_store._conn is unified
            assert vec_store._conn is unified
            assert ls_store._conn is unified
        finally:
            db_mod.close_all_connections()

    def test_unified_sqlite_connections_work_cleanly_across_threads(self, tmp_path) -> None:
        mem_store = MemoryStorage(tmp_path)
        vec_store = VectorStore(tmp_path / "companion.db")
        ls_store = LifeSummaryStorage(tmp_path)

        errors: list[Exception] = []
        thread_conn_ids: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                uid = f"thread_user_{idx}"
                mem = Memory(id=f"m_{idx}", content=f"线程记忆 {idx}", level=4)
                mem_store.add(uid, mem)
                vec_store.add(uid, mem.id, mem.content, _unit(idx + 1))
                ls_store.save(
                    LifeSummary(id=f"ls_{idx}", user_id=uid, summary=f"摘要 {idx}")
                )

                # Within each worker thread, all 3 repos share that thread's connection
                c1, c2, c3 = mem_store._conn, vec_store._conn, ls_store._conn
                assert c1 is c2 is c3
                with lock:
                    thread_conn_ids.append(id(c1))

                assert mem_store.get(uid, mem.id) is not None
                assert vec_store.count(uid) == 1
                assert ls_store.load_latest(uid) is not None
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                db_mod.close_db()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        try:
            assert errors == [], f"Cross-thread errors: {errors}"
            assert len(thread_conn_ids) == 6
            # Verify all data written across worker threads is visible from main thread
            for i in range(6):
                uid = f"thread_user_{i}"
                assert mem_store.count(uid) == 1
                assert vec_store.count(uid) == 1
                assert ls_store.count_by_user(uid) == 1
        finally:
            db_mod.close_all_connections()
