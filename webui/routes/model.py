"""模型与视觉路由域（纯 HTTP 适配层，业务逻辑在 core.llm.config_service）。"""

from __future__ import annotations

from aiohttp import web
from loguru import logger

from core.llm.config_service import ModelConfigError, ModelConfigService
from core.llm.diagnostics import discover_models
from webui.stores import settings_store
from webui.stores.tts_store import _tts_store


def register(routes, app_components):
    def _service() -> ModelConfigService:
        return ModelConfigService(
            settings_path=settings_store.SETTINGS_PATH,
            tts_store_factory=_tts_store,
        )

    @routes.get("/api/model")
    async def get_model(_request):
        """返回当前模型 + 可用模型列表（含各自的多模态声明与地址）。"""
        try:
            return web.json_response(_service().get_models_overview())
        except Exception as e:
            logger.error(f"WebUI get_model error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/multimodal")
    async def post_model_multimodal(request):
        """设置某个模型的多模态声明（auto / yes / no）。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            result = _service().set_model_multimodal(
                app_components,
                body.get("model"),
                body.get("multimodal", "auto"),
            )
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI post_model_multimodal error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model")
    async def post_model(request):
        """切换默认模型（写 settings.json 并尝试热同步到运行中组件）。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            result = _service().switch_default_model(app_components, body.get("model"))
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI post_model error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/provider")
    async def add_model_provider(request):
        """添加一个新的模型提供商配置到 settings.json。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            result = _service().add_model_provider(app_components, body)
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI add_model_provider error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/vision/config")
    async def get_vision_config(_request):
        return web.json_response(_service().get_vision_config(app_components))

    @routes.post("/api/vision/config")
    async def post_vision_config(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求格式不正确"}, status=400)
        try:
            result = _service().update_vision_config(app_components, body)
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI post_vision_config error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/discover")
    async def discover_model_provider(request):
        """Discover models for the settings page without browser-side API calls."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "message": "请求格式不正确"}, status=400)
        try:
            base_url, api_key = _service().resolve_discover_credentials(body)
        except ModelConfigError as exc:
            payload = exc.extra if exc.extra else {"ok": False, "message": exc.message}
            return web.json_response(payload, status=exc.status)
        result = await discover_models(base_url=base_url, api_key=api_key)
        return web.json_response(result, status=200 if result.get("ok") else 400)

    @routes.get("/api/model/roles")
    async def get_model_roles(_request):
        """返回四个角色的当前分配与模型池（chat / vision / video / tts）。"""
        try:
            return web.json_response(_service().get_model_roles(app_components))
        except Exception as e:
            logger.error(f"WebUI get_model_roles error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/role")
    async def set_model_role(request):
        """把某个模型分配给角色：chat / vision / video / tts。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            result = _service().set_model_role(app_components, body)
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI set_model_role error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.delete("/api/model/{model_key}")
    async def delete_model_provider(request):
        """删除一个模型提供商配置。"""
        model_key = request.match_info["model_key"]
        try:
            result = _service().delete_model_provider(app_components, model_key)
            return web.json_response(result)
        except ModelConfigError as exc:
            return web.json_response({"error": exc.message, **exc.extra}, status=exc.status)
        except Exception as e:
            logger.error(f"WebUI delete_model_provider error: {e}")
            return web.json_response({"error": str(e)}, status=500)
