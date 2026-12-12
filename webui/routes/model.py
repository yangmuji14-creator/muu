"""模型与视觉路由域（模块化拆分，行为等价搬移）。"""

from __future__ import annotations

import asyncio  # noqa: F401
import base64  # noqa: F401
import html  # noqa: F401
import io  # noqa: F401
import inspect  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import secrets  # noqa: F401
import tempfile  # noqa: F401
import threading  # noqa: F401
import uuid  # noqa: F401
import zipfile  # noqa: F401
from pathlib import Path  # noqa: F401
from loguru import logger  # noqa: F401
from aiohttp import web

from webui.routes.common import *  # noqa: F401,F403
from webui.routes import settings_store as _settings_store


def register(routes, app_components):

    def _sync_active_llm(
        new_llm,
        *,
        multimodal_declared: str | None = None,
        call_activate: bool = True,
    ) -> None:
        """将当前生效的主 LLM 同步（或清空）到所有运行中组件。"""
        handler = getattr(app_components, "handler", None)
        if new_llm is not None and call_activate and handler is not None and hasattr(handler, "activate_default_model"):
            try:
                handler.activate_default_model()
            except Exception as exc:
                logger.warning(f"activate_default_model failed during sync: {exc}")

        pipeline = getattr(handler, "pipeline", None)
        if pipeline is not None:
            if hasattr(pipeline, "set_llm"):
                pipeline.set_llm(new_llm)
            elif hasattr(pipeline, "_llm"):
                pipeline._llm = new_llm

        vision = getattr(app_components, "vision_manager", None)
        if vision is not None:
            if hasattr(vision, "update_main_model"):
                vision.update_main_model(new_llm)
            elif hasattr(vision, "_main_model"):
                vision._main_model = new_llm
            if multimodal_declared is not None and hasattr(vision, "set_multimodal_declared"):
                vision.set_multimodal_declared(multimodal_declared)

        life_summary = getattr(app_components, "life_summary", None)
        if life_summary is not None and hasattr(life_summary, "configure_diary_generation"):
            life_summary.configure_diary_generation(
                llm=new_llm,
                persona_loader=getattr(
                    app_components,
                    "persona_loader",
                    getattr(life_summary, "_persona_loader", None),
                ),
                memory_mgr=getattr(
                    app_components,
                    "memory_mgr",
                    getattr(life_summary, "_memory_mgr", None),
                ),
                mood_engine=getattr(
                    app_components,
                    "mood_manager",
                    getattr(life_summary, "_mood_engine", None),
                ),
            )

        proactive = getattr(app_components, "proactive", None)
        if proactive is not None and hasattr(proactive, "set_llm_generator"):
            if new_llm is not None and hasattr(new_llm, "chat"):
                async def _proactive_gen(
                    system_prompt: str,
                    user_prompt: str,
                    max_tokens: int = 200,
                    temperature: float = 0.95,
                    _llm=new_llm,
                ) -> str:
                    resp = await _llm.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                    return getattr(resp, "content", "") or ""
                proactive.set_llm_generator(_proactive_gen)
            else:
                proactive.set_llm_generator(None)

        poster = getattr(app_components, "moments_poster", None)
        if poster is not None:
            if new_llm is not None and hasattr(new_llm, "chat"):
                async def _poster_gen(
                    system_prompt: str,
                    user_prompt: str,
                    max_tokens: int = 400,
                    temperature: float = 0.95,
                    _llm=new_llm,
                ) -> str:
                    resp = await _llm.chat(
                        messages=[{"role": "user", "content": user_prompt}],
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                    return getattr(resp, "content", "") or ""
                poster._generate_fn = _poster_gen
            else:
                poster._generate_fn = None

        adapter_manager = getattr(app_components, "adapter_manager", None)
        for adapter in (getattr(adapter_manager, "_adapters", None) or {}).values():
            try:
                adapter._main_model = new_llm
            except Exception:
                pass

    @routes.get("/api/model")
    async def get_model(_request):
        """返回当前模型 + 可用模型列表（含各自的多模态声明与地址）。

        available 是给老前端用的 key 字符串数组，保持不变；
        providers 是同一批模型的完整描述（key / provider / model_name /
        base_url / multimodal）。设置页「已添加」列表要显示地址，只能靠
        providers —— 早先那版只返回字符串数组，前端拿不到 base_url，
        每张卡片都退化成「未配置地址」，而配置里其实是有值的。
        """
        try:
            settings = _load_settings()
            models = settings.get("models", {})
            if not isinstance(models, dict):
                models = {}
            details = {
                key: {
                    "model_name": str(cfg.get("model_name") or cfg.get("model") or ""),
                    # auto / yes / no；缺省视为 auto（走启发式检测）
                    "multimodal": str(cfg.get("multimodal") or "auto").strip().lower(),
                }
                for key, cfg in models.items()
                if isinstance(cfg, dict)
            }
            providers = [
                {
                    "key": key,
                    "provider": str(cfg.get("provider") or key),
                    "model_name": details[key]["model_name"],
                    "base_url": str(cfg.get("base_url") or ""),
                    "multimodal": details[key]["multimodal"],
                }
                for key, cfg in models.items()
                if isinstance(cfg, dict)
            ]
            return web.json_response({
                "current": settings.get("default_model"),
                "available": list(models.keys()),
                "providers": providers,
                "models": details,
            })
        except Exception as e:
            logger.error(f"WebUI get_model error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/multimodal")
    async def post_model_multimodal(request):
        """设置某个模型的多模态声明（auto / yes / no）。

        启发式检测覆盖不了所有厂商，猜错的代价是多发一次无意义的图片请求，
        所以让用户显式声明，声明优先于模型名匹配。
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            model = str(body.get("model") or "").strip()
            value = str(body.get("multimodal") or "auto").strip().lower()
            if not model:
                return web.json_response({"error": "model required"}, status=400)
            if value in ("true", "1", "on"):
                value = "yes"
            if value in ("false", "0", "off"):
                value = "no"
            if value not in ("auto", "yes", "no"):
                return web.json_response(
                    {"error": "multimodal 只支持 auto / yes / no"}, status=400
                )
            settings = _load_settings()
            models = settings.get("models")
            if not isinstance(models, dict) or model not in models or not isinstance(models[model], dict):
                return web.json_response({"error": f"model not found: {model}"}, status=404)
            if value == "auto":
                models[model].pop("multimodal", None)
            else:
                models[model]["multimodal"] = value
            _save_settings(settings)
            logger.info(f"WebUI model {model} multimodal -> {value}")

            # 若改的是当前模型, 立即更新声明（只改判定依据, 不用重启注册表）
            vision = getattr(app_components, "vision_manager", None)
            if vision is not None and model == settings.get("default_model"):
                if hasattr(vision, "set_multimodal_declared"):
                    vision.set_multimodal_declared(value)
            return web.json_response({
                "ok": True,
                "model": model,
                "multimodal": value,
                "image_chain": str(getattr(vision, "image_chain", "") or ""),
            })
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
            model = body.get("model")
            if not model:
                return web.json_response({"error": "model required"}, status=400)
            settings = _load_settings()
            models = settings.get("models", {})
            if not isinstance(models, dict):
                models = {}
            available = list(models.keys())
            if model not in available:
                return web.json_response(
                    {"error": f"model not found: {model}", "available": available},
                    status=400,
                )
            settings["default_model"] = model
            _save_settings(settings)
            hot = False
            registry = getattr(app_components, "registry", None)
            if registry is not None:
                try:
                    if hasattr(registry, "load_config"):
                        registry.load_config(_settings_store.SETTINGS_PATH)
                    elif hasattr(registry, "_default_model"):
                        registry._default_model = model
                    new_llm = registry.get(model) if hasattr(registry, "get") else None
                    if new_llm is not None:
                        declared = str(
                            (models.get(model) or {}).get("multimodal") or "auto"
                        ).strip().lower()
                        _sync_active_llm(
                            new_llm,
                            multimodal_declared=declared,
                            call_activate=True,
                        )
                        hot = True
                except Exception as e:
                    logger.warning(f"WebUI post_model hot switch failed: {e}")
            logger.info(
                f"WebUI model switched to {model} "
                f"({'hot' if hot else 'effective on next restart'})"
            )
            return web.json_response({
                "ok": True,
                "message": "模型已切换，立即生效" if hot else "模型已切换，下次启动生效",
                "current": model,
                "hot_switched": hot,
                "restart_required": not hot,
            })
        except Exception as e:
            logger.error(f"WebUI post_model error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/provider")
    async def add_model_provider(request):
        """添加一个新的模型提供商配置到 settings.json。

        统一字段名（与 core/llm/registry.py._register_from_config 对齐）：
        provider / model_name / base_url / api_key /
        temperature / max_tokens / presence_penalty / frequency_penalty
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            key = (body.get("key") or "").strip()
            provider = (body.get("provider") or "").strip()
            model_name = (body.get("model_name") or "").strip()
            base_url = (body.get("base_url") or "").strip()
            api_key = (body.get("api_key") or "").strip()
            if not key:
                return web.json_response({"error": "key required"}, status=400)
            # 预设厂商：Base URL / provider 可自动补（前端只要求填 API Key + 选模型）
            if not base_url or not provider:
                from core.llm.catalog import get_provider_spec

                spec = get_provider_spec(key) or get_provider_spec(provider)
                if spec is not None:
                    if not base_url:
                        base_url = spec.base_url
                    if not provider:
                        provider = spec.provider
            if not provider:
                return web.json_response({"error": "provider required"}, status=400)
            if not model_name:
                return web.json_response({"error": "model_name required"}, status=400)
            if not base_url:
                return web.json_response({"error": "base_url required"}, status=400)
            if not api_key:
                return web.json_response({"error": "api_key required"}, status=400)
            temperature = body.get("temperature", 1.0)
            try:
                temperature = float(temperature)
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": "temperature must be numeric"}, status=400
                )
            max_tokens = body.get("max_tokens", 2048)
            try:
                max_tokens = int(max_tokens)
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": "max_tokens must be integer"}, status=400
                )
            presence_penalty = body.get("presence_penalty", 0.3)
            frequency_penalty = body.get("frequency_penalty", 0.3)
            try:
                presence_penalty = float(presence_penalty)
                frequency_penalty = float(frequency_penalty)
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": "presence_penalty/frequency_penalty must be numeric"},
                    status=400,
                )
            settings = _load_settings()
            models = settings.setdefault("models", {})
            first_provider = not models
            if key in models:
                return web.json_response(
                    {"error": "model key already exists"}, status=400
                )
            model_config = {
                "provider": provider,
                "model_name": model_name,
                "base_url": base_url,
                "api_key": api_key,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "presence_penalty": presence_penalty,
                "frequency_penalty": frequency_penalty,
            }
            # 新增时即可声明多模态能力（auto / yes / no），声明优先于模型名启发式匹配
            mm = str(body.get("multimodal") or "auto").strip().lower()
            if mm in ("true", "1", "on"):
                mm = "yes"
            elif mm in ("false", "0", "off"):
                mm = "no"
            if mm in ("yes", "no"):
                model_config["multimodal"] = mm
            model_config, _protected = protect_config_secret(
                model_config, model_secret_ref(key), manager=_secret_manager()
            )
            models[key] = model_config
            # 第一个提供商自动成为当前模型（冷启动免二次配置）
            if first_provider and not settings.get("default_model"):
                settings["default_model"] = key
            _save_settings(settings)
            logger.info(
                f"WebUI model provider added: key={key} provider={provider} "
                f"model_name={model_name}"
            )
            # 热加载注册表：新加的提供商立即可用，无需重启（对齐 bootstrap/complete 行为）
            restart_required = False
            registry = getattr(app_components, "registry", None)
            if registry is not None and hasattr(registry, "load_config"):
                try:
                    registry.load_config(_settings_store.SETTINGS_PATH)
                    if getattr(registry, "available_models", None):
                        cur_key = settings.get("default_model")
                        declared = str(
                            (models.get(cur_key) or {}).get("multimodal") or "auto"
                        ).strip().lower()
                        _sync_active_llm(
                            registry.get(),
                            multimodal_declared=declared,
                            call_activate=True,
                        )
                except Exception as e:
                    logger.warning(f"provider add registry reload failed: {e}")
                    restart_required = True
            return web.json_response({"ok": True, "key": key, "restart_required": restart_required})
        except Exception as e:
            logger.error(f"WebUI add_model_provider error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/vision/config")
    async def get_vision_config(_request):
        settings = _load_settings()
        config = settings.get("advanced", {}).get("vision_model", {})
        if not isinstance(config, dict):
            config = {}
        registry = getattr(app_components, "registry", None)
        main_model = ""
        if registry is not None and getattr(registry, "available_models", None):
            try:
                main_model = str(getattr(registry.get(), "model_name", "") or "")
            except Exception:
                pass
        vision = getattr(app_components, "vision_manager", None)
        # 用户在当前模型上的多模态声明 ("auto"/"yes"/"no")
        declared = ""
        if registry is not None and getattr(registry, "available_models", None):
            try:
                declared = str(getattr(registry.get(), "multimodal_declared", "") or "")
            except Exception:
                declared = ""
        declared = declared.strip().lower() or "auto"
        return web.json_response({
            "provider": str(config.get("provider") or "openai"),
            "model_name": str(config.get("model_name") or ""),
            "base_url": str(config.get("base_url") or ""),
            "has_api_key": bool(resolve_config_secret(
                config,
                env_value=os.getenv("OPENAI_API_KEY", ""),
                manager=_secret_manager(),
            )),
            "main_model": main_model,
            # 用户声明值 (auto/yes/no) 与最终判定结果分开暴露, 前端好展示"来源"
            "main_multimodal_declared": declared,
            "main_is_multimodal": bool(getattr(vision, "main_is_multimodal", False)),
            "image_mode": str(getattr(vision, "image_mode", None) or load_image_mode()),
            "image_chain": str(getattr(vision, "image_chain", "") or ""),
        })

    @routes.post("/api/vision/config")
    async def post_vision_config(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求格式不正确"}, status=400)
        values = {}
        for key in ("provider", "model_name", "base_url", "api_key"):
            value = body.get(key, "")
            if not isinstance(value, str):
                return web.json_response({"error": f"{key} 必须是文本"}, status=400)
            values[key] = value.strip()
        if any(len(value) > 512 for value in values.values()):
            return web.json_response({"error": "视觉模型配置过长"}, status=400)
        if values["base_url"] and not re.match(r"^https?://", values["base_url"], re.I):
            return web.json_response({"error": "请填写有效的视觉模型 API 地址"}, status=400)

        settings = _load_settings()
        advanced = settings.setdefault("advanced", {})
        existing = advanced.get("vision_model", {})
        if not isinstance(existing, dict):
            existing = {}
        # 空字段回退既有值（review P2-14）：客户端只想改 image_mode 而没带
        # model_name/base_url 时，空串会把视觉链路静默禁用（update_config 后
        # _vision_enabled=bool(model_name) 为 False）。
        if not values["model_name"] and isinstance(existing.get("model_name"), str):
            values["model_name"] = existing.get("model_name", "")
        if not values["base_url"] and isinstance(existing.get("base_url"), str):
            values["base_url"] = existing.get("base_url", "")
        api_key = values["api_key"] or resolve_config_secret(
            existing,
            env_value=os.getenv("OPENAI_API_KEY", ""),
            manager=_secret_manager(),
        )
        if values["model_name"] and not api_key and not os.getenv("OPENAI_API_KEY"):
            return web.json_response({"error": "请填写视觉模型 API 密钥"}, status=400)
        runtime_config = {
            "provider": values["provider"] or "openai",
            "model_name": values["model_name"],
            "base_url": values["base_url"].rstrip("/"),
            "api_key": api_key,
        }
        stored_config, _protected = protect_config_secret(
            runtime_config,
            vision_secret_ref(),
            manager=_secret_manager(),
        )
        advanced["vision_model"] = stored_config
        # 图片处理方式: auto / direct / vision
        image_mode = str(body.get("image_mode") or "auto").strip().lower()
        if image_mode not in ("auto", "direct", "vision"):
            image_mode = "auto"
        advanced["image_mode"] = image_mode
        # 主模型的多模态声明: 对当前默认模型生效
        declared = str(body.get("multimodal") or "").strip().lower()
        if declared in ("auto", "yes", "no", "true", "false", ""):
            declared = {"true": "yes", "false": "no", "": "auto"}.get(declared, declared)
            default_model = settings.get("default_model")
            if default_model and isinstance(settings.get("models"), dict):
                models = settings["models"]
                if default_model in models and isinstance(models[default_model], dict):
                    if declared == "auto":
                        models[default_model].pop("multimodal", None)
                    else:
                        models[default_model]["multimodal"] = declared
        _save_settings(settings)
        if isinstance(getattr(app_components, "advanced_config", None), dict):
            app_components.advanced_config["vision_model"] = dict(runtime_config)
            app_components.advanced_config["image_mode"] = image_mode
        vision = getattr(app_components, "vision_manager", None)
        if vision is not None and hasattr(vision, "update_config"):
            vision.update_config(
                runtime_config,
                image_mode=image_mode,
                multimodal_declared=declared or "auto",
            )
        return web.json_response({
            "ok": True,
            "provider": runtime_config["provider"],
            "model_name": runtime_config["model_name"],
            "base_url": runtime_config["base_url"],
            "has_api_key": bool(api_key),
            "image_mode": image_mode,
            "multimodal": declared or "auto",
            "image_chain": str(getattr(vision, "image_chain", "") or ""),
        })

    @routes.post("/api/model/discover")
    async def discover_model_provider(request):
        """Discover models for the settings page without browser-side API calls.

        传 model_key 时用该提供商已保存的密钥与地址（用于"拉取可用模型"，
        用户无需重新粘贴 key）。
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "message": "请求格式不正确"}, status=400)
        base_url = str(body.get("base_url") or "").strip()
        api_key = str(body.get("api_key") or "").strip()
        model_key = str(body.get("model_key") or "").strip()
        if model_key and (not base_url or not api_key):
            settings = _load_settings()
            models = settings.get("models")
            cfg = models.get(model_key) if isinstance(models, dict) else None
            if not isinstance(cfg, dict):
                return web.json_response(
                    {"ok": False, "message": f"模型配置不存在：{model_key}"}, status=404
                )
            base_url = base_url or str(cfg.get("base_url") or "")
            api_key = api_key or resolve_config_secret(
                cfg,
                env_value=os.getenv(f"{model_key.upper()}_API_KEY", ""),
                manager=_secret_manager(),
            )
        result = await discover_models(base_url=base_url, api_key=api_key)
        return web.json_response(result, status=200 if result.get("ok") else 400)

    @routes.get("/api/model/roles")
    async def get_model_roles(_request):
        """返回三个角色的当前分配与模型池。

        chat   = 语言模型（主对话，models.<default_model>）
        vision = 图片识别模型（advanced.vision_model）
        video  = 视频识别模型（advanced.video_model，暂未接入识别链路）
        """
        try:
            settings = _load_settings()
            models = settings.get("models")
            models = models if isinstance(models, dict) else {}
            current = settings.get("default_model")
            adv = settings.get("advanced")
            adv = adv if isinstance(adv, dict) else {}

            def _brief(cfg):
                if not isinstance(cfg, dict) or not cfg:
                    return None
                return {
                    "provider": str(cfg.get("provider") or ""),
                    "model_name": str(cfg.get("model_name") or ""),
                    "base_url": str(cfg.get("base_url") or ""),
                }

            chat_cfg = models.get(current) if isinstance(models.get(current), dict) else {}
            tts_active = None
            try:
                tp = _tts_store().active_provider()
                if tp is not None:
                    tts_active = {
                        "provider": "openai",
                        "model_name": str(tp.model or ""),
                        "base_url": str(tp.base_url or ""),
                        "name": str(tp.name or ""),
                        "voice": str(tp.voice or ""),
                    }
            except Exception as e:
                logger.warning(f"/api/model/roles tts failed: {e}")
            vision = getattr(app_components, "vision_manager", None)
            return web.json_response({
                "chat": {
                    "key": current,
                    "model_name": str(chat_cfg.get("model_name") or ""),
                    "base_url": str(chat_cfg.get("base_url") or ""),
                    "multimodal": str(chat_cfg.get("multimodal") or "no") == "yes",
                },
                "vision": _brief(adv.get("vision_model")),
                "video": _brief(adv.get("video_model")),
                "tts": tts_active,
                # 图片流程一句话说明（何时直连/何时备用，见 VisionManager.image_chain）
                "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
                "pool": [
                    {
                        "key": key,
                        "model_name": str(cfg.get("model_name") or ""),
                        "base_url": str(cfg.get("base_url") or ""),
                        "is_current": key == current,
                        # 「能看图」勾选状态（用户显式声明，不再按模型名猜）
                        "multimodal": str(cfg.get("multimodal") or "no") == "yes",
                    }
                    for key, cfg in models.items()
                    if isinstance(cfg, dict)
                ],
            })
        except Exception as e:
            logger.error(f"WebUI get_model_roles error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/model/role")
    async def set_model_role(request):
        """把某个模型分配给角色：chat / vision / video。

        - chat：改写当前提供商条目的 model_name（同厂商内切换，保住密钥映射）。
          模型名不会被改动到别的 base_url；跨厂商请走"新增提供商"。
        - vision：写 advanced.vision_model 并热更新视觉管理器。
        - video：写 advanced.video_model（预留，识别链路尚未接入）。
        """
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        role = str(body.get("role") or "").strip().lower()
        model_name = str(body.get("model_name") or "").strip()
        if role not in ("chat", "vision", "video", "tts"):
            return web.json_response({"error": "role 只支持 chat / vision / video / tts"}, status=400)
        if not model_name and role == "chat":
            return web.json_response(
                {"error": "语言模型不能取消——必须保留一个，请点击其它模型切换"}, status=400
            )
        try:
            settings = _load_settings()

            # 取消分配（model_name 为空，仅 vision / video / tts）
            if not model_name:
                adv = settings.setdefault("advanced", {})
                if role == "tts":
                    store = _tts_store()
                    provs = store.load_providers()
                    enabled = next((p for p in provs if p.enabled), None)
                    if enabled is None:
                        return web.json_response({"error": "当前没有启用的语音服务商"}, status=400)
                    provs = [p for p in provs if p.name != enabled.name]
                    store.save_providers(provs)
                    logger.info(f"WebUI 语音模型取消分配（移除 {enabled.name}）")
                    return web.json_response({
                        "ok": True, "role": "tts", "model_name": "",
                        "message": "已取消语音合成模型",
                    })
                field = "vision_model" if role == "vision" else "video_model"
                adv.pop(field, None)
                _save_settings(settings)
                if role == "vision":
                    if isinstance(getattr(app_components, "advanced_config", None), dict):
                        app_components.advanced_config["vision_model"] = {}
                    vision = getattr(app_components, "vision_manager", None)
                    if vision is not None and hasattr(vision, "update_config"):
                        vision.update_config({})
                label = "备用识别模型" if role == "vision" else "视频识别模型"
                logger.info(f"WebUI {label}已取消分配")
                return web.json_response({
                    "ok": True, "role": role, "model_name": "",
                    "message": f"已取消{label}",
                })

            models = settings.get("models")
            if not isinstance(models, dict) or not models:
                return web.json_response({"error": "还没有配置任何提供商"}, status=400)
            default_model = settings.get("default_model")
            # body.key：指定操作哪个提供商条目（跨厂商分配时不写错条目），
            # 缺省回退当前默认条目（旧客户端兼容）。
            target_key = str(body.get("key") or "").strip()
            if not target_key or not isinstance(models.get(target_key), dict):
                target_key = default_model if isinstance(models.get(default_model), dict) else next(iter(models))
            template = models[target_key]
            current_key = target_key

            if role == "chat":
                # 语言模型 = default_model 条目指向的模型。跨厂商分配时
                # 必须同时切 default_model，否则会把新模型名写进旧条目
                # （旧条目的 api_key/base_url 配不上这个模型名）。
                if target_key != default_model:
                    settings["default_model"] = target_key
                models[target_key]["model_name"] = model_name
                # default_model 缺失/失效时补上（冷启动：先加提供商再分配语言模型）
                if not settings.get("default_model") or settings.get("default_model") not in models:
                    settings["default_model"] = target_key
                _save_settings(settings)
                # 热切换：同一个 LLM 实例改 model_name 即可生效（_build_model_id 每次请求现算）。
                # 同一 provider 内换模型（如 Flash ↔ Pro）不需要重启服务。
                hot = False
                try:
                    registry = getattr(app_components, "registry", None)
                    if registry is not None and hasattr(registry, "reload_entry"):
                        # 重建 wrapper（provider/base_url/api_key 都可能是另一家的；
                        # 只改 model_name 会拿旧厂商的 client 发新模型名 → Unsupported model）
                        new_llm = registry.reload_entry(target_key, models[target_key])
                        if new_llm is not None:
                            hot = True
                            # 同步所有持有旧实例的组件（含 activate_default_model / vision /
                            # life_summary / proactive / moments_poster / adapters）
                            _sync_active_llm(
                                new_llm,
                                multimodal_declared=str(
                                    models[target_key].get("multimodal") or "no"
                                ),
                                call_activate=True,
                            )
                    elif registry is not None and hasattr(registry, "load_config"):
                        registry.load_config(_settings_store.SETTINGS_PATH)
                        new_llm = registry.get(target_key) if hasattr(registry, "get") else None
                        if new_llm is not None:
                            hot = True
                            _sync_active_llm(
                                new_llm,
                                multimodal_declared=str(
                                    models[target_key].get("multimodal") or "no"
                                ),
                                call_activate=True,
                            )
                except Exception as e:
                    logger.warning(f"hot switch main model failed: {e}")
                if not hot:
                    # 兜底：旧 registry 或 reload 失败（如密钥缺失）。**只允许
                    # 原地改 model_name 当且仅当目标条目与当前实例同厂商同
                    # base_url**——否则就是今天修掉的跨厂商 bug：拿旧厂商的
                    # client 发新模型名 → "Unsupported model"。这种情况宁可
                    # 标记重启生效，也不要把实例改坏。
                    try:
                        registry = getattr(app_components, "registry", None)
                        llm = registry.get() if registry is not None else None
                        same_target = (
                            llm is not None
                            and str(getattr(llm, "base_url", "") or "").rstrip("/")
                            == str(models[target_key].get("base_url") or "").rstrip("/")
                        )
                        if same_target and hasattr(llm, "model_name"):
                            llm.model_name = model_name
                            hot = True
                        elif llm is not None:
                            logger.warning(
                                "hot switch skipped: target provider/base_url differs "
                                "and reload unavailable; restart required"
                            )
                    except Exception as e:
                        logger.warning(f"hot switch main model (legacy) failed: {e}")
                logger.info(f"WebUI 语言模型 -> {model_name}（{target_key}，{'已热切换' if hot else '重启后生效'}）")
                vision = getattr(app_components, "vision_manager", None)
                return web.json_response({
                    "ok": True,
                    "role": "chat",
                    "key": target_key,
                    "model_name": model_name,
                    "hot_switched": hot,
                    "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
                    "message": f"语言模型已切换为 {model_name}" + ("，立即生效" if hot else "（重启后生效）"),
                })

            if role == "tts":
                # 语音模型落在 TTS 服务商配置里（config/tts_providers.json）。
                # 取「第一个 enabled」为当前，所以插入到列表首位即成为生效项。
                base_url = str(body.get("base_url") or template.get("base_url") or "").rstrip("/")
                api_key = resolve_config_secret(
                    template,
                    env_value=os.getenv(f"{current_key.upper()}_API_KEY", ""),
                    manager=_secret_manager(),
                )
                store = _tts_store()
                providers = store.load_providers()
                found = next((p for p in providers if p.name == model_name), None)
                voice = found.voice if found else ""
                entry = TTSProvider(
                    name=model_name,
                    type="openai",
                    api_key=api_key,
                    base_url=base_url or "https://api.openai.com",
                    model=model_name,
                    # voice 为空串会在合成请求里带出非法值，回退默认音色
                    voice=voice or "alloy",
                    enabled=True,
                )
                providers = [p for p in providers if p.name != model_name]
                providers.insert(0, entry)
                store.save_providers(providers)
                logger.info(f"WebUI 语音模型 -> {model_name}（已置为当前语音服务商）")
                return web.json_response({
                    "ok": True,
                    "role": "tts",
                    "model_name": model_name,
                    "base_url": entry.base_url,
                    "message": f"语音模型已设为 {model_name}（已置为当前语音服务商）"
                               "｜注意：这里必须选语音合成模型（如 tts-1 / gpt-4o-mini-tts），"
                               "普通聊天模型无法合成语音",
                })

            provider = str(template.get("provider") or "openai")
            base_url = str(body.get("base_url") or template.get("base_url") or "").rstrip("/")
            entry = {
                "provider": provider,
                "model_name": model_name,
                "base_url": base_url,
            }
            # 保留密钥引用（能力范围内复用同一个密钥）
            ref = str(template.get("api_key_ref") or "").strip()
            if ref:
                entry["api_key_ref"] = ref
            elif template.get("api_key"):
                entry["api_key"] = template.get("api_key")

            adv = settings.setdefault("advanced", {})
            field = "vision_model" if role == "vision" else "video_model"
            existing = adv.get(field)
            if isinstance(existing, dict):
                # 保留原有 provider 标签与密钥信息（用户可能单独给视觉模型配过 key）
                if existing.get("provider"):
                    provider = str(existing.get("provider"))
                if existing.get("api_key_ref") and not entry.get("api_key_ref"):
                    entry["api_key_ref"] = str(existing.get("api_key_ref"))
                elif existing.get("api_key") and not entry.get("api_key"):
                    entry["api_key"] = str(existing.get("api_key"))
            entry["provider"] = provider
            adv[field] = entry
            _save_settings(settings)

            if role == "vision":
                if isinstance(getattr(app_components, "advanced_config", None), dict):
                    app_components.advanced_config["vision_model"] = dict(entry)
                vision = getattr(app_components, "vision_manager", None)
                if vision is not None and hasattr(vision, "update_config"):
                    # VisionManager 只读明文 api_key、不解析 api_key_ref：
                    # 直接把 ref 形式的 entry 热更进去，密钥走 secret store 的用户
                    # 会在热切换后视觉 401（重启才会经 load_vision_config 解析恢复）。
                    runtime_entry = dict(entry)
                    resolved_key = resolve_config_secret(
                        entry,
                        env_value=os.getenv(f"{current_key.upper()}_API_KEY", ""),
                        manager=_secret_manager(),
                    )
                    if resolved_key:
                        runtime_entry["api_key"] = resolved_key
                        runtime_entry.pop("api_key_ref", None)
                    vision.update_config(runtime_entry)
            else:
                logger.info(f"WebUI 视频识别模型 -> {model_name}（暂未接入识别链路）")
            vision = getattr(app_components, "vision_manager", None)
            return web.json_response({
                "ok": True,
                "role": role,
                "model_name": model_name,
                "base_url": base_url,
                "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
                "message": "视频识别模型已保存（识别链路尚未接入）" if role == "video" else "备用识别模型已保存",
            })
        except Exception as e:
            logger.error(f"WebUI set_model_role error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.delete("/api/model/{model_key}")
    async def delete_model_provider(request):
        """删除一个模型提供商配置。

        允许删到「一个都不剩」：用户清空后重新配置是常见流程（换厂商、
        重建密钥），这里不能把删除当成阻碍。清空后：
          · `default_model` 置为 None（而不是崩溃——`next(iter({}))`
            会抛 StopIteration）；
          · 注册表清空，`/api/health` 的 models=0、`/api/bootstrap/status`
            的 needs_setup=true，前端据此提示「先去配置模型」；
          · 视觉/视频角色一并清掉，避免残留指向已删条目的 401。
        """
        model_key = request.match_info["model_key"]
        try:
            settings = _load_settings()
            models = settings.get("models", {})
            if not isinstance(models, dict):
                models = {}
            if model_key not in models:
                return web.json_response(
                    {"error": "model key not found"}, status=404
                )
            removed = models[model_key]
            reference = str(removed.get("api_key_ref") or "") if isinstance(removed, dict) else ""
            was_default = settings.get("default_model") == model_key
            removed_provider = str(removed.get("provider") or "") if isinstance(removed, dict) else ""
            del models[model_key]
            if was_default:
                # 还有别的条目就顺延成默认；全删光了就是「尚未配置」状态。
                settings["default_model"] = next(iter(models), None)

            # 清理指向被删条目的视觉/视频配置：否则 advanced.vision_model 还挂着
            # 已删的 base_url + 已删的密钥引用 → 发图静默 401，设置页仍显示"已配置"。
            adv = settings.setdefault("advanced", {})
            removed_name = str(removed.get("model_name") or "") if isinstance(removed, dict) else ""
            cleaned_roles = []
            for field in ("vision_model", "video_model"):
                cfg = adv.get(field)
                if not isinstance(cfg, dict) or not cfg:
                    continue
                ref = str(cfg.get("api_key_ref") or "")
                same_ref = bool(reference) and ref == reference
                same_entry = (
                    bool(removed_name)
                    and str(cfg.get("model_name") or "") == removed_name
                    and str(cfg.get("provider") or "") == removed_provider
                )
                if same_ref or same_entry:
                    adv.pop(field, None)
                    cleaned_roles.append(field)

            _save_settings(settings)
            if reference:
                _secret_manager().delete(reference)
            # 热更新视觉管理器（清空后走"未配置识别"提示，而不是 401）
            if "vision_model" in cleaned_roles:
                vision = getattr(app_components, "vision_manager", None)
                if vision is not None:
                    if hasattr(vision, "update_config"):
                        vision.update_config({})
                    if isinstance(getattr(app_components, "advanced_config", None), dict):
                        app_components.advanced_config.pop("vision_model", None)
            # 热同步注册表：不重载的话运行时仍持有被删的实例 ——
            # /api/health 仍报 models=1、聊天仍会用旧密钥发请求（401），
            # 用户以为删干净了其实没有。重载后 models 归零，前端走「未配置」引导。
            restart_required = was_default
            registry = getattr(app_components, "registry", None)
            if registry is not None and hasattr(registry, "load_config"):
                try:
                    registry.load_config(_settings_store.SETTINGS_PATH)
                    remaining = list(getattr(registry, "available_models", []))
                    if remaining:
                        new_llm = registry.get()
                        cur_key = settings.get("default_model")
                        declared = str(
                            (models.get(cur_key) or {}).get("multimodal") or "auto"
                        ).strip().lower()
                        _sync_active_llm(
                            new_llm,
                            multimodal_declared=declared,
                            call_activate=True,
                        )
                    else:
                        # 一个模型都不剩：不能调 activate_default_model（registry.get() 会抛），
                        # 将所有组件上的 LLM 引用清空，下一次请求走「请先配置模型」。
                        _sync_active_llm(
                            None,
                            multimodal_declared="auto",
                            call_activate=False,
                        )
                    restart_required = False
                except Exception as e:
                    logger.warning(f"provider delete registry reload failed: {e}")
                    restart_required = was_default
            logger.info(f"WebUI model provider deleted: key={model_key}")
            return web.json_response({
                "ok": True,
                "current": settings.get("default_model"),
                "restart_required": restart_required,
                "cleaned_roles": cleaned_roles,
            })
        except Exception as e:
            logger.error(f"WebUI delete_model_provider error: {e}")
            return web.json_response({"error": str(e)}, status=500)

