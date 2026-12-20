"""ChatHandler — 聊天主循环

管理终端聊天会话：输入线程、消息去抖、流式输出、spinner动画、退出总结。

用法:
    handler = ChatHandler(registry, memory_mgr, persona_loader, chat_history,
                          llm_emotion_analyzer, relationship_tracker, proactive, config)
    asyncio.run(handler.run())
"""

import asyncio
import inspect
import queue
import threading

from loguru import logger

from core.chat.commands import Colors, CommandHandler
from core.config import DEFAULT_PERSONA_ID, build_memory_scope_uid, parse_uid
from core.chat.pipeline import ChatPipeline
from core.dialogue import DialogueThinker
from core.dialogue.topic_tracker import TopicTracker
import core.chat.display as _display
from core.chat.display import (
    spinner_task, print_reply_token, print_reply_segmented,
    print_rel_change, get_welcome_message, SessionStats,
)


# ========== 共享 CLI 辅助函数（ChatHandler 与 adapters/cli_runner 共用）==========

def parse_debounce_seconds(config: dict | None, default: float = 3.0) -> float:
    """Safely parse debounce_seconds from config dict."""
    try:
        raw = (config or {}).get("debounce_seconds", default)
        return float(default if raw is None else raw)
    except (TypeError, ValueError):
        return default


def print_cli_welcome(persona, start_level: int, debounce_seconds: float, *, default_name: str = "慕") -> str:
    """Print CLI welcome banner and return display persona name."""
    persona_name = persona.name if persona else default_name
    welcome = _display.get_welcome_message(persona, start_level)
    print(f"\n{Colors.MAGENTA}{persona_name}:{Colors.RESET} {welcome}")
    print(f"{Colors.DIM}输入 /help 查看可用命令{Colors.RESET}")
    if debounce_seconds > 0:
        print(f"{Colors.DIM}消息累积: 输入后 {debounce_seconds} 秒内可继续输入，合并后一起发送{Colors.RESET}")
    print()
    return persona_name


def print_debounce_status(count: int, debounce_seconds: float) -> None:
    """Print feedback when a CLI message is queued in debounce mode."""
    if count == 1:
        print(f"  {Colors.DIM}⏳ 等待更多消息...（{debounce_seconds} 秒后发送）{Colors.RESET}", flush=True)
    else:
        print(f"  {Colors.DIM}✓ 已收集 {count} 条消息，继续输入或等待发送{Colors.RESET}", flush=True)


async def stream_cli_turn(
    pipeline,
    user_id: str,
    text: str,
    persona_id: str,
    persona_name: str,
    stats: SessionStats,
    last_reply: list[str],
    *,
    scope_kwargs: dict | None = None,
    clear_spinner: bool = False,
    segmented_config: dict | None = None,
) -> int:
    """Execute one CLI pipeline turn with spinner animation and streaming tokens."""
    first_token = [True]
    spinner_stop = asyncio.Event()

    def _on_token(token: str):
        last_reply[0] += token
        if first_token[0]:
            spinner_stop.set()
            if clear_spinner:
                print(f"\r{' ' * 50}\r", end="", flush=True)
            _display.print_reply_token(persona_name, token, True)
            first_token[0] = False
        else:
            _display.print_reply_token(persona_name, token, False)

    spinner = asyncio.create_task(_display.spinner_task(spinner_stop, persona_name))
    try:
        reply, rel_level = await pipeline.process(
            user_id,
            text,
            persona_id,
            on_token=_on_token,
            **(scope_kwargs or {}),
        )
    finally:
        if not spinner_stop.is_set():
            spinner_stop.set()
        spinner.cancel()
        try:
            await spinner
        except asyncio.CancelledError:
            pass

    stats.end_level = rel_level
    if first_token[0]:
        if segmented_config is not None:
            await _display.print_reply_segmented(persona_name, reply, segmented_config)
        else:
            print(f"\n{Colors.MAGENTA}{persona_name}:{Colors.RESET} {reply}")
    else:
        print()

    _display.print_rel_change(rel_level)
    last_reply[0] = ""
    return rel_level


# ========== ChatHandler ==========

class ChatHandler:
    """聊天会话管理器：输入、输出、状态、生命周期"""

    def __init__(self, registry, memory_mgr, persona_loader, personality_engine,
                 chat_history, llm_emotion_analyzer,
                 proactive, mood_manager, config: dict,
                 tool_registry=None, open_loop=None, identity=None, life_summary=None,
                 relationship_tracker=None, affection_storage=None,
                 brain=None, mcp_manager=None, vision_manager=None):
        self._registry = registry
        self.memory_mgr = memory_mgr
        self.persona_loader = persona_loader
        self._personality_engine = personality_engine
        self.chat_history = chat_history
        self._llm_emotion_analyzer = llm_emotion_analyzer
        self.relationship_tracker = relationship_tracker
        self._proactive = proactive
        self._mood_manager = mood_manager
        self._tool_registry = tool_registry
        self.config = config
        self._open_loop = open_loop
        self._identity = identity
        self._life_summary = life_summary
        self._affection_storage = affection_storage
        self._brain = brain
        self._mcp_manager = mcp_manager
        self._vision_manager = vision_manager
        self._app = None

        # 当前人设 ID
        self.current_persona_id = DEFAULT_PERSONA_ID

        # 构建子组件
        llm = registry.get() if registry.available_models else None

        # v3.5 新组件
        dialogue_thinker = DialogueThinker(llm=llm) if llm else None
        topic_tracker = TopicTracker() if llm else None

        self.pipeline = ChatPipeline(
            llm, memory_mgr, persona_loader, personality_engine, chat_history,
            llm_emotion_analyzer, relationship_tracker, self._mood_manager, config,
            dialogue_thinker=dialogue_thinker,
            topic_tracker=topic_tracker,
            tool_registry=tool_registry,
            open_loop=open_loop,
            identity=identity,
            life_summary=life_summary,
            affection_storage=affection_storage,
            brain=brain,
        )
        # 挂载 MCP Manager 到 pipeline（用于工具调用）
        self.pipeline._mcp_manager = mcp_manager
        self.commands = CommandHandler(self)

    def activate_default_model(self, app=None):
        """Apply a newly configured registry default to live components."""
        target_app = app if app is not None else getattr(self, "_app", None)
        if target_app is not None and hasattr(target_app, "refresh_active_llm"):
            return target_app.refresh_active_llm()

        llm = None
        if self._registry is not None:
            available = getattr(self._registry, "available_models", None)
            if available is None or available:
                try:
                    llm = self._registry.get()
                except (ValueError, KeyError):
                    llm = None

        self.pipeline.set_llm(llm)

        if self._llm_emotion_analyzer is not None and hasattr(self._llm_emotion_analyzer, "set_llm"):
            self._llm_emotion_analyzer.set_llm(llm)

        if self.memory_mgr is not None and hasattr(self.memory_mgr, "set_llm"):
            self.memory_mgr.set_llm(llm)

        if self._vision_manager is not None:
            if hasattr(self._vision_manager, "update_main_model"):
                self._vision_manager.update_main_model(llm)
            else:
                self._vision_manager._main_model = llm
            if llm is not None and hasattr(self._vision_manager, "set_multimodal_declared"):
                declared = getattr(llm, "multimodal_declared", None)
                if declared is not None:
                    self._vision_manager.set_multimodal_declared(declared)

        if self._life_summary is not None and hasattr(self._life_summary, "configure_diary_generation"):
            existing_mem = getattr(self._life_summary, "_memory_mgr", None)
            existing_mood = getattr(self._life_summary, "_mood_engine", None)
            self._life_summary.configure_diary_generation(
                llm=llm,
                persona_loader=self.persona_loader,
                memory_mgr=existing_mem if existing_mem is not None else self.memory_mgr,
                mood_engine=existing_mood if existing_mood is not None else self._mood_manager,
            )

        if self._proactive is not None:
            if llm is not None:
                async def _generate(system_prompt: str, user_prompt: str,
                                    max_tokens: int = 200, temperature: float = 0.95) -> str:
                    response = await llm.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                    return response.content
                self._proactive.set_llm_generator(_generate)
            else:
                self._proactive.set_llm_generator(None)

        if target_app is not None:
            poster = getattr(target_app, "moments_poster", None)
            if poster is not None:
                if llm is not None and hasattr(llm, "chat"):
                    async def _poster_generate(system_prompt: str, user_prompt: str,
                                               max_tokens: int = 400, temperature: float = 0.95) -> str:
                        resp = await llm.chat(
                            messages=[{"role": "user", "content": user_prompt}],
                            system_prompt=system_prompt,
                            max_tokens=max_tokens,
                            temperature=temperature,
                        )
                        return getattr(resp, "content", "") or ""
                    poster._generate_fn = _poster_generate
                else:
                    poster._generate_fn = None

            adapter_manager = getattr(target_app, "adapter_manager", None)
            if adapter_manager is not None:
                if hasattr(adapter_manager, "list_adapters"):
                    adapters = adapter_manager.list_adapters()
                else:
                    adapters = list(getattr(adapter_manager, "_adapters", {}).values())
                for adapter in adapters:
                    if hasattr(adapter, "_main_model"):
                        adapter._main_model = llm

        return llm

    # ---- 内部 ----

    def get_memory_scope_id(
        self,
        user_id: str,
        persona_id: str | None = None,
    ) -> str:
        """Return the isolated state key for the current CLI conversation."""
        return build_memory_scope_uid(
            user_id, persona_id or self.current_persona_id, "cli",
        )

    def _scope_kwargs(self, user_id: str) -> dict:
        """Return the CLI persona scope for compatible pipeline versions."""
        scope_id = self.get_memory_scope_id(user_id)
        try:
            parameters = inspect.signature(self.pipeline.process).parameters
        except (TypeError, ValueError):
            parameters = {}
        return {"scope_id": scope_id} if "scope_id" in parameters else {}

    async def _process_and_respond(
        self,
        user_id: str,
        text: str,
        persona_name: str,
        stats: SessionStats,
        last_reply: list[str],
        *,
        clear_spinner: bool = False,
    ) -> None:
        """处理用户输入并流式输出 AI 回复"""
        await stream_cli_turn(
            self.pipeline,
            user_id,
            text,
            self.current_persona_id,
            persona_name,
            stats,
            last_reply,
            scope_kwargs=self._scope_kwargs(user_id),
            clear_spinner=clear_spinner,
            segmented_config=self.config,
        )

    # ---- 主入口 ----

    async def run(self):
        """启动聊天循环"""
        persona = self.persona_loader.get(self.current_persona_id)
        debounce_seconds = parse_debounce_seconds(self.config)
        poll_timeout = debounce_seconds if debounce_seconds > 0 else 1.0
        user_id = "local_user"

        if not self._registry.available_models:
            logger.error("没有可用的模型！请先运行: python main.py setup")
            return

        # 会话统计
        stats = SessionStats()
        stats.start_level = int(self._affection_storage.get_level(
            self.get_memory_scope_id(user_id), persona_id=self.current_persona_id,
        )) if self._affection_storage else 50
        last_reply = [""]

        persona_name = persona.name if persona else "小雨"
        logger.info(f"模型: {self._registry.get().model_name}")
        logger.info(f"人设: {persona_name}")

        # 欢迎语
        print_cli_welcome(persona, stats.start_level, debounce_seconds, default_name="小雨")

        # 输入队列
        message_queue: list[str] = []
        input_q: queue.Queue[str | None] = queue.Queue()

        def _input_reader():
            """独立线程：持续读取用户输入"""
            while True:
                try:
                    line = input(f"{Colors.CYAN}你:{Colors.RESET} ").strip()
                    if not line:
                        continue
                    input_q.put(line)
                except (EOFError, KeyboardInterrupt):
                    input_q.put(None)
                    break

        input_thread = threading.Thread(target=_input_reader, daemon=True)
        input_thread.start()

        try:
            loop = asyncio.get_running_loop()
            while True:
                try:
                    user_input = await loop.run_in_executor(
                        None, lambda: input_q.get(timeout=poll_timeout)
                    )
                except (queue.Empty, Exception) as e:
                    if not isinstance(e, queue.Empty):
                        raise

                    # 超时 — 检查主动消息或发送累积消息
                    if not message_queue:
                        scope_id = self.get_memory_scope_id(user_id)
                        trigger_type = self._proactive.check_proactive_messages(
                            user_id, self.current_persona_id, scope_id,
                        )
                        if trigger_type:
                            persona_obj = self.persona_loader.get(self.current_persona_id)
                            p_name = persona_obj.name if persona_obj else "AI"
                            # LLM 异步生成消息内容
                            proactive_msg = await self._proactive.generate_message(
                                trigger_type, user_id, self.current_persona_id,
                                scope_id,
                            )
                            if proactive_msg:
                                print(f"\n{Colors.YELLOW}💌 {p_name} 主动找你：{Colors.RESET}")
                                print(f"{Colors.MAGENTA}{p_name}:{Colors.RESET} {proactive_msg}")
                                print(f"{Colors.DIM}（AI 主动消息，无需回复~）{Colors.RESET}\n")
                        continue

                    # 发送累积消息
                    count = len(message_queue)
                    combined = "\n".join(message_queue)
                    message_queue = []
                    stats.message_count += count

                    await self._process_and_respond(
                        user_id, combined, persona_name, stats, last_reply,
                        clear_spinner=True,
                    )
                    continue

                # 收到输入
                if user_input is None or user_input.lower() in ("quit", "/quit"):
                    break

                # 斜杠命令
                if user_input.startswith("/"):
                    previous_persona_id = self.current_persona_id
                    result = await self.commands.handle(
                        user_input, user_id, persona_name
                    )
                    if result == "quit":
                        break
                    if result is True:
                        if self.current_persona_id != previous_persona_id:
                            if message_queue:
                                message_queue.clear()
                                print(
                                    f"  {Colors.DIM}已丢弃切换前尚未发送的消息，避免写入新角色会话{Colors.RESET}"
                                )
                            persona = self.persona_loader.get(self.current_persona_id)
                            persona_name = persona.name if persona else "AI"
                            stats.start_level = int(self._affection_storage.get_level(
                                self.get_memory_scope_id(user_id),
                                persona_id=self.current_persona_id,
                            )) if self._affection_storage else 50
                        continue

                # 不用去抖
                if debounce_seconds <= 0:
                    stats.message_count += 1
                    await self._process_and_respond(
                        user_id, user_input, persona_name, stats, last_reply,
                    )
                    continue

                # 加入消息队列（去抖模式）
                message_queue.append(user_input)
                print_debounce_status(len(message_queue), debounce_seconds)

        except asyncio.CancelledError:
            if last_reply[0]:
                parsed_uid = parse_uid(user_id)
                self.chat_history.add_message(
                    self.get_memory_scope_id(user_id), "assistant", last_reply[0],
                    platform=parsed_uid["platform"],
                    persona_id=self.current_persona_id,
                    account_id=parsed_uid["account_id"],
                )
                print(f"\n{Colors.DIM}（已保存部分回复）{Colors.RESET}")
            raise
        finally:
            input_q.put(None)

        # 退出总结
        stats.end_level = int(self._affection_storage.get_level(
            self.get_memory_scope_id(user_id), persona_id=self.current_persona_id,
        )) if self._affection_storage else 50
        print(stats.summary(persona_name))
