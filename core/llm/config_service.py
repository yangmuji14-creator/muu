"""Model, provider, vision, and role configuration business logic.

Extracted from ``webui/routes/model.py`` so model/provider persistence,
validation, secret protection, and runtime LLM hot-swap live in the core layer
without depending on aiohttp or ``webui.*``.
"""

from __future__ import annotations

import inspect
import json
import os
import re
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from core.config import CONFIG_DIR, load_image_mode
from core.llm.catalog import get_provider_spec
from core.multimodal.tts import TTSProvider, TTSStore
from core.security import (
    get_secret_manager,
    model_secret_ref,
    protect_config_secret,
    resolve_config_secret,
    vision_secret_ref,
)


class ModelConfigError(ValueError):
    """Domain validation or lookup error carrying an HTTP-friendly status."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 400,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = dict(extra or {})


def normalize_multimodal(value: Any, *, default: str = "auto") -> str:
    """Normalize boolean/string multimodal flags to ``auto`` / ``yes`` / ``no``."""
    raw = str(default if value is None or value == "" else value).strip().lower()
    if raw in ("true", "1", "on"):
        return "yes"
    if raw in ("false", "0", "off"):
        return "no"
    return raw


def _resolve_pipeline(app_components: Any) -> Any:
    return (
        getattr(app_components, "pipeline", None)
        or getattr(getattr(app_components, "handler", None), "pipeline", None)
    )


def sync_active_llm(
    app_components: Any,
    new_llm: Any,
    *,
    multimodal_declared: str | None = None,
    call_activate: bool = True,
) -> None:
    """Propagate an active LLM update (or ``None``) to all running subsystems.

    Delegates to ``app_components.refresh_active_llm(...)`` when available.
    Falls back to ``handler.activate_default_model()`` and direct component
    synchronization for lightweight mocks that do not implement
    ``refresh_active_llm``.
    """
    refresh = getattr(app_components, "refresh_active_llm", None)
    if callable(refresh):
        try:
            params = inspect.signature(refresh).parameters
            if "multimodal_declared" in params:
                refresh(new_llm, multimodal_declared=multimodal_declared)
            else:
                refresh(new_llm)
        except (TypeError, ValueError):
            refresh(new_llm)
        return

    handler = getattr(app_components, "handler", None)
    if (
        new_llm is not None
        and call_activate
        and handler is not None
        and hasattr(handler, "activate_default_model")
    ):
        try:
            handler.activate_default_model()
        except Exception as exc:
            logger.warning(f"activate_default_model failed during sync: {exc}")

    pipeline = _resolve_pipeline(app_components)
    if pipeline is not None:
        if hasattr(pipeline, "set_llm"):
            pipeline.set_llm(new_llm)
        elif hasattr(pipeline, "_llm"):
            pipeline._llm = new_llm

    analyzer = getattr(app_components, "llm_emotion_analyzer", None)
    if analyzer is not None and hasattr(analyzer, "set_llm"):
        analyzer.set_llm(new_llm)

    memory_mgr = getattr(app_components, "memory_mgr", None)
    if memory_mgr is not None and hasattr(memory_mgr, "set_llm"):
        memory_mgr.set_llm(new_llm)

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


class ModelConfigService:
    """Persistence, validation, and runtime propagation for model/role configs."""

    def __init__(
        self,
        settings_path: Path | None = None,
        *,
        tts_store_factory: Callable[[], TTSStore] | None = None,
    ) -> None:
        self.settings_path = Path(settings_path) if settings_path is not None else (CONFIG_DIR / "settings.json")
        self._tts_store_factory = tts_store_factory

    def _load_settings(self) -> dict:
        if self.settings_path.exists():
            try:
                return json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(f"ModelConfigService: failed to read settings.json: {exc}")
        return {}

    def _save_settings(self, settings: dict) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(self.settings_path)

    def _secret_manager(self):
        return get_secret_manager(self.settings_path.parent)

    def _tts_store(self) -> TTSStore:
        if self._tts_store_factory is not None:
            return self._tts_store_factory()
        return TTSStore(self.settings_path.parent)

    def get_models_overview(self) -> dict[str, Any]:
        settings = self._load_settings()
        models = settings.get("models", {})
        if not isinstance(models, dict):
            models = {}
        details = {
            key: {
                "model_name": str(cfg.get("model_name") or cfg.get("model") or ""),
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
        return {
            "current": settings.get("default_model"),
            "available": list(models.keys()),
            "providers": providers,
            "models": details,
        }

    def set_model_multimodal(
        self,
        app_components: Any,
        model: str,
        multimodal: Any,
    ) -> dict[str, Any]:
        model = str(model or "").strip()
        value = normalize_multimodal(multimodal, default="auto")
        if not model:
            raise ModelConfigError("model required", status=400)
        if value not in ("auto", "yes", "no"):
            raise ModelConfigError("multimodal 只支持 auto / yes / no", status=400)

        settings = self._load_settings()
        models = settings.get("models")
        if not isinstance(models, dict) or model not in models or not isinstance(models[model], dict):
            raise ModelConfigError(f"model not found: {model}", status=404)

        if value == "auto":
            models[model].pop("multimodal", None)
        else:
            models[model]["multimodal"] = value
        self._save_settings(settings)
        logger.info(f"WebUI model {model} multimodal -> {value}")

        vision = getattr(app_components, "vision_manager", None)
        if vision is not None and model == settings.get("default_model"):
            if hasattr(vision, "set_multimodal_declared"):
                vision.set_multimodal_declared(value)
        return {
            "ok": True,
            "model": model,
            "multimodal": value,
            "image_chain": str(getattr(vision, "image_chain", "") or ""),
        }

    def switch_default_model(
        self,
        app_components: Any,
        model: str | None,
    ) -> dict[str, Any]:
        if not model:
            raise ModelConfigError("model required", status=400)
        settings = self._load_settings()
        models = settings.get("models", {})
        if not isinstance(models, dict):
            models = {}
        available = list(models.keys())
        if model not in available:
            raise ModelConfigError(
                f"model not found: {model}",
                status=400,
                extra={"available": available},
            )
        settings["default_model"] = model
        self._save_settings(settings)
        hot = False
        registry = getattr(app_components, "registry", None)
        if registry is not None:
            try:
                if hasattr(registry, "load_config"):
                    registry.load_config(self.settings_path)
                elif hasattr(registry, "_default_model"):
                    registry._default_model = model
                new_llm = registry.get(model) if hasattr(registry, "get") else None
                if new_llm is not None:
                    declared = str(
                        (models.get(model) or {}).get("multimodal") or "auto"
                    ).strip().lower()
                    sync_active_llm(
                        app_components,
                        new_llm,
                        multimodal_declared=declared,
                        call_activate=True,
                    )
                    hot = True
            except Exception as exc:
                logger.warning(f"WebUI post_model hot switch failed: {exc}")
        logger.info(
            f"WebUI model switched to {model} "
            f"({'hot' if hot else 'effective on next restart'})"
        )
        return {
            "ok": True,
            "message": "模型已切换，立即生效" if hot else "模型已切换，下次启动生效",
            "current": model,
            "hot_switched": hot,
            "restart_required": not hot,
        }

    def add_model_provider(
        self,
        app_components: Any,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        key = (body.get("key") or "").strip()
        provider = (body.get("provider") or "").strip()
        model_name = (body.get("model_name") or "").strip()
        base_url = (body.get("base_url") or "").strip()
        api_key = (body.get("api_key") or "").strip()
        if not key:
            raise ModelConfigError("key required", status=400)
        if not base_url or not provider:
            spec = get_provider_spec(key) or get_provider_spec(provider)
            if spec is not None:
                if not base_url:
                    base_url = spec.base_url
                if not provider:
                    provider = spec.provider
        if not provider:
            raise ModelConfigError("provider required", status=400)
        if not model_name:
            raise ModelConfigError("model_name required", status=400)
        if not base_url:
            raise ModelConfigError("base_url required", status=400)
        if not api_key:
            raise ModelConfigError("api_key required", status=400)

        try:
            temperature = float(body.get("temperature", 1.0))
        except (TypeError, ValueError) as exc:
            raise ModelConfigError("temperature must be numeric", status=400) from exc

        try:
            max_tokens = int(body.get("max_tokens", 2048))
        except (TypeError, ValueError) as exc:
            raise ModelConfigError("max_tokens must be integer", status=400) from exc

        try:
            presence_penalty = float(body.get("presence_penalty", 0.3))
            frequency_penalty = float(body.get("frequency_penalty", 0.3))
        except (TypeError, ValueError) as exc:
            raise ModelConfigError(
                "presence_penalty/frequency_penalty must be numeric", status=400
            ) from exc

        settings = self._load_settings()
        models = settings.setdefault("models", {})
        first_provider = not models
        if key in models:
            raise ModelConfigError("model key already exists", status=400)

        model_config: dict[str, Any] = {
            "provider": provider,
            "model_name": model_name,
            "base_url": base_url,
            "api_key": api_key,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "presence_penalty": presence_penalty,
            "frequency_penalty": frequency_penalty,
        }
        mm = normalize_multimodal(body.get("multimodal"), default="auto")
        if mm in ("yes", "no"):
            model_config["multimodal"] = mm
        model_config, _protected = protect_config_secret(
            model_config, model_secret_ref(key), manager=self._secret_manager()
        )
        models[key] = model_config
        if first_provider and not settings.get("default_model"):
            settings["default_model"] = key
        self._save_settings(settings)
        logger.info(
            f"WebUI model provider added: key={key} provider={provider} "
            f"model_name={model_name}"
        )

        restart_required = False
        registry = getattr(app_components, "registry", None)
        if registry is not None and hasattr(registry, "load_config"):
            try:
                registry.load_config(self.settings_path)
                if getattr(registry, "available_models", None):
                    cur_key = settings.get("default_model")
                    declared = str(
                        (models.get(cur_key) or {}).get("multimodal") or "auto"
                    ).strip().lower()
                    sync_active_llm(
                        app_components,
                        registry.get(),
                        multimodal_declared=declared,
                        call_activate=True,
                    )
            except Exception as exc:
                logger.warning(f"provider add registry reload failed: {exc}")
                restart_required = True
        return {"ok": True, "key": key, "restart_required": restart_required}

    def get_vision_config(self, app_components: Any) -> dict[str, Any]:
        settings = self._load_settings()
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
        declared = ""
        if registry is not None and getattr(registry, "available_models", None):
            try:
                declared = str(getattr(registry.get(), "multimodal_declared", "") or "")
            except Exception:
                declared = ""
        declared = declared.strip().lower() or "auto"
        return {
            "provider": str(config.get("provider") or "openai"),
            "model_name": str(config.get("model_name") or ""),
            "base_url": str(config.get("base_url") or ""),
            "has_api_key": bool(
                resolve_config_secret(
                    config,
                    env_value=os.getenv("OPENAI_API_KEY", ""),
                    manager=self._secret_manager(),
                )
            ),
            "main_model": main_model,
            "main_multimodal_declared": declared,
            "main_is_multimodal": bool(getattr(vision, "main_is_multimodal", False)),
            "image_mode": str(getattr(vision, "image_mode", None) or load_image_mode()),
            "image_chain": str(getattr(vision, "image_chain", "") or ""),
        }

    def update_vision_config(
        self,
        app_components: Any,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        values: dict[str, str] = {}
        for key in ("provider", "model_name", "base_url", "api_key"):
            value = body.get(key, "")
            if not isinstance(value, str):
                raise ModelConfigError(f"{key} 必须是文本", status=400)
            values[key] = value.strip()
        if any(len(value) > 512 for value in values.values()):
            raise ModelConfigError("视觉模型配置过长", status=400)
        if values["base_url"] and not re.match(r"^https?://", values["base_url"], re.I):
            raise ModelConfigError("请填写有效的视觉模型 API 地址", status=400)

        settings = self._load_settings()
        advanced = settings.setdefault("advanced", {})
        existing = advanced.get("vision_model", {})
        if not isinstance(existing, dict):
            existing = {}
        if not values["model_name"] and isinstance(existing.get("model_name"), str):
            values["model_name"] = existing.get("model_name", "")
        if not values["base_url"] and isinstance(existing.get("base_url"), str):
            values["base_url"] = existing.get("base_url", "")
        api_key = values["api_key"] or resolve_config_secret(
            existing,
            env_value=os.getenv("OPENAI_API_KEY", ""),
            manager=self._secret_manager(),
        )
        if values["model_name"] and not api_key and not os.getenv("OPENAI_API_KEY"):
            raise ModelConfigError("请填写视觉模型 API 密钥", status=400)
        runtime_config = {
            "provider": values["provider"] or "openai",
            "model_name": values["model_name"],
            "base_url": values["base_url"].rstrip("/"),
            "api_key": api_key,
        }
        stored_config, _protected = protect_config_secret(
            runtime_config,
            vision_secret_ref(),
            manager=self._secret_manager(),
        )
        advanced["vision_model"] = stored_config
        image_mode = str(body.get("image_mode") or "auto").strip().lower()
        if image_mode not in ("auto", "direct", "vision"):
            image_mode = "auto"
        advanced["image_mode"] = image_mode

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
        self._save_settings(settings)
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
        return {
            "ok": True,
            "provider": runtime_config["provider"],
            "model_name": runtime_config["model_name"],
            "base_url": runtime_config["base_url"],
            "has_api_key": bool(api_key),
            "image_mode": image_mode,
            "multimodal": declared or "auto",
            "image_chain": str(getattr(vision, "image_chain", "") or ""),
        }

    def resolve_discover_credentials(self, body: dict[str, Any]) -> tuple[str, str]:
        base_url = str(body.get("base_url") or "").strip()
        api_key = str(body.get("api_key") or "").strip()
        model_key = str(body.get("model_key") or "").strip()
        if model_key and (not base_url or not api_key):
            settings = self._load_settings()
            models = settings.get("models")
            cfg = models.get(model_key) if isinstance(models, dict) else None
            if not isinstance(cfg, dict):
                raise ModelConfigError(
                    f"模型配置不存在：{model_key}",
                    status=404,
                    extra={"ok": False, "message": f"模型配置不存在：{model_key}"},
                )
            base_url = base_url or str(cfg.get("base_url") or "")
            api_key = api_key or resolve_config_secret(
                cfg,
                env_value=os.getenv(f"{model_key.upper()}_API_KEY", ""),
                manager=self._secret_manager(),
            )
        return base_url, api_key

    def get_model_roles(self, app_components: Any) -> dict[str, Any]:
        settings = self._load_settings()
        models = settings.get("models")
        models = models if isinstance(models, dict) else {}
        current = settings.get("default_model")
        adv = settings.get("advanced")
        adv = adv if isinstance(adv, dict) else {}

        def _brief(cfg: Any) -> dict[str, str] | None:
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
            tp = self._tts_store().active_provider()
            if tp is not None:
                tts_active = {
                    "provider": "openai",
                    "model_name": str(tp.model or ""),
                    "base_url": str(tp.base_url or ""),
                    "name": str(tp.name or ""),
                    "voice": str(tp.voice or ""),
                }
        except Exception as exc:
            logger.warning(f"/api/model/roles tts failed: {exc}")

        vision = getattr(app_components, "vision_manager", None)
        return {
            "chat": {
                "key": current,
                "model_name": str(chat_cfg.get("model_name") or ""),
                "base_url": str(chat_cfg.get("base_url") or ""),
                "multimodal": str(chat_cfg.get("multimodal") or "no") == "yes",
            },
            "vision": _brief(adv.get("vision_model")),
            "video": _brief(adv.get("video_model")),
            "tts": tts_active,
            "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
            "pool": [
                {
                    "key": key,
                    "model_name": str(cfg.get("model_name") or ""),
                    "base_url": str(cfg.get("base_url") or ""),
                    "is_current": key == current,
                    "multimodal": str(cfg.get("multimodal") or "no") == "yes",
                }
                for key, cfg in models.items()
                if isinstance(cfg, dict)
            ],
        }

    def set_model_role(
        self,
        app_components: Any,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        role = str(body.get("role") or "").strip().lower()
        model_name = str(body.get("model_name") or "").strip()
        if role not in ("chat", "vision", "video", "tts"):
            raise ModelConfigError("role 只支持 chat / vision / video / tts", status=400)
        if not model_name and role == "chat":
            raise ModelConfigError(
                "语言模型不能取消——必须保留一个，请点击其它模型切换", status=400
            )

        settings = self._load_settings()

        # Unassign vision / video / tts when model_name is empty
        if not model_name:
            return self._unassign_role(app_components, settings, role)

        models = settings.get("models")
        if not isinstance(models, dict) or not models:
            raise ModelConfigError("还没有配置任何提供商", status=400)

        default_model = settings.get("default_model")
        target_key = str(body.get("key") or "").strip()
        if not target_key or not isinstance(models.get(target_key), dict):
            target_key = default_model if isinstance(models.get(default_model), dict) else next(iter(models))
        template = models[target_key]

        if role == "chat":
            return self._assign_chat_role(
                app_components, settings, models, target_key, default_model, model_name
            )
        if role == "tts":
            return self._assign_tts_role(body, template, target_key, model_name)
        return self._assign_media_role(
            app_components, settings, body, template, target_key, role, model_name
        )

    def _unassign_role(
        self,
        app_components: Any,
        settings: dict[str, Any],
        role: str,
    ) -> dict[str, Any]:
        adv = settings.setdefault("advanced", {})
        if role == "tts":
            store = self._tts_store()
            provs = store.load_providers()
            enabled = next((p for p in provs if p.enabled), None)
            if enabled is None:
                raise ModelConfigError("当前没有启用的语音服务商", status=400)
            provs = [p for p in provs if p.name != enabled.name]
            store.save_providers(provs)
            logger.info(f"WebUI 语音模型取消分配（移除 {enabled.name}）")
            return {
                "ok": True,
                "role": "tts",
                "model_name": "",
                "message": "已取消语音合成模型",
            }
        field = "vision_model" if role == "vision" else "video_model"
        adv.pop(field, None)
        self._save_settings(settings)
        if role == "vision":
            if isinstance(getattr(app_components, "advanced_config", None), dict):
                app_components.advanced_config["vision_model"] = {}
            vision = getattr(app_components, "vision_manager", None)
            if vision is not None and hasattr(vision, "update_config"):
                vision.update_config({})
        label = "备用识别模型" if role == "vision" else "视频识别模型"
        logger.info(f"WebUI {label}已取消分配")
        return {
            "ok": True,
            "role": role,
            "model_name": "",
            "message": f"已取消{label}",
        }

    def _assign_chat_role(
        self,
        app_components: Any,
        settings: dict[str, Any],
        models: dict[str, Any],
        target_key: str,
        default_model: str | None,
        model_name: str,
    ) -> dict[str, Any]:
        if target_key != default_model:
            settings["default_model"] = target_key
        models[target_key]["model_name"] = model_name
        if not settings.get("default_model") or settings.get("default_model") not in models:
            settings["default_model"] = target_key
        self._save_settings(settings)

        hot = False
        try:
            registry = getattr(app_components, "registry", None)
            if registry is not None and hasattr(registry, "reload_entry"):
                new_llm = registry.reload_entry(target_key, models[target_key])
                if new_llm is not None:
                    hot = True
                    sync_active_llm(
                        app_components,
                        new_llm,
                        multimodal_declared=str(models[target_key].get("multimodal") or "no"),
                        call_activate=True,
                    )
            elif registry is not None and hasattr(registry, "load_config"):
                registry.load_config(self.settings_path)
                new_llm = registry.get(target_key) if hasattr(registry, "get") else None
                if new_llm is not None:
                    hot = True
                    sync_active_llm(
                        app_components,
                        new_llm,
                        multimodal_declared=str(models[target_key].get("multimodal") or "no"),
                        call_activate=True,
                    )
        except Exception as exc:
            logger.warning(f"hot switch main model failed: {exc}")

        if not hot:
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
            except Exception as exc:
                logger.warning(f"hot switch main model (legacy) failed: {exc}")

        logger.info(
            f"WebUI 语言模型 -> {model_name}（{target_key}，"
            f"{'已热切换' if hot else '重启后生效'}）"
        )
        vision = getattr(app_components, "vision_manager", None)
        return {
            "ok": True,
            "role": "chat",
            "key": target_key,
            "model_name": model_name,
            "hot_switched": hot,
            "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
            "message": f"语言模型已切换为 {model_name}" + ("，立即生效" if hot else "（重启后生效）"),
        }

    def _assign_tts_role(
        self,
        body: dict[str, Any],
        template: dict[str, Any],
        current_key: str,
        model_name: str,
    ) -> dict[str, Any]:
        base_url = str(body.get("base_url") or template.get("base_url") or "").rstrip("/")
        api_key = resolve_config_secret(
            template,
            env_value=os.getenv(f"{current_key.upper()}_API_KEY", ""),
            manager=self._secret_manager(),
        )
        store = self._tts_store()
        providers = store.load_providers()
        found = next((p for p in providers if p.name == model_name), None)
        voice = found.voice if found else ""
        entry = TTSProvider(
            name=model_name,
            type="openai",
            api_key=api_key,
            base_url=base_url or "https://api.openai.com",
            model=model_name,
            voice=voice or "alloy",
            enabled=True,
        )
        providers = [p for p in providers if p.name != model_name]
        providers.insert(0, entry)
        store.save_providers(providers)
        logger.info(f"WebUI 语音模型 -> {model_name}（已置为当前语音服务商）")
        return {
            "ok": True,
            "role": "tts",
            "model_name": model_name,
            "base_url": entry.base_url,
            "message": (
                f"语音模型已设为 {model_name}（已置为当前语音服务商）"
                "｜注意：这里必须选语音合成模型（如 tts-1 / gpt-4o-mini-tts），"
                "普通聊天模型无法合成语音"
            ),
        }

    def _assign_media_role(
        self,
        app_components: Any,
        settings: dict[str, Any],
        body: dict[str, Any],
        template: dict[str, Any],
        current_key: str,
        role: str,
        model_name: str,
    ) -> dict[str, Any]:
        provider = str(template.get("provider") or "openai")
        base_url = str(body.get("base_url") or template.get("base_url") or "").rstrip("/")
        entry: dict[str, Any] = {
            "provider": provider,
            "model_name": model_name,
            "base_url": base_url,
        }
        ref = str(template.get("api_key_ref") or "").strip()
        if ref:
            entry["api_key_ref"] = ref
        elif template.get("api_key"):
            entry["api_key"] = template.get("api_key")

        adv = settings.setdefault("advanced", {})
        field = "vision_model" if role == "vision" else "video_model"
        existing = adv.get(field)
        if isinstance(existing, dict):
            if existing.get("provider"):
                provider = str(existing.get("provider"))
            if existing.get("api_key_ref") and not entry.get("api_key_ref"):
                entry["api_key_ref"] = str(existing.get("api_key_ref"))
            elif existing.get("api_key") and not entry.get("api_key"):
                entry["api_key"] = str(existing.get("api_key"))
        entry["provider"] = provider
        adv[field] = entry
        self._save_settings(settings)

        if role == "vision":
            if isinstance(getattr(app_components, "advanced_config", None), dict):
                app_components.advanced_config["vision_model"] = dict(entry)
            vision = getattr(app_components, "vision_manager", None)
            if vision is not None and hasattr(vision, "update_config"):
                runtime_entry = dict(entry)
                resolved_key = resolve_config_secret(
                    entry,
                    env_value=os.getenv(f"{current_key.upper()}_API_KEY", ""),
                    manager=self._secret_manager(),
                )
                if resolved_key:
                    runtime_entry["api_key"] = resolved_key
                    runtime_entry.pop("api_key_ref", None)
                vision.update_config(runtime_entry)
        else:
            logger.info(f"WebUI 视频识别模型 -> {model_name}（暂未接入识别链路）")

        vision = getattr(app_components, "vision_manager", None)
        return {
            "ok": True,
            "role": role,
            "model_name": model_name,
            "base_url": base_url,
            "image_chain": str(getattr(vision, "image_chain", "") or "") if vision is not None else "",
            "message": "视频识别模型已保存（识别链路尚未接入）" if role == "video" else "备用识别模型已保存",
        }

    def delete_model_provider(
        self,
        app_components: Any,
        model_key: str,
    ) -> dict[str, Any]:
        settings = self._load_settings()
        models = settings.get("models", {})
        if not isinstance(models, dict):
            models = {}
        if model_key not in models:
            raise ModelConfigError("model key not found", status=404)

        removed = models[model_key]
        reference = str(removed.get("api_key_ref") or "") if isinstance(removed, dict) else ""
        was_default = settings.get("default_model") == model_key
        removed_provider = str(removed.get("provider") or "") if isinstance(removed, dict) else ""
        del models[model_key]
        if was_default:
            settings["default_model"] = next(iter(models), None)

        adv = settings.setdefault("advanced", {})
        removed_name = str(removed.get("model_name") or "") if isinstance(removed, dict) else ""
        cleaned_roles: list[str] = []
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

        self._save_settings(settings)
        if reference:
            self._secret_manager().delete(reference)

        if "vision_model" in cleaned_roles:
            vision = getattr(app_components, "vision_manager", None)
            if vision is not None:
                if hasattr(vision, "update_config"):
                    vision.update_config({})
                if isinstance(getattr(app_components, "advanced_config", None), dict):
                    app_components.advanced_config.pop("vision_model", None)

        restart_required = was_default
        registry = getattr(app_components, "registry", None)
        if registry is not None and hasattr(registry, "load_config"):
            try:
                registry.load_config(self.settings_path)
                remaining = list(getattr(registry, "available_models", []))
                if remaining:
                    new_llm = registry.get()
                    cur_key = settings.get("default_model")
                    declared = str(
                        (models.get(cur_key) or {}).get("multimodal") or "auto"
                    ).strip().lower()
                    sync_active_llm(
                        app_components,
                        new_llm,
                        multimodal_declared=declared,
                        call_activate=True,
                    )
                else:
                    sync_active_llm(
                        app_components,
                        None,
                        multimodal_declared="auto",
                        call_activate=False,
                    )
                restart_required = False
            except Exception as exc:
                logger.warning(f"provider delete registry reload failed: {exc}")
                restart_required = was_default

        logger.info(f"WebUI model provider deleted: key={model_key}")
        return {
            "ok": True,
            "current": settings.get("default_model"),
            "restart_required": restart_required,
            "cleaned_roles": cleaned_roles,
        }


__all__ = [
    "ModelConfigError",
    "ModelConfigService",
    "normalize_multimodal",
    "sync_active_llm",
]
