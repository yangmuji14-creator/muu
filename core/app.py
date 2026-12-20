"""Application factory — 组件初始化与依赖注入

将 main.py 的组件创建逻辑提取到此模块，使 main.py 只负责 CLI 入口。
"""

import asyncio
import inspect
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from core.config import (
    ROOT,
    CONFIG_DIR,
    DATA_DIR,
    load_advanced,
    DEFAULT_PERSONA_ID,
    build_wechat_uid,
    build_memory_scope_uid,
    normalize_wechat_accounts,
    parse_uid,
    resolve_wechat_account_persona,
)
from core.llm import init_registry, LLMRegistry
from core.memory import MemoryManager, ChatHistoryStorage
from core.memory.open_loop import OpenLoopEngine
from core.memory.identity import IdentityLayer
from core.memory.life_summary import LifeSummaryEngine
from core.memory.embedder import SentenceTransformerEmbedder
from core.memory.vector_store import VectorStore
from core.persona import PersonaLoader
from core.conversation import ConversationStore
from core.personality import PersonalityEngine
from core.emotion import LLMEmotionAnalyzer
from core.proactive import ProactiveMessenger
from core.emotion.mood import MoodEngine
from core.social.affection.storage import UnifiedAffectionStorage
from core.social.affection.migration import migrate_from_legacy
from core.chat import ChatHandler
from core.chat.scope_registry import ScopeExecutionRegistry
from core.brain import BrainCoordinator, BrainConfig
from core.tools.mcp_manager import MCPManager
from core.multimodal.vision import VisionManager
from core.storage import consolidate_legacy_databases, get_db_path


def _warm_memory_vectors(memory_mgr: MemoryManager) -> None:
    """后台补齐历史记忆的向量索引（幂等，失败不影响启动）。

    这段逻辑单独存在的原因：老版本 embedder 依赖 hub id + 离线模式，
    在无法访问 huggingface.co 的机器上必然加载失败，`memory_vectors`
    一直是空表 —— 记忆写入/召回全程静默降级成关键词匹配。
    现在模型随项目分发到 `models/`，这里顺带把历史记忆回填一遍。
    """
    def _worker() -> None:
        try:
            result = memory_mgr.reindex_all()
            if result["indexed"]:
                logger.info(
                    f"Memory vectors backfilled: {result['indexed']} 条 "
                    f"(skipped {result['skipped']}, failed {result['failed']})"
                )
            # 回填跑完却一条都没索引，通常是 embedder 不可用或模型路径不对。
            # 这时候 memory_vectors 是空的，语义召回已经静默降级 ——
            # 必须在启动日志里说出来，否则只能靠翻 embedding_status() 才发现。
            elif result["users"] and not result["skipped"]:
                status = memory_mgr.embedding_status()
                logger.warning(
                    "Memory vector backfill produced nothing "
                    f"(users={result['users']}, failed={result['failed']}, "
                    f"embedder_ready={status.get('ready')}, "
                    f"model={status.get('model_source')}, "
                    f"error={status.get('error')}) — "
                    "semantic recall will fall back to importance ordering"
                )
            if result["failed"]:
                logger.warning(
                    f"Memory vector backfill had {result['failed']} failures — "
                    "those memories are not semantically searchable"
                )
        except Exception as e:  # 任何异常都不能影响服务启动
            logger.warning(f"Memory vector backfill skipped: {e}")

    threading.Thread(target=_worker, name="memory-vector-backfill", daemon=True).start()


_UNSET = object()


@dataclass
class AppComponents:
    """持有所有初始化后的组件"""
    registry: LLMRegistry
    memory_mgr: MemoryManager
    persona_loader: PersonaLoader
    conversation_store: ConversationStore
    personality_engine: PersonalityEngine
    chat_history: ChatHistoryStorage
    llm_emotion_analyzer: LLMEmotionAnalyzer
    mood_manager: MoodEngine
    proactive: ProactiveMessenger
    open_loop: OpenLoopEngine
    identity: IdentityLayer
    life_summary: LifeSummaryEngine
    unified_storage: UnifiedAffectionStorage
    handler: ChatHandler
    advanced_config: dict
    brain: BrainCoordinator | None = None
    mcp_manager: MCPManager | None = None
    vision_manager: VisionManager | None = None
    # 核心消息管线（在 build_all 中直接指向 handler.pipeline，避免外部动态挂载）
    pipeline: Any = None
    # 表情包服务（由 WebUI 或调用方按需注入）
    sticker_service: Any = None
    # 统一消息去抖管理器（由 run_with_adapters / run_web 注入）
    debounce_manager: Any = None
    # 朋友圈自动发布器（由 WebUI 按需注入）
    moments_poster: Any = None
    # AdapterManager 实例（由 run_with_adapters 或 run_web 注入）。
    # 用 Any 避免顶层循环导入；webui/server.py 通过 getattr 访问。
    adapter_manager: Any = None
    # ProactiveRunner 实例（Web 模式下由 webui/server.py 启动；CLI 不用）
    proactive_runner: Any = None
    # Per-scope 串行执行锁（Web / WeChat 共用）
    scope_registry: Any = None

    def refresh_active_llm(
        self,
        llm: Any = _UNSET,
        *,
        multimodal_declared: str | None = None,
    ) -> Any:
        """统一主模型热切换总线：将新模型（或 None）同步到所有运行中子系统。

        Args:
            llm: 新的主模型实例；省略（_UNSET）时从 self.registry.get() 解析
                 （注册表为空或 KeyError/ValueError 时解析为 None）。
            multimodal_declared: 可选多模态声明覆盖（auto / yes / no）。

        Returns:
            最终生效的 LLM 实例（可能为 None）。
        """
        if llm is _UNSET:
            llm = None
            if self.registry is not None:
                available = getattr(self.registry, "available_models", None)
                if available is None or available:
                    try:
                        llm = self.registry.get()
                    except (ValueError, KeyError):
                        llm = None

        # 1. ChatPipeline 及其子组件（_enricher / _dialogue_thinker / _persona_checker）
        pipeline = self.pipeline or getattr(self.handler, "pipeline", None)
        if pipeline is not None:
            if hasattr(pipeline, "set_llm"):
                pipeline.set_llm(llm)
            else:
                if hasattr(pipeline, "_llm"):
                    pipeline._llm = llm
                enricher = getattr(pipeline, "_enricher", None)
                if enricher is not None and hasattr(enricher, "_llm"):
                    enricher._llm = llm
                thinker = getattr(pipeline, "_dialogue_thinker", None)
                if thinker is not None:
                    if hasattr(thinker, "set_llm"):
                        thinker.set_llm(llm)
                    elif hasattr(thinker, "_llm"):
                        thinker._llm = llm
                checker = getattr(pipeline, "_persona_checker", None)
                if checker is not None:
                    if hasattr(checker, "set_llm"):
                        checker.set_llm(llm)
                    elif hasattr(checker, "_llm"):
                        checker._llm = llm

        # 2. 情绪分析器
        if self.llm_emotion_analyzer is not None and hasattr(self.llm_emotion_analyzer, "set_llm"):
            self.llm_emotion_analyzer.set_llm(llm)

        # 3. 视觉管理器
        vision = self.vision_manager
        if vision is not None:
            declared = multimodal_declared
            if declared is None and llm is not None:
                declared = getattr(llm, "multimodal_declared", None)
            if hasattr(vision, "update_main_model"):
                try:
                    sig_params = inspect.signature(vision.update_main_model).parameters
                    if "multimodal_declared" in sig_params:
                        vision.update_main_model(llm, multimodal_declared=declared)
                    else:
                        vision.update_main_model(llm)
                        if declared is not None and hasattr(vision, "set_multimodal_declared"):
                            vision.set_multimodal_declared(declared)
                except (TypeError, ValueError):
                    vision.update_main_model(llm)
            elif hasattr(vision, "_main_model"):
                vision._main_model = llm
                if declared is not None and hasattr(vision, "set_multimodal_declared"):
                    vision.set_multimodal_declared(declared)

        # 4. 记忆管理器（LLM 重要度评分）
        if self.memory_mgr is not None and hasattr(self.memory_mgr, "set_llm"):
            self.memory_mgr.set_llm(llm)

        # 5. 人生总结 / 日记生成（保留既有 memory_mgr / mood_engine）
        if self.life_summary is not None and hasattr(self.life_summary, "configure_diary_generation"):
            existing_persona = getattr(self.life_summary, "_persona_loader", None)
            existing_mem = getattr(self.life_summary, "_memory_mgr", None)
            existing_mood = getattr(self.life_summary, "_mood_engine", None)
            self.life_summary.configure_diary_generation(
                llm=llm,
                persona_loader=self.persona_loader if self.persona_loader is not None else existing_persona,
                memory_mgr=existing_mem if existing_mem is not None else self.memory_mgr,
                mood_engine=existing_mood if existing_mood is not None else self.mood_manager,
            )

        # 6. 主动消息生成器
        if self.proactive is not None and hasattr(self.proactive, "set_llm_generator"):
            if llm is not None and hasattr(llm, "chat"):
                async def _proactive_generate(
                    system_prompt: str,
                    user_prompt: str,
                    max_tokens: int = 200,
                    temperature: float = 0.95,
                    _llm=llm,
                ) -> str:
                    response = await _llm.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                    return getattr(response, "content", "") or ""
                self.proactive.set_llm_generator(_proactive_generate)
            else:
                self.proactive.set_llm_generator(None)

        # 7. 朋友圈发布器
        poster = self.moments_poster
        if poster is not None:
            if llm is not None and hasattr(llm, "chat"):
                async def _poster_generate(
                    system_prompt: str,
                    user_prompt: str,
                    max_tokens: int = 400,
                    temperature: float = 0.95,
                    _llm=llm,
                ) -> str:
                    resp = await _llm.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                    return getattr(resp, "content", "") or ""
                poster._generate_fn = _poster_generate
            else:
                poster._generate_fn = None

        # 8. 已注册外部适配器（如 WeChatAdapter._main_model）
        adapter_manager = self.adapter_manager
        if adapter_manager is not None:
            if hasattr(adapter_manager, "list_adapters"):
                adapters = adapter_manager.list_adapters()
            else:
                adapters = list((getattr(adapter_manager, "_adapters", None) or {}).values())
            for adapter in adapters:
                if hasattr(adapter, "_main_model"):
                    try:
                        adapter._main_model = llm
                    except Exception:
                        pass

        return llm


class ComponentBuilder:
    """组件构建器 — 按领域分组创建逻辑"""

    def __init__(self, root: Path | None = None, config: dict | None = None, data_dir: str | Path | None = None):
        self.root = Path(root) if root is not None else ROOT
        self.config = config if config is not None else {}
        if data_dir is not None:
            self._data_path = Path(data_dir)
        elif root is None or self.root == ROOT:
            self._data_path = DATA_DIR
        else:
            self._data_path = self.root / "data"
        self._data_dir = str(self._data_path)

    # ---- 存储层 ----

    def build_memory(self) -> tuple[MemoryManager, ChatHistoryStorage]:
        """创建记忆系统组件"""
        embedder = SentenceTransformerEmbedder()
        vector_store = VectorStore(get_db_path(self._data_path))
        memory_mgr = MemoryManager(
            self._data_dir, embedder=embedder, vector_store=vector_store,
        )
        # 后台补齐历史记忆的向量索引：老版本因为嵌入模型加载不到，
        # memory_vectors 长期是空表，语义检索全程空转。这里做一次幂等回填，
        # 放线程里避免拖慢启动（首次加载模型约 1-2s）。
        _warm_memory_vectors(memory_mgr)
        chat_history = ChatHistoryStorage(
            self._data_dir,
            max_messages=self.config["max_messages"],
            # 落盘保留条数与"上下文条数"解耦，避免把上下文调小就删掉历史
            max_stored=self.config.get("max_stored_messages"),
        )
        return memory_mgr, chat_history

    def build_unified_storage(self) -> UnifiedAffectionStorage:
        """创建亲密度统一存储，并迁移旧版数据"""
        storage = UnifiedAffectionStorage(self._data_dir)
        json_path = self._data_path / "relationships.json"
        if json_path.exists():
            try:
                migrated = migrate_from_legacy(storage, json_path)
                if migrated:
                    logger.info("旧版亲密度数据已迁移到统一存储")
            except Exception as e:
                logger.warning(f"亲密度数据迁移失败（将跳过）: {e}")
        return storage

    # ---- 行为层 ----

    def build_persona(self) -> PersonaLoader:
        return PersonaLoader(CONFIG_DIR / "personas.json")

    def build_conversation_store(self) -> ConversationStore:
        return ConversationStore(self._data_path / "conversations.json")

    def build_personality(self) -> PersonalityEngine:
        return PersonalityEngine(self._data_dir)

    def build_emotion(self) -> tuple[LLMEmotionAnalyzer, MoodEngine]:
        return LLMEmotionAnalyzer(), MoodEngine(self._data_dir)

    def build_loop_components(self) -> tuple[OpenLoopEngine, IdentityLayer, LifeSummaryEngine]:
        return (
            OpenLoopEngine(self._data_dir),
            IdentityLayer(self._data_dir),
            LifeSummaryEngine(self._data_dir),
        )

    def build_proactive(self, persona_loader, memory_mgr, unified_storage, mood_manager,
                        open_loop=None, chat_history=None) -> ProactiveMessenger:
        return ProactiveMessenger(
            persona_loader, memory_mgr, unified_storage,
            mood_engine=mood_manager,
            open_loop=open_loop,
            chat_history=chat_history,
            config=self.config,
        )

    # ---- 大脑模块 ----

    def build_brain(self, memory_mgr=None, persona_loader=None, mood_manager=None,
                    open_loop=None, identity=None, life_summary=None,
                    personality_engine=None, affection_storage=None,
                    chat_history=None) -> BrainCoordinator | None:
        """创建大脑模块（如果配置启用）

        将所有已初始化的子系统注入 BrainCoordinator，
        构建统一的内心独白生成入口。

        Args:
            memory_mgr: 记忆管理器
            persona_loader: 人设加载器
            mood_manager: 情绪管理器
            open_loop: 开放式循环引擎
            identity: 身份层
            life_summary: 人生总结引擎
            personality_engine: 人格引擎
            affection_storage: 亲密度存储
            chat_history: 聊天历史存储

        Returns:
            brain_enabled=True 时返回 BrainCoordinator，否则返回 None
        """
        if not self.config.get("brain_enabled", True):
            logger.info("Brain module is disabled via config")
            return None

        brain_config = BrainConfig(
            enabled=True,
            max_tokens=self.config.get("brain_max_tokens", 1000),
            runtime_context_tokens=self.config.get("brain_runtime_tokens", 300),
            debug=self.config.get("brain_debug", False),
            checker_enabled=self.config.get("checker_enabled", True),
        )

        # 从 persona_loader 获取人设名
        persona_name = "慕"
        if persona_loader:
            try:
                persona = persona_loader.get(DEFAULT_PERSONA_ID)
                if persona and hasattr(persona, "name"):
                    persona_name = persona.name
            except Exception:
                pass

        coordinator = BrainCoordinator(
            config=brain_config,
            mood_engine=mood_manager,
            open_loop_engine=open_loop,
            chat_history=chat_history,
            personality_engine=personality_engine,
            affection_storage=affection_storage,
            identity=identity,
            life_summary=life_summary,
            persona_loader=persona_loader,
            memory_mgr=memory_mgr,
            persona_name=persona_name,
        )

        logger.info(
            f"Brain module initialized: max_tokens={brain_config.max_tokens}, "
            f"debug={brain_config.debug}"
        )
        return coordinator

    # ---- 组装 ----

    def build_all(self) -> AppComponents:
        """创建所有组件并组装"""
        consolidate_legacy_databases(self._data_path)
        registry = init_registry(CONFIG_DIR / "settings.json")
        memory_mgr, chat_history = self.build_memory()
        persona_loader = self.build_persona()
        conversation_store = self.build_conversation_store()
        personality_engine = self.build_personality()
        llm_emotion_analyzer, mood_manager = self.build_emotion()
        open_loop, identity, life_summary = self.build_loop_components()
        unified_storage = self.build_unified_storage()
        proactive = self.build_proactive(
            persona_loader, memory_mgr, unified_storage, mood_manager,
            open_loop=open_loop,
            chat_history=chat_history,
        )

        # The diary writer is independent from per-reply runtime state. It uses
        # the configured model only at durable generation checkpoints.
        _llm = registry.get() if registry.available_models else None
        life_summary.configure_diary_generation(
            llm=_llm,
            persona_loader=persona_loader,
            memory_mgr=memory_mgr,
            mood_engine=mood_manager,
        )

        # 注入 LLM 生成器到 ProactiveMessenger（用于主动消息的实时生成）
        if _llm is not None:
            async def _generate(system_prompt: str, user_prompt: str,
                                max_tokens: int = 200, temperature: float = 0.95) -> str:
                response = await _llm.chat(
                    messages=[{"role": "user", "content": user_prompt}],
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                return response.content
            proactive.set_llm_generator(_generate)

        # 大脑模块
        brain = self.build_brain(
            memory_mgr=memory_mgr,
            persona_loader=persona_loader,
            mood_manager=mood_manager,
            open_loop=open_loop,
            identity=identity,
            life_summary=life_summary,
            personality_engine=personality_engine,
            affection_storage=unified_storage,
            chat_history=chat_history,
        )

        # MCP Manager（同步创建，异步连接在 run_with_adapters 中）
        mcp_manager = MCPManager()

        # Vision Manager
        from core.config import load_vision_config, load_image_mode
        llm = registry.get() if registry.available_models else None
        vision_manager = VisionManager(
            main_model=llm,
            vision_config=load_vision_config(),
            multimodal_declared=getattr(llm, "multimodal_declared", "auto"),
            image_mode=load_image_mode(),
        )

        handler = ChatHandler(
            registry=registry, memory_mgr=memory_mgr,
            persona_loader=persona_loader, personality_engine=personality_engine,
            chat_history=chat_history, llm_emotion_analyzer=llm_emotion_analyzer,
            proactive=proactive, mood_manager=mood_manager, config=self.config,
            open_loop=open_loop, identity=identity, life_summary=life_summary,
            affection_storage=unified_storage, brain=brain,
            mcp_manager=mcp_manager, vision_manager=vision_manager,
        )

        scope_registry = ScopeExecutionRegistry()
        components = AppComponents(
            registry=registry, memory_mgr=memory_mgr, persona_loader=persona_loader,
            conversation_store=conversation_store,
            personality_engine=personality_engine, chat_history=chat_history,
            llm_emotion_analyzer=llm_emotion_analyzer, mood_manager=mood_manager,
            proactive=proactive, open_loop=open_loop, identity=identity,
            life_summary=life_summary, unified_storage=unified_storage,
            handler=handler, advanced_config=self.config, brain=brain,
            mcp_manager=mcp_manager, vision_manager=vision_manager,
            pipeline=handler.pipeline,
            scope_registry=scope_registry,
        )
        handler._app = components
        return components


def create_components(data_dir: str | Path | None = None) -> AppComponents:
    """创建并组装所有核心组件（便捷函数）

    Args:
        data_dir: 数据存储目录，默认 ROOT/data

    Returns:
        所有组件的容器
    """
    root = ROOT if data_dir is None else Path(data_dir)
    config = load_advanced()
    return ComponentBuilder(root, config).build_all()


def _build_wechat_adapters(advanced_config: dict) -> list["WeChatAdapter"]:
    """根据 settings.json 的 advanced.adapters.wechat 配置构建 WeChatAdapter 列表

    支持两种格式（向后兼容）：
    1. 新格式（数组）:
       "wechat": {"accounts": [{"id": "acc1", "persona_id": "girlfriend_001",
                                  "enabled": true, "auto_start": true}, ...]}
    2. 旧格式（单对象，迁移为 default 账号）:
       "wechat": {"enabled": true, "auto_start": true}
       → 等价于 [{"id": "default", "enabled": true, "auto_start": true}]

    若 wechat 配置完全缺失，返回单个 default 账号（向后兼容最旧调用方式）。
    """
    from adapters.wechat import WeChatAdapter

    adapters_cfg = advanced_config.get("adapters", {}) or {}
    wechat_cfg = adapters_cfg.get("wechat", {}) or {}

    accounts = normalize_wechat_accounts(wechat_cfg)

    # 无任何账号配置 → 兼容最旧行为，注册单个 default
    if not accounts:
        accounts = [{"id": "default", "enabled": True, "auto_start": True}]

    result: list[WeChatAdapter] = []
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        acc_id = acc.get("id", "default")
        enabled = acc.get("enabled", True)
        auto_start = acc.get("auto_start", True)
        if not enabled:
            continue
        # auto_start=False 的账号不在启动时注册（用户需通过 Web UI 手动登录后注册）。
        # 保留账号配置以便 Web UI 显示，但 run_with_adapters / run_web 不会启动它。
        if not auto_start:
            continue
        result.append(WeChatAdapter(account_id=acc_id))
    return result


def _image_url_from_path(image_path: str) -> str:
    """把 data/attachments/ 下的图片路径转成 /attachments 静态 URL。

    不在 attachments 目录（如旧版 wechat_images）返回 ""，调用方据此跳过
    图片字段——历史兼容，不给 Web 端一个 404 的 <img>。
    """
    if not image_path:
        return ""
    try:
        from core.config import DATA_DIR

        p = Path(image_path).resolve()
        base = (DATA_DIR / "attachments").resolve()
        rel = p.relative_to(base)
        return f"/attachments/{rel.as_posix()}"
    except (ValueError, OSError, ImportError):
        return ""


def make_message_handler(app, pipeline, debounce):
    """构造外部平台消息处理闭包。

    CLI 模式（run_with_adapters）和 Web 模式（run_web）共用此闭包，
    避免 web 模式漏设 handler 导致消息静默丢弃。

    依赖：
      app         — AppComponents（conversation_store / vision_manager / handler.pipeline）
      pipeline    — ChatPipeline（通常 app.handler.pipeline）
      debounce    — DebounceManager 实例
    """
    async def _handle_message(message):
        """外部平台消息处理"""
        if message.platform == "cli":
            return ""

        # 防御式：若 wechat user_id 已是复合格式（T4 起由 WeChatAdapter 构造），
        # 重建为 canonical 形式以确保格式一致。legacy user_id（无 ::）原样透传。
        parsed = parse_uid(message.user_id)
        # WeChat 角色由账号配置决定；contact binding 仅保留为内部隔离键。
        # 未配置账号继续兼容旧 binding，避免升级后意外重置角色。
        resolved_persona_id = DEFAULT_PERSONA_ID
        scope_id = None
        if message.platform == "wechat" and parsed["platform"] == "wechat":
            account_id = getattr(message, "account_id", "") or parsed["account_id"]
            wxid = parsed["raw_id"]
            user_id = build_wechat_uid(account_id, wxid)
            account_persona_id = resolve_wechat_account_persona(
                getattr(app, "advanced_config", {}) or {}, account_id,
            )
            if account_persona_id:
                loader = getattr(app, "persona_loader", None)
                if loader is None or loader.get(account_persona_id) is not None:
                    resolved_persona_id = account_persona_id
                else:
                    logger.warning(
                        f"WeChat account {account_id!r} references missing persona "
                        f"{account_persona_id!r}; using {DEFAULT_PERSONA_ID!r}"
                    )
            try:
                binding = app.conversation_store.find("wechat", account_id, wxid)
                if binding is None:
                    try:
                        binding = app.conversation_store.create(
                            platform="wechat", account_id=account_id,
                            contact_id=wxid, persona_id=resolved_persona_id,
                        )
                    except ValueError:
                        # 并发场景：另一线程已创建，重新 find
                        binding = app.conversation_store.find(
                            "wechat", account_id, wxid,
                        )
                if binding is not None and account_persona_id is None:
                    resolved_persona_id = binding.persona_id
                elif binding is not None and binding.persona_id != resolved_persona_id:
                    app.conversation_store.update_persona(
                        binding.conversation_id, resolved_persona_id,
                    )
                if binding is not None:
                    scope_id = build_memory_scope_uid(
                        user_id, resolved_persona_id, binding.conversation_id,
                    )
            except Exception as e:
                logger.warning(
                    f"ConversationStore lookup failed for "
                    f"wechat/{account_id}/{wxid}, "
                    f"falling back to DEFAULT_PERSONA_ID: {e}"
                )
        else:
            user_id = message.user_id

        scope_registry = getattr(app, "scope_registry", None)
        lock_scope = scope_id or user_id

        async def _run_in_scope(coro_fn):
            if scope_registry is not None and hasattr(scope_registry, "run_exclusive"):
                async with scope_registry.run_exclusive(lock_scope):
                    return await coro_fn()
            return await coro_fn()

        # 语音消息：落库（Web 端语音条可听）+ 友好回复。转写（ASR）已移除，
        # 如需语音转文字可在此接入。iLink SDK 的 msg.save() 会 AES 解密音频。
        if message.metadata.get("is_voice"):
            voice_path = message.metadata.get("voice_path", "")
            history = getattr(app, "chat_history", None)
            history_uid = scope_id or user_id
            voice_url = _image_url_from_path(voice_path)  # 同一 attachments 静态机制

            async def _handle_voice():
                if history is not None:
                    history.add_message(
                        history_uid, "user", "[语音]",
                        platform="wechat",
                        persona_id=resolved_persona_id,
                        voice=voice_url or None,
                    )
                    reply = "收到你的语音啦~（我暂时还听不了语音内容，打字给我看呀）"
                    history.add_message(
                        history_uid, "assistant", reply,
                        platform="wechat",
                        persona_id=resolved_persona_id,
                    )
                    try:
                        from core.runtime.event_bus import publish_history_changed
                        publish_history_changed(history_uid, platform="wechat")
                    except Exception:
                        pass
                    return reply
                return "收到语音了~"

            try:
                return await _run_in_scope(_handle_voice)
            except Exception as e:
                logger.error(f"WeChat voice handling failed: {e}")
                return "语音接收失败了，请稍后再试~"

        # 图片消息：统一单次路由（尊重 image_mode 与人设管线），经 per-scope 锁串行执行
        if message.metadata.get("is_image"):
            image_path = message.metadata.get("image_path", "")
            if image_path and app.vision_manager:
                image_url = _image_url_from_path(image_path)
                image_text = message.metadata.get("image_text", "") or ""

                try:
                    sig_params = inspect.signature(pipeline.process).parameters
                    has_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig_params.values()
                    )
                    pipeline_parameters = set(sig_params.keys())
                except (TypeError, ValueError, AttributeError):
                    has_var_kw = False
                    pipeline_parameters = set()

                def _accepts(param: str) -> bool:
                    return has_var_kw or param in pipeline_parameters

                vision_mode = str(
                    getattr(app.vision_manager, "image_mode", "auto") or "auto"
                ).strip().lower()
                if vision_mode == "direct":
                    use_direct = True
                elif vision_mode == "vision":
                    use_direct = False
                else:
                    use_direct = bool(
                        getattr(app.vision_manager, "main_is_multimodal", False)
                    )

                async def _handle_image():
                    pipeline_kwargs: dict[str, Any] = {}
                    if _accepts("image"):
                        pipeline_kwargs["image"] = image_url or None
                    if scope_id and _accepts("scope_id"):
                        pipeline_kwargs["scope_id"] = scope_id

                    # 路径 A：主模型原生多模态直连（image_mode=direct 或 auto+多模态）
                    # 直接通过 ChatPipeline.process(attach_image=True) 一次调用完成，
                    # 保留完整人设、记忆、情绪、历史落库与 SSE 推送。
                    if use_direct and _accepts("attach_image") and _accepts("image_path"):
                        pipeline_kwargs["image_path"] = image_path
                        pipeline_kwargs["attach_image"] = True
                        reply, _ = await pipeline.process(
                            user_id,
                            image_text or "[图片]",
                            resolved_persona_id,
                            **pipeline_kwargs,
                        )
                        return reply

                    # 路径 B：备用视觉模型（image_mode=vision 或纯文本主模型）
                    # 单次调用 app.vision_manager.process 获取纯事实描述，再交给主模型按人设回复。
                    vision_prompt = (
                        "请客观描述这张图片的内容：画面里有什么、是什么场景、"
                        "有什么值得注意的细节。只描述事实，不要加表情、语气和评价。"
                    )
                    vision_result = await app.vision_manager.process(
                        image_path, vision_prompt
                    )
                    result_str = str(vision_result or "").strip()
                    if result_str.startswith("[图片识别未配置"):
                        return "收到图片了，但视觉识别还没配置~"
                    if (
                        not result_str
                        or result_str.startswith("[图片识别失败")
                        or result_str.startswith("[图片不存在")
                    ):
                        return "图片识别失败了，请稍后再试~"

                    clean_desc = app.vision_manager.single_line_description(vision_result)
                    if _accepts("image_desc"):
                        pipeline_kwargs["image_desc"] = clean_desc
                    reply, _ = await pipeline.process(
                        user_id,
                        image_text or "[图片]",
                        resolved_persona_id,
                        **pipeline_kwargs,
                    )
                    return reply

                try:
                    return await _run_in_scope(_handle_image)
                except Exception as e:
                    logger.error(f"Vision processing failed: {e}")
                    return "图片识别失败了，请稍后再试~"
            return "收到图片了，但视觉识别还没配置~"

        # 普通消息：加入去抖队列
        debounce_kwargs = {"persona_id": resolved_persona_id}
        try:
            debounce_parameters = inspect.signature(debounce.add_message).parameters
        except (TypeError, ValueError):
            debounce_parameters = {}
        if scope_id and "scope_id" in debounce_parameters:
            debounce_kwargs["scope_id"] = scope_id
        await debounce.add_message(
            message.platform, user_id, message.content, **debounce_kwargs,
        )
        return ""

    return _handle_message


async def run_with_adapters(app: AppComponents, platforms: list[str]) -> None:
    """启动多平台适配器模式（委托给 adapters.cli_runner.run_with_adapters）。"""
    from adapters.cli_runner import run_with_adapters as _run_with_adapters

    await _run_with_adapters(app, platforms)

