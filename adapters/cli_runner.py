"""Multi-platform CLI runner extracted from ``core/app.py``.

Coordinates AdapterManager startup (CLI + optional WeChat / API adapters),
MCP connection lifecycle, and the interactive CLI loop reusing shared
helpers from ``core.chat.handler``.
"""

from __future__ import annotations

import time
from typing import Any

from loguru import logger

import adapters.cli as _cli_mod
from adapters.api import APIAdapter
from adapters.debounce import DebounceManager
from adapters.manager import AdapterManager
from core.chat.commands import Colors, CommandHandler
from core.chat.display import SessionStats
from core.chat.handler import (
    parse_debounce_seconds,
    print_cli_welcome,
    print_debounce_status,
    stream_cli_turn,
)
from core.config import CONFIG_DIR, DEFAULT_PERSONA_ID, build_memory_scope_uid


def _safe_default_model(registry: Any) -> Any:
    """Resolve the default model from registry without raising on empty config."""
    if registry is None:
        return None
    try:
        available = getattr(registry, "available_models", None)
        if available is not None and not available:
            return None
        return registry.get()
    except Exception:
        return None


async def run_with_adapters(app: Any, platforms: list[str]) -> None:
    """启动多平台适配器模式

    所有平台共享同一个 ChatPipeline，支持消息去抖合并。
    CLI 保留流式输出、命令处理等完整体验。
    """
    from core.app import _build_wechat_adapters, make_message_handler

    manager = AdapterManager()
    # 注入到 AppComponents，供 webui/server.py 的 /api/wechat/* 路由查询真实运行状态
    app.adapter_manager = manager

    # 共享 pipeline（优先 app.pipeline，兼容轻量 mock 的 handler.pipeline）
    pipeline = getattr(app, "pipeline", None) or app.handler.pipeline
    debounce_seconds = parse_debounce_seconds(getattr(app, "advanced_config", None))

    # 统一去抖管理器
    debounce = DebounceManager(max(0.0, debounce_seconds), pipeline, manager)
    if hasattr(app, "debounce_manager"):
        app.debounce_manager = debounce

    # 注册 CLI（始终启用；经模块属性访问以兼容测试 monkeypatch）
    cli = _cli_mod.CLIAdapter()
    manager.register(cli)

    # 注册指定平台
    for platform in platforms:
        if platform == "wechat":
            default_model = _safe_default_model(getattr(app, "registry", None))
            for adapter in _build_wechat_adapters(app.advanced_config):
                adapter._main_model = default_model
                manager.register(adapter, account_id=adapter.account_id)
        elif platform == "api":
            manager.register(APIAdapter())

    # 设置消息处理回调（给 WeChat 等外部平台使用）
    manager.set_message_handler(make_message_handler(app, pipeline, debounce))

    # 启动所有适配器
    await manager.start_all()

    # 连接 MCP Servers
    if getattr(app, "mcp_manager", None):
        connected = await app.mcp_manager.load_and_connect(CONFIG_DIR)
        if connected > 0:
            logger.info(
                f"MCP: {connected} server(s) connected, "
                f"{app.mcp_manager.tools_count} tools available"
            )

    # ---- CLI 用户信息 ----
    user_id = "local_user"
    cli_persona_id = getattr(app.handler, "current_persona_id", DEFAULT_PERSONA_ID)
    cli_scope_id = build_memory_scope_uid(user_id, cli_persona_id, "cli")
    persona = app.persona_loader.get(cli_persona_id)
    persona_name = persona.name if persona else "慕"

    # 会话统计
    stats = SessionStats()
    stats.start_level = int(
        app.unified_storage.get_level(cli_scope_id, persona_id=cli_persona_id)
    )
    last_reply = [""]

    # CLI 斜杠命令处理器（本地处理，不走 pipeline）
    cli_commands = CommandHandler(app.handler)

    active_model = _safe_default_model(getattr(app, "registry", None))
    model_label = getattr(active_model, "model_name", None) or "未配置"
    logger.info(f"多平台模式已启动: {platforms}")
    logger.info(f"模型: {model_label}")
    logger.info(f"人设: {persona_name}")

    # 欢迎语
    print_cli_welcome(persona, stats.start_level, debounce_seconds, default_name="慕")

    # CLI 消息去抖队列
    cli_message_queue: list[str] = []
    last_cli_input_at: float | None = None

    async def _run_cli_turn(text: str, *, clear_spinner: bool = False) -> None:
        await stream_cli_turn(
            pipeline,
            user_id,
            text,
            cli_persona_id,
            persona_name,
            stats,
            last_reply,
            scope_kwargs={"scope_id": cli_scope_id},
            clear_spinner=clear_spinner,
        )

    # ========== 主循环 ==========
    try:
        while True:
            # 计算本次非阻塞读取超时：有待去抖消息时尊重 debounce_seconds，
            # 否则保持短超时以响应退出信号，且绝不传入 <= 0 的超时值。
            if cli_message_queue and debounce_seconds > 0 and last_cli_input_at is not None:
                remaining = debounce_seconds - (time.monotonic() - last_cli_input_at)
                if remaining <= 0:
                    user_input = None
                else:
                    user_input = await cli.get_input(timeout=min(0.5, remaining))
            else:
                user_input = await cli.get_input(timeout=0.5)

            if user_input is not None:
                cli_persona_id = getattr(
                    app.handler, "current_persona_id", DEFAULT_PERSONA_ID
                )
                cli_scope_id = build_memory_scope_uid(user_id, cli_persona_id, "cli")
                persona = app.persona_loader.get(cli_persona_id)
                persona_name = persona.name if persona else "AI"
                if user_input.strip().lower() in ("/quit", "quit"):
                    logger.info("用户请求退出")
                    break

                # 斜杠命令
                if user_input.startswith("/"):
                    previous_persona_id = getattr(
                        app.handler, "current_persona_id", DEFAULT_PERSONA_ID
                    )
                    result = await cli_commands.handle(user_input, user_id, persona_name)
                    if result == "quit":
                        break
                    if result is True:
                        current_persona_id = getattr(
                            app.handler, "current_persona_id", DEFAULT_PERSONA_ID
                        )
                        if current_persona_id != previous_persona_id:
                            if cli_message_queue:
                                cli_message_queue.clear()
                                last_cli_input_at = None
                                print(
                                    f"  {Colors.DIM}已丢弃切换前尚未发送的消息，避免写入新角色会话{Colors.RESET}"
                                )
                        continue

                # 不用去抖
                if debounce_seconds <= 0:
                    stats.message_count += 1
                    await _run_cli_turn(user_input, clear_spinner=False)
                    continue

                # 加入 CLI 去抖队列
                cli_message_queue.append(user_input)
                last_cli_input_at = time.monotonic()
                print_debounce_status(len(cli_message_queue), debounce_seconds)

            else:
                # 超时 — 仅当去抖窗口到期才发送累积的 CLI 消息
                if cli_message_queue and (
                    debounce_seconds <= 0
                    or last_cli_input_at is None
                    or (time.monotonic() - last_cli_input_at) >= debounce_seconds
                ):
                    count = len(cli_message_queue)
                    combined = "\n".join(cli_message_queue)
                    cli_message_queue = []
                    last_cli_input_at = None
                    stats.message_count += count
                    await _run_cli_turn(combined, clear_spinner=True)

    except KeyboardInterrupt:
        pass
    finally:
        # 刷新所有去抖队列并回收后台资源
        try:
            await debounce.flush_all()
        except Exception as e:
            logger.warning(f"Debounce flush_all failed: {e}")
        try:
            await manager.stop_all()
        except Exception as e:
            logger.warning(f"Adapter stop_all failed: {e}")
        if hasattr(pipeline, "shutdown"):
            try:
                await pipeline.shutdown()
            except Exception as e:
                logger.warning(f"Pipeline shutdown failed: {e}")
        if getattr(app, "mcp_manager", None) is not None and hasattr(
            app.mcp_manager, "disconnect_all"
        ):
            try:
                await app.mcp_manager.disconnect_all()
            except Exception as e:
                logger.warning(f"MCP disconnect_all failed: {e}")

        # 退出总结
        stats.end_level = int(
            app.unified_storage.get_level(cli_scope_id, persona_id=cli_persona_id)
        )
        print(stats.summary(persona_name))
        logger.info("所有适配器已停止")


__all__ = ["run_with_adapters"]
