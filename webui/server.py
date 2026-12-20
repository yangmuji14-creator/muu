"""WebUI 服务器：HTTP 应用组装与启动。

所有 11 个纯 HTTP 路由域均在 ``_make_app()`` 中统一注册；共享存储与辅助位于
``webui/stores/``。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import os
from urllib.parse import urlsplit

from loguru import logger

from core.config import CONFIG_DIR, DATA_DIR
from core.multimodal.stickers import StickerService
from webui.moments_poster import MomentsAutoPoster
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
    wechat as wechat_routes,
)
from webui.stores.common import (
    AVATAR_DIR,
    STATIC_DIR,
    get_pipeline,
    migrate_legacy_web_user,
)
from webui.stores.mcp_config import _seed_default_mcp_config
from webui.stores.moments_store import (
    _load_moments,
    _moment_now_iso,
    _new_moment_id,
    _save_moments,
)
from webui.stores.settings_store import (
    _installation_id,
    _load_settings,
    _migrate_existing_secrets,
)
from webui.stores.wechat_accounts import _autostart_wechat_adapters

ROUTE_MODULES = (
    system_routes,
    bootstrap_routes,
    model_routes,
    memory_routes,
    chat_routes,
    persona_routes,
    wechat_routes,
    moments_routes,
    plugins_routes,
    voice_routes,
    mcp_routes,
)


def _web_auth_config(host: str) -> tuple[str, str] | None:
    """Require credentials whenever the server binds beyond loopback."""
    normalized_host = host.strip("[]").lower()
    try:
        is_loopback = ipaddress.ip_address(normalized_host).is_loopback
    except ValueError:
        is_loopback = normalized_host == "localhost"
    if is_loopback:
        return None

    username = os.getenv("MU_WEB_AUTH_USER", "")
    password = os.getenv("MU_WEB_AUTH_PASSWORD", "")
    if not username or not password:
        raise RuntimeError(
            "WebUI non-loopback binding requires MU_WEB_AUTH_USER and "
            "MU_WEB_AUTH_PASSWORD"
        )
    if len(password) < 16:
        raise RuntimeError(
            "MU_WEB_AUTH_PASSWORD must contain at least 16 characters "
            "for non-loopback WebUI binding"
        )
    return username, password


def _web_auth_middleware(host: str):
    credentials = _web_auth_config(host)
    if credentials is None:
        return None

    from aiohttp import BasicAuth, web

    @web.middleware
    async def auth_middleware(request, handler):
        try:
            supplied = BasicAuth.decode(
                request.headers.get("Authorization", ""), encoding="utf-8"
            )
        except (ValueError, UnicodeDecodeError):
            supplied = None
        valid = supplied is not None and hmac.compare_digest(
            supplied.login.encode("utf-8"), credentials[0].encode("utf-8")
        ) and hmac.compare_digest(
            supplied.password.encode("utf-8"), credentials[1].encode("utf-8")
        )
        if not valid:
            return web.Response(
                status=401,
                text="Authentication required",
                headers={
                    "WWW-Authenticate": 'Basic realm="Cyber Companion", charset="UTF-8"'
                },
            )
        return await handler(request)

    return auth_middleware


_CSRF_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _normalize_origin(origin: str) -> tuple[str, str, int] | None:
    """Normalize an Origin/URL string into (scheme, hostname, port) for comparison."""
    raw = (origin or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if not scheme or not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
        else:
            return None
    return (scheme, hostname, port)


def _allowed_csrf_origins() -> tuple[set[tuple[str, str, int]], set[str]]:
    """Parse optional comma-separated MU_WEB_ALLOWED_ORIGINS env var."""
    raw = os.getenv("MU_WEB_ALLOWED_ORIGINS", "")
    tuples: set[tuple[str, str, int]] = set()
    literals: set[str] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        literals.add(item.lower().rstrip("/"))
        norm = _normalize_origin(item)
        if norm is not None:
            tuples.add(norm)
    return tuples, literals


def _csrf_middleware():
    """Basic CSRF protection for state-changing requests.

    Only inspects Sec-Fetch-Site and Origin on non-safe methods (POST/PUT/PATCH/DELETE):
    - Rejects Sec-Fetch-Site: cross-site with 403.
    - Rejects Origin headers that do not match the request origin (or MU_WEB_ALLOWED_ORIGINS) with 403.
    - Allows requests without Origin/Sec-Fetch-Site (local curl/scripts/tests).
    - Never rejects based on Host or Content-Type headers.
    """
    from aiohttp import web

    @web.middleware
    async def csrf_middleware(request, handler):
        if request.method.upper() not in _CSRF_UNSAFE_METHODS:
            return await handler(request)

        sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site":
            return web.json_response(
                {"error": "Cross-site request forbidden"}, status=403
            )

        origin = (request.headers.get("Origin") or "").strip()
        if origin:
            origin_norm = _normalize_origin(origin)
            req_norm = _normalize_origin(f"{request.scheme}://{request.host}")
            allowed_tuples, allowed_literals = _allowed_csrf_origins()
            origin_literal = origin.lower().rstrip("/")
            same_origin = (
                origin_norm is not None
                and req_norm is not None
                and origin_norm == req_norm
            )
            explicitly_allowed = (
                (origin_norm is not None and origin_norm in allowed_tuples)
                or origin_literal in allowed_literals
            )
            if not (same_origin or explicitly_allowed):
                return web.json_response(
                    {"error": "Origin not allowed"}, status=403
                )

        return await handler(request)

    return csrf_middleware


def _make_app(app_components, host: str | None = None):
    from aiohttp import web

    try:
        _migrate_existing_secrets()
    except Exception as exc:
        logger.warning("Secret migration skipped: {}", exc)

    routes = web.RouteTableDef()
    sticker_service = getattr(app_components, "sticker_service", None)
    if sticker_service is None:
        sticker_service = StickerService(
            DATA_DIR, STATIC_DIR / "stickers" / "pawzochat-default",
        )
        app_components.sticker_service = sticker_service

    pipeline = get_pipeline(app_components)
    if pipeline is not None:
        try:
            pipeline._sticker_service = sticker_service
        except AttributeError:
            pass

    for route_module in ROUTE_MODULES:
        route_module.register(routes, app_components)

    @web.middleware
    async def friendly_error_middleware(request, handler):
        """Keep technical exception details in logs and out of user responses."""
        try:
            response = await handler(request)
        except web.HTTPException:
            raise
        except Exception as e:
            logger.exception(f"Unhandled WebUI error on {request.method} {request.path}: {e}")
            return web.json_response(
                {"error": "服务暂时无法完成操作，请稍后重试"}, status=500,
            )
        if response.status >= 500 and response.content_type == "application/json":
            message = "功能暂时不可用，请稍后重试" if response.status == 503 else "服务暂时无法完成操作，请稍后重试"
            return web.json_response({"error": message}, status=response.status)
        return response

    host = host or os.getenv("MU_WEB_HOST") or os.getenv("CC_WEB_HOST", "127.0.0.1")
    auth_middleware = _web_auth_middleware(host)
    middlewares = [friendly_error_middleware]
    if auth_middleware is not None:
        middlewares.append(auth_middleware)
    middlewares.append(_csrf_middleware())

    aio_app = web.Application(
        client_max_size=512 * 1024 * 1024,
        middlewares=middlewares,
    )
    aio_app.add_routes(routes)
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    aio_app.router.add_static("/avatars", AVATAR_DIR, name="avatars")
    attachments_dir = DATA_DIR / "attachments"
    attachments_dir.mkdir(parents=True, exist_ok=True)
    aio_app.router.add_static("/attachments", attachments_dir, name="attachments")
    if STATIC_DIR.exists():
        aio_app.router.add_static("/static/", STATIC_DIR, name="static")

    async def legacy_v2_redirect(_request):
        raise web.HTTPFound("/")

    aio_app.router.add_get("/v2", legacy_v2_redirect)
    aio_app.router.add_get("/v2/", legacy_v2_redirect)

    try:
        migrate_legacy_web_user(
            getattr(app_components, "conversation_store", None), DATA_DIR
        )
    except Exception as e:
        logger.warning(f"T13 legacy migration failed: {e}")

    return aio_app


async def run_web(app_components, host: str = "127.0.0.1", port: int = 8000) -> None:
    """启动网页服务（阻塞直到取消）。"""
    from aiohttp import web

    _web_auth_config(host)
    _seed_default_mcp_config()

    if getattr(app_components, "adapter_manager", None) is None:
        from adapters import AdapterManager
        app_components.adapter_manager = AdapterManager()

    adapter_manager = app_components.adapter_manager
    if not getattr(adapter_manager, "_message_handler", None):
        try:
            from adapters.debounce import DebounceManager
            from core.app import make_message_handler
            pipeline = get_pipeline(app_components)
            debounce_seconds = app_components.advanced_config.get("debounce_seconds", 3)
            debounce = DebounceManager(debounce_seconds, pipeline, app_components, adapter_manager)
            app_components.debounce_manager = debounce
            handler = make_message_handler(app_components, pipeline, debounce)
            adapter_manager.set_message_handler(handler)
            logger.info("WebUI: injected message handler + DebounceManager for adapters")
        except Exception as e:
            logger.warning(f"WebUI: inject message handler failed: {e}")

    aio_app = _make_app(app_components, host=host)
    web_runner = web.AppRunner(aio_app)
    await web_runner.setup()
    site = web.TCPSite(web_runner, host, port)
    await site.start()

    moments_poster_task: asyncio.Task | None = None
    try:
        mcp = getattr(app_components, "mcp_manager", None)
        if mcp is not None:
            try:
                connected = await mcp.load_and_connect(CONFIG_DIR)
                if connected:
                    logger.info(f"WebUI: MCP {connected} server(s) connected")
            except Exception as e:
                logger.warning(f"WebUI: MCP connect failed: {e}")

        try:
            await _autostart_wechat_adapters(app_components)
        except Exception as e:
            logger.warning(f"WebUI: wechat autostart failed: {e}")

        try:
            if getattr(app_components, "moments_poster", None) is None:
                def _moment_saver(moment: dict) -> dict:
                    now = _moment_now_iso()
                    record = {
                        "id": _new_moment_id(),
                        "author": moment.get("author", "") or "user",
                        "timestamp": now,
                        "text": (moment.get("text") or "").strip(),
                        "likes": [],
                        "replies": [],
                        "auto": bool(moment.get("auto")),
                    }
                    moments = _load_moments()
                    moments.insert(0, record)
                    _save_moments(moments)
                    return record

                def _moment_poster_persona_name(persona_id: str) -> str:
                    loader = getattr(app_components, "persona_loader", None)
                    if loader is None:
                        return ""
                    try:
                        p = loader.get(persona_id)
                        return getattr(p, "name", "") or ""
                    except Exception:
                        return ""

                _llm = getattr(getattr(app_components, "registry", None), "get", lambda: None)()
                poster_gen = None
                if _llm is not None and hasattr(_llm, "chat"):
                    async def _gen(
                        system_prompt: str,
                        user_prompt: str,
                        max_tokens: int = 400,
                        temperature: float = 0.95,
                    ) -> str:
                        resp = await _llm.chat(
                            messages=[{"role": "user", "content": user_prompt}],
                            system_prompt=system_prompt,
                            max_tokens=max_tokens,
                            temperature=temperature,
                        )
                        return getattr(resp, "content", "") or ""
                    poster_gen = _gen

                def _moment_state(persona_id: str) -> str:
                    parts: list[str] = []
                    mood_engine = getattr(app_components, "mood_manager", None)
                    if mood_engine is not None and persona_id:
                        try:
                            mood = mood_engine.get_mood(f"web::{persona_id}")
                        except Exception:
                            mood = None
                        if mood is not None:
                            energy = getattr(mood, "energy", 0.5) or 0.0
                            valence = getattr(mood, "valence", 0.0) or 0.0
                            if energy < 0.35:
                                parts.append("这会儿有点累，提不起劲")
                            elif energy > 0.75:
                                parts.append("精力挺好")
                            if valence <= -0.3:
                                parts.append("心情有点低")
                            elif valence >= 0.3:
                                parts.append("心情不错")
                    return "；".join(parts)

                poster = MomentsAutoPoster(
                    saver=_moment_saver,
                    get_settings=_load_settings,
                    generate_fn=poster_gen,
                    persona_name_fn=_moment_poster_persona_name,
                    state_fn=_moment_state,
                )
                app_components.moments_poster = poster
                moments_poster_task = asyncio.get_running_loop().create_task(poster.run())
                app_components.moments_poster_task = moments_poster_task
                logger.info("WebUI: moments auto-poster started")
        except Exception as e:
            logger.warning(f"WebUI: moments auto-poster start failed: {e}")

        try:
            from core.proactive_runner import ProactiveRunner
            from core.runtime import event_bus

            async def _deliver_proactive(target, text: str) -> bool:
                memory_uid = target.scope_id or target.user_id

                if target.platform == "wechat":
                    mgr = getattr(app_components, "adapter_manager", None)
                    adapter = mgr.get("wechat", target.account_id) if mgr else None
                    if adapter is None:
                        logger.info(
                            f"Proactive: no wechat adapter for {target.account_id!r}, "
                            f"message dropped (not persisted)"
                        )
                        return False
                    sent = await adapter.send(target.user_id, text)
                    if not sent:
                        logger.warning(
                            f"Proactive: wechat send failed for {target.user_id}, "
                            f"message dropped (not persisted)"
                        )
                        return False
                    try:
                        app_components.chat_history.add_message(
                            memory_uid, "assistant", text,
                            platform=target.platform,
                            persona_id=target.persona_id,
                            account_id=target.account_id,
                        )
                    except Exception as e:
                        logger.warning(f"Proactive: persist-after-send failed: {e}")
                    return True

                try:
                    app_components.chat_history.add_message(
                        memory_uid, "assistant", text,
                        platform=target.platform,
                        persona_id=target.persona_id,
                        account_id=target.account_id,
                    )
                except Exception as e:
                    logger.warning(f"Proactive: persist failed for {memory_uid}: {e}")
                    return False
                event_bus.publish_history_changed(memory_uid, source="proactive")
                return True

            from core.emotion.internal_source import InternalMoodSource
            from core.runtime.vitality_monitor import VitalityMonitor
            internal_source = InternalMoodSource(
                mood_engine=app_components.mood_manager,
                open_loop=app_components.open_loop,
                chat_history=app_components.chat_history,
            )
            vitality_monitor = VitalityMonitor(
                memory_manager=app_components.memory_mgr,
                chat_history=app_components.chat_history,
            )

            proactive_runner = ProactiveRunner(
                proactive=app_components.proactive,
                conversation_store=app_components.conversation_store,
                chat_history=app_components.chat_history,
                advanced_config=getattr(app_components, "advanced_config", {}) or {},
                deliver=_deliver_proactive,
                tick_seconds=int(
                    (getattr(app_components, "advanced_config", {}) or {})
                    .get("proactive_tick_seconds", 120)
                ),
                quiet_minutes=int(
                    (getattr(app_components, "advanced_config", {}) or {})
                    .get("proactive_quiet_minutes", 15)
                ),
                internal_source=internal_source,
                vitality_monitor=vitality_monitor,
            )
            app_components.proactive_runner = proactive_runner
            proactive_runner.start()
        except Exception as e:
            logger.warning(f"WebUI: proactive runner start failed: {e}")

        url = f"http://{host}:{port}"
        print(f"\n  🌐 网页端已启动：{url}")
        print("  浏览器打开上面的地址即可对话 + 调参")
        print("  按 Ctrl+C 停止\n")
        logger.info(f"WebUI running on {url}")
        logger.info(f"慕 · 浮灯 {_installation_id()} · 夜航中")

        await asyncio.Event().wait()
    finally:
        proactive_runner = getattr(app_components, "proactive_runner", None)
        if proactive_runner is not None:
            try:
                await proactive_runner.stop()
            except Exception as e:
                logger.warning(f"WebUI: proactive runner stop failed: {e}")
        poster = getattr(app_components, "moments_poster", None)
        if poster is not None and hasattr(poster, "stop"):
            try:
                poster.stop()
            except Exception as e:
                logger.warning(f"WebUI: moments poster stop failed: {e}")
        if moments_poster_task is not None:
            if not moments_poster_task.done():
                moments_poster_task.cancel()
            try:
                await moments_poster_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"WebUI: moments poster task cleanup failed: {e}")
        adapter_manager = getattr(app_components, "adapter_manager", None)
        if adapter_manager is not None:
            try:
                await adapter_manager.stop_all()
            except Exception as e:
                logger.warning(f"WebUI: adapter stop_all failed: {e}")
        mcp = getattr(app_components, "mcp_manager", None)
        if mcp is not None and hasattr(mcp, "disconnect_all"):
            try:
                await mcp.disconnect_all()
            except Exception as e:
                logger.warning(f"WebUI: MCP disconnect_all failed: {e}")
        pipeline = get_pipeline(app_components)
        if pipeline is not None and hasattr(pipeline, "shutdown"):
            try:
                await pipeline.shutdown()
            except Exception as e:
                logger.warning(f"WebUI: pipeline shutdown failed: {e}")
        await web_runner.cleanup()
