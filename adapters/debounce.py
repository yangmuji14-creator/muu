"""DebounceManager — 消息去抖模块

多平台消息去抖：按平台 + 用户隔离，自动合并短时间内的连续消息后再处理。
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from adapters.segmenter import MessageSegmenter


def _extract_account_id(user_id: str) -> str | None:
    """Extract account_id from composite user_id without top-level circular imports."""
    try:
        from core.config import parse_uid
        return parse_uid(user_id).get("account_id") or None
    except Exception:
        parts = str(user_id or "").split("::")
        if len(parts) == 3 and parts[0] == "wechat" and parts[1]:
            return parts[1]
        return None


class DebounceState:
    """消息去抖状态（按 user_id 隔离，user_id 已含 platform/account_id）"""

    def __init__(
        self,
        platform: str,
        user_id: str,
        timeout: float,
        pipeline: Any,
        manager: Any,
        persona_id: str,
        scope_id: str | None = None,
        *,
        app: Any = None,  # backward-compat keyword arg (unused)
    ):
        del app
        self.platform = platform
        self.user_id = user_id
        self.timeout = timeout
        self.pipeline = pipeline
        self.manager = manager
        self.persona_id = persona_id
        self.scope_id = scope_id
        self.queue: list[str] = []
        self._timer_task: asyncio.Task | None = None

    async def add(self, text: str) -> None:
        """添加消息到去抖队列"""
        self.queue.append(text)
        await self._reset_timer()

    async def _reset_timer(self) -> None:
        if self._timer_task:
            self._timer_task.cancel()
        self._timer_task = asyncio.create_task(self._debounce_timer())

    async def _debounce_timer(self) -> None:
        try:
            await asyncio.sleep(self.timeout)
            await self.flush()
        except asyncio.CancelledError:
            pass

    async def flush(self) -> None:
        """立即处理队列中所有消息，并分段发送"""
        if not self.queue:
            return
        # 原子换队列：flush 等待 LLM 的数秒里新到的消息会进新队列，
        # 不能在 finally 里无差别 self.queue = [] —— 那会把没处理过的新消息一起吞掉。
        pending, self.queue = self.queue, []
        # 只有当本次 flush 就是被当前定时器触发时才清引用；
        # 外部 flush_all 触发时保留挂起定时器，让它继续负责新队列。
        if self._timer_task is asyncio.current_task():
            self._timer_task = None
        combined = "\n".join(pending)
        try:
            if self.scope_id:
                reply, _ = await self.pipeline.process(
                    self.user_id, combined, self.persona_id, scope_id=self.scope_id,
                )
            else:
                reply, _ = await self.pipeline.process(
                    self.user_id, combined, self.persona_id,
                )
            account_id = _extract_account_id(self.user_id)
            adapter = self.manager.get(self.platform, account_id)
            if adapter:
                await _send_segments(adapter, self.user_id, reply)
        except Exception as e:
            logger.error(
                f"Debounce flush error ({self.platform}/{self.user_id}): {e}"
            )


async def _send_segments(adapter: Any, user_id: str, reply: str) -> None:
    """将回复分段发送，自动控制总段数不超过 6 段"""
    segments = MessageSegmenter.split_bounded(reply)
    if not segments:
        return
    try:
        await MessageSegmenter.send_segments(
            segments,
            lambda seg: adapter.send(user_id, seg),
            fixed_delay=MessageSegmenter.DEFAULT_DELAY_SECONDS,
        )
    except Exception as e:
        logger.error(f"Debounce segment send failed: {e}")


class DebounceManager:
    """统一消息去抖管理器"""

    def __init__(
        self,
        timeout: float,
        pipeline: Any,
        manager: Any = None,
        _legacy_manager: Any = None,
        *,
        app: Any = None,  # backward-compat keyword arg (unused)
    ):
        del app
        # Backward compatibility:
        #   New signature:  DebounceManager(timeout, pipeline, manager)
        #   Old positional: DebounceManager(timeout, pipeline, app, manager)
        #   Old keyword:    DebounceManager(timeout=..., pipeline=..., app=None, manager=...)
        actual_manager = _legacy_manager if _legacy_manager is not None else manager
        self.timeout = timeout
        self.pipeline = pipeline
        self.manager = actual_manager
        self._states: dict[str, DebounceState] = {}

    async def add_message(
        self,
        platform: str,
        user_id: str,
        text: str,
        persona_id: str,
        scope_id: str | None = None,
    ) -> None:
        """添加消息到去抖队列

        Args:
            platform: 来源平台（用于 flush 时查找 adapter）
            user_id: 复合 user_id（含 platform/account_id 信息，如 ``wechat::acc1::wxid``）
            text: 消息文本
            persona_id: 人设 ID（T7 起由 conversation binding 提供，必传）
            scope_id: 绑定会话的人设记忆作用域
        """
        state_key = scope_id or user_id
        if state_key not in self._states:
            self._states[state_key] = DebounceState(
                platform,
                user_id,
                self.timeout,
                self.pipeline,
                self.manager,
                persona_id=persona_id,
                scope_id=scope_id,
            )
        else:
            state = self._states[state_key]
            state.persona_id = persona_id
            state.scope_id = scope_id
        await self._states[state_key].add(text)

    async def flush_all(self) -> None:
        """立即刷新所有队列"""
        for state in self._states.values():
            await state.flush()
