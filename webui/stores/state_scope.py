"""会话身份与状态作用域解析（所有路由共用的"这是谁"层）。

这一层回答两个问题：
1. 这个请求对应哪个身份（user_id）？—— 由 conversation binding 决定，
   客户端传值只能核对、不能指定（防伪造，见 ``_guard_client_identity``）。
2. 这个身份的状态存哪里（scope）？—— 网页端按「角色」而不是「会话」隔离，
   ``user_id`` 本身就是作用域。
"""

from __future__ import annotations

import inspect

from loguru import logger

from core.chat.scope_registry import ScopeExecutionRegistry
from core.config import (
    build_api_uid,
    build_cli_uid,
    build_web_uid,
    build_wechat_uid,
)

# DEPRECATED (T9): 所有 user_id 解析应走 _resolve_user_id_from_conversation。
# 此常量仅作为 helper 内部 "无 conversation_id 且无 persona_id" 时的兜底。
WEB_USER_ID = "web_user"

# S6.2: per-scope execution serialization + request idempotency. Module-level
# so it survives across requests; AppComponents may override with its own.
_default_scope_registry = ScopeExecutionRegistry()


def _scope_registry(app_components) -> ScopeExecutionRegistry:
    """Resolve the scope registry beside app components (testable override)."""
    custom = getattr(app_components, "scope_registry", None)
    return custom if custom is not None else _default_scope_registry


class _ConversationNotFound(Exception):
    """conversation_id 提供但 store 中找不到对应 binding。
    调用方应返回 404。"""


def _user_id_from_binding(binding) -> str:
    """从 ConversationBinding 推导 user_id（按 platform 分发）。"""
    platform = binding.platform
    if platform == "wechat":
        return build_wechat_uid(binding.account_id, binding.contact_id)
    if platform == "web":
        return build_web_uid(binding.persona_id)
    if platform == "cli":
        return build_cli_uid()
    if platform == "api":
        return build_api_uid(binding.contact_id)
    logger.warning(f"WebUI: unknown platform {platform!r}, falling back to web uid")
    return build_web_uid(binding.persona_id)


def _storage_user_id_from_binding(binding) -> str:
    """推导 binding 对应的实际存储 user_id（兼容 T13 legacy web:default -> web_user）。"""
    if (
        binding.platform == "web"
        and binding.account_id == ""
        and binding.contact_id == "default"
    ):
        return WEB_USER_ID
    return _user_id_from_binding(binding)


def _effective_scope(scope_id: str | None, user_id: str) -> str:
    """Return a non-empty scope key for per-scope locking, dedup, and pending state."""
    return scope_id or user_id


def _resolve_user_id_from_conversation(
    conversation_id: str | None,
    app_components,
    fallback_persona_id: str | None = None,
) -> tuple[str, str | None, str | None]:
    """把 conversation_id 解析为 user_id。

    返回 (user_id, conversation_id_or_None, persona_id_or_None)。
    """
    if not conversation_id:
        if fallback_persona_id:
            return build_web_uid(fallback_persona_id), None, None
        return WEB_USER_ID, None, None

    store = getattr(app_components, "conversation_store", None)
    if store is None:
        raise _ConversationNotFound("conversation_store unavailable")
    binding = store.get(conversation_id)
    if binding is None:
        raise _ConversationNotFound(conversation_id)

    return _storage_user_id_from_binding(binding), conversation_id, binding.persona_id


def _memory_scope_from_conversation(
    conversation_id: str | None,
    app_components,
    user_id: str,
    persona_id: str | None,
) -> str | None:
    """返回状态隔离键 —— 网页端按「角色」而不是「会话」。

    返回 None 让调用方回落到 ``user_id``。
    """
    return None


def _resolve_scoped_user_id(
    conversation_id: str | None,
    app_components,
    fallback_persona_id: str | None = None,
) -> tuple[str, str | None, str | None]:
    """Resolve a binding and return the user-facing storage scope."""
    user_id, resolved_conversation, persona_id = _resolve_user_id_from_conversation(
        conversation_id, app_components, fallback_persona_id=fallback_persona_id,
    )
    scoped = _memory_scope_from_conversation(
        resolved_conversation, app_components, user_id, persona_id,
    )
    return scoped or user_id, resolved_conversation, persona_id


def _scope_kwargs(pipeline, scope_id: str | None) -> dict:
    """Pass scope_id only to pipeline implementations that support it."""
    if not scope_id:
        return {}
    try:
        parameters = inspect.signature(pipeline.process).parameters
    except (AttributeError, TypeError, ValueError):
        return {}
    return {"scope_id": scope_id} if "scope_id" in parameters else {}


def _guard_client_identity(client_user_id, resolved, *, where):
    """Reject a client-supplied user_id that tries to override the resolved identity."""
    if isinstance(client_user_id, str):
        client_user_id = client_user_id.strip()
    if client_user_id is not None and client_user_id != "" and client_user_id != resolved:
        from aiohttp import web
        logger.warning(f"{where}: rejecting forged user_id={client_user_id!r} (resolved={resolved!r})")
        return web.json_response(
            {"error": f"{where}: user_id does not match the bound conversation identity"},
            status=403,
        )
    return None
