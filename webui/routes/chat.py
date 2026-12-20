"""对话与上传路由域。"""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from pathlib import Path

from aiohttp import web
from loguru import logger

from core.config import DATA_DIR, DEFAULT_PERSONA_ID
from core.llm.base import reset_llm_request_id, set_llm_request_id
from core.multimodal.tts import parse_voice_markers
from core.multimodal.vision import VisionManager
from webui.stores.common import (
    ALLOWED_IMAGE_TYPES,
    MAX_IMAGE_UPLOAD_SIZE,
    get_pipeline,
)
from webui.stores.state_scope import (
    _ConversationNotFound,
    _effective_scope,
    _guard_client_identity,
    _memory_scope_from_conversation,
    _resolve_scoped_user_id,
    _resolve_user_id_from_conversation,
    _scope_registry,
)
from webui.stores.tts_store import _synthesize_for_chat

_IMAGE_EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _vision_failed(vision_result: str) -> bool:
    """视觉结果是否属于失败/未配置（不应喂给主模型，否则会诱发幻觉）。"""
    s = str(vision_result or "").strip()
    return (
        not s
        or s.startswith("[图片识别失败")
        or s.startswith("[图片识别未配置")
    )


def _message_blocks(m: dict) -> list[dict]:
    """把存储层消息组装为 PawzoChat 式 content blocks（API 输出层）。"""
    blocks: list[dict] = []
    if m.get("image"):
        blocks.append({"type": "image", "url": m["image"]})
    st = m.get("sticker")
    if st:
        blocks.append({
            "type": "emoji",
            **{k: st[k] for k in ("pack", "emotion", "filename", "url") if st.get(k)},
        })
    text = str(m.get("content") or "")
    placeholder = (
        (m.get("image") and text.strip() == "[图片]")
        or (st and text.strip() in ("[表情]", ""))
        or (m.get("voice") and text.strip() == "[语音]")
    )
    if text.strip() and not placeholder:
        blocks.append({"type": "text", "text": text})
    if m.get("voice_url") or m.get("voice"):
        blocks.append({"type": "voice", "url": m.get("voice_url") or m.get("voice")})
    if not blocks and text:
        blocks.append({"type": "text", "text": text})
    return blocks


def register(routes, app_components):
    sticker_service = getattr(app_components, "sticker_service", None)
    pending_images = {}

    def _patch_desc_later(entry) -> None:
        """后台等描述完成并回填历史（直连路径用：回复不等描述）。"""
        history = getattr(app_components, "chat_history", None)
        if history is None or not hasattr(history, "update_image_desc"):
            return

        async def _patch():
            try:
                vision_result = await entry["desc_task"]
            except Exception as e:
                logger.error(f"Pending image vision task failed: {e}")
                return
            if _vision_failed(vision_result):
                return
            desc = VisionManager.single_line_description(vision_result)
            for delay in (0, 2.0, 5.0):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    if history.update_image_desc(entry["history_uid"], entry["url"], desc):
                        return
                except Exception as e:
                    logger.error(f"Patch image_desc failed: {e}")
                    return
            logger.warning(
                f"image_desc patch missed after retries: {entry['url']}"
            )

        asyncio.create_task(_patch())

    async def _consume_pending_image(entry, text: str = "") -> None:
        """处理一张待聚合图片（看门兜底/多图强制消费）。"""
        vision = getattr(app_components, "vision_manager", None)
        history = getattr(app_components, "chat_history", None)
        url = entry["url"]
        persona_id = entry["persona_id"]
        scope_key = entry.get("scope_id") or ""
        lock_scope = _effective_scope(
            entry.get("effective_scope") or scope_key,
            entry.get("user_id") or "",
        )
        pipeline = get_pipeline(app_components)
        try:
            parameters = inspect.signature(pipeline.process).parameters
        except (AttributeError, TypeError, ValueError):
            parameters = {}
        kwargs = {}
        if scope_key and "scope_id" in parameters:
            kwargs["scope_id"] = scope_key

        async def _run_locked(fn):
            return await _scope_registry(app_components).submit(
                lock_scope, uuid.uuid4().hex, fn, dedup=False,
            )

        if vision is not None and vision.main_is_multimodal:
            _patch_desc_later(entry)
            kwargs_native = dict(kwargs)
            if "image" in parameters:
                kwargs_native["image"] = url
            if "image_path" in parameters:
                kwargs_native["image_path"] = entry.get("path")
            if "attach_image" in parameters:
                kwargs_native["attach_image"] = True

            async def _run_native():
                await pipeline.process(
                    entry["user_id"], text or "[图片]", persona_id,
                    **kwargs_native,
                )

            try:
                await _run_locked(_run_native)
            except Exception as e:
                logger.error(f"Pending image process failed: {e}")
            return

        try:
            vision_result = await entry["desc_task"]
        except Exception as e:
            logger.error(f"Pending image vision task failed: {e}")
            vision_result = ""
        failed = _vision_failed(vision_result)

        async def _run_fallback():
            if failed:
                if history is not None:
                    history.add_message(
                        entry["history_uid"], "user", text or "[图片]",
                        platform="web", persona_id=persona_id, image=url,
                    )
                    history.add_message(
                        entry["history_uid"], "assistant",
                        "图片识别失败了，稍后再发一次试试~",
                        platform="web", persona_id=persona_id,
                    )
                return
            desc = VisionManager.single_line_description(vision_result)
            await pipeline.process(
                entry["user_id"], text or "[图片]", persona_id,
                image=url, image_desc=desc, **kwargs,
            )

        try:
            await _run_locked(_run_fallback)
        except Exception as e:
            logger.error(f"Pending image process failed: {e}")

    @routes.get("/api/history")
    async def get_history(request):
        """返回当前用户的消息历史（脱敏，不含 emotion 内部元数据）。"""
        try:
            try:
                user_id, _conv, _pid = _resolve_scoped_user_id(
                    request.query.get("conversation_id"), app_components,
                    fallback_persona_id=(
                        request.query.get("persona_id") or DEFAULT_PERSONA_ID
                    ),
                )
            except _ConversationNotFound as e:
                return web.json_response(
                    {"error": f"conversation not found: {e}"}, status=404
                )
            forged = _guard_client_identity(
                request.query.get("user_id"), user_id, where="/api/history",
            )
            if forged is not None:
                return forged
            msgs = app_components.chat_history.get_messages(user_id)
            sanitized = []
            for m in msgs:
                item = {
                    "role": m.get("role"),
                    "content": m.get("content"),
                    "timestamp": m.get("timestamp"),
                    "blocks": _message_blocks(m),
                    **({"sticker": m["sticker"]} if m.get("sticker") else {}),
                    **({"image": m["image"]} if m.get("image") else {}),
                    **({"voice": m["voice"]} if m.get("voice") else {}),
                    **({"platform": m["platform"]} if m.get("platform") else {}),
                }
                sanitized.append(item)
            return web.json_response({"messages": sanitized})
        except Exception as e:
            logger.error(f"WebUI get_history error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.delete("/api/history/last")
    async def delete_last_message_pair(request):
        """删除最后一对消息（user+assistant），用于前端"重新生成"场景。"""
        try:
            conversation_id = request.query.get("conversation_id")
            try:
                resolved_user, _conv, _pid = _resolve_user_id_from_conversation(
                    conversation_id, app_components,
                    fallback_persona_id=(
                        request.query.get("persona_id") or DEFAULT_PERSONA_ID
                    ),
                )
            except _ConversationNotFound as e:
                return web.json_response(
                    {"error": f"conversation not found: {e}"}, status=404
                )
            scope_id = _memory_scope_from_conversation(
                _conv, app_components, resolved_user, _pid,
            )
            effective_scope = _effective_scope(scope_id, resolved_user)
            user_id = effective_scope
            forged = _guard_client_identity(
                request.query.get("user_id"), user_id, where="/api/history/last",
            )
            if forged is not None:
                return forged
            registry = _scope_registry(app_components)
            async with registry.run_exclusive(effective_scope):
                app_components.chat_history.delete_last_messages(user_id)
                remaining = app_components.chat_history.get_messages(user_id)
            return web.json_response({"ok": True, "remaining": len(remaining)})
        except Exception as e:
            logger.error(f"WebUI delete_last error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/events")
    async def sse_events(request):
        """SSE 实时事件流：订阅当前 scope 的 history_changed 事件。"""
        try:
            user_id, _conv, _pid = _resolve_scoped_user_id(
                request.query.get("conversation_id"), app_components,
                fallback_persona_id=(
                    request.query.get("persona_id") or DEFAULT_PERSONA_ID
                ),
            )
        except _ConversationNotFound as e:
            return web.json_response(
                {"error": f"conversation not found: {e}"}, status=404
            )
        scope_id = user_id

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        from core.runtime import event_bus
        queue = event_bus.subscribe(scope_id)
        logger.info(f"SSE subscribed: scope={scope_id!r} user={user_id!r}")
        try:
            await response.write(
                f"data: {json.dumps({'type': 'connected'})}\n\n".encode("utf-8")
            )
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15)
                    await response.write(
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                    )
                except asyncio.TimeoutError:
                    await response.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception as e:
            logger.debug(f"SSE stream ended: {e}")
        finally:
            event_bus.unsubscribe(scope_id, queue)
            try:
                await response.write_eof()
            except Exception:
                pass
        return response

    @routes.post("/api/chat")
    async def chat(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)

        content = (body.get("content") or "").strip()
        if not content:
            return web.json_response({"error": "content is required"}, status=400)
        _mlines = [ln.strip() for ln in content.split("\n") if ln.strip()]
        if len(_mlines) > 1:
            logger.info(
                "WebUI chat multi-line fingerprint: {} 行 | {}",
                len(_mlines), " | ".join(ln[:6] for ln in _mlines),
            )
        body_persona_id = body.get("persona_id") or DEFAULT_PERSONA_ID
        try:
            user_id, _conv, binding_persona_id = _resolve_user_id_from_conversation(
                body.get("conversation_id"), app_components,
                fallback_persona_id=body_persona_id,
            )
        except _ConversationNotFound as e:
            return web.json_response(
                {"error": f"conversation not found: {e}"}, status=404
            )
        persona_id = binding_persona_id or body_persona_id
        scope_id = _memory_scope_from_conversation(
            _conv, app_components, user_id, persona_id,
        )
        effective_scope = _effective_scope(scope_id, user_id)
        forged = _guard_client_identity(body.get("user_id"), user_id, where="/api/chat")
        if forged is not None:
            return forged
        sticker_meta = None
        raw_sticker = body.get("sticker")
        if isinstance(raw_sticker, dict):
            if sticker_service is None:
                return web.json_response({"error": "invalid sticker"}, status=400)
            try:
                sticker_service.resolve(
                    str(raw_sticker.get("pack", "")),
                    str(raw_sticker.get("emotion", "")),
                    str(raw_sticker.get("filename", "")),
                )
                sticker_meta = {
                    "pack": str(raw_sticker.get("pack")),
                    "emotion": str(raw_sticker.get("emotion")),
                    "filename": str(raw_sticker.get("filename")),
                    "url": (
                        f"/api/stickers/file/{raw_sticker.get('pack')}/"
                        f"{raw_sticker.get('emotion')}/{raw_sticker.get('filename')}"
                    ),
                }
            except (ValueError, FileNotFoundError):
                return web.json_response({"error": "invalid sticker"}, status=400)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        def on_token(token: str):
            loop.call_soon_threadsafe(queue.put_nowait, ("token", {"token": token}))

        def on_event(event: str, data: dict):
            loop.call_soon_threadsafe(queue.put_nowait, (event, data))

        pipeline = get_pipeline(app_components)
        registry = _scope_registry(app_components)
        request_id = str(
            body.get("request_id") or request.headers.get("X-Request-ID") or ""
        ).strip()
        dedup = bool(request_id)

        async def _generate():
            kwargs = {"on_token": on_token}
            try:
                parameters = inspect.signature(pipeline.process).parameters
            except (AttributeError, TypeError, ValueError):
                parameters = {}
            if "on_event" in parameters:
                kwargs["on_event"] = on_event
            if "sticker" in parameters:
                kwargs["sticker"] = sticker_meta
            if scope_id and "scope_id" in parameters:
                kwargs["scope_id"] = scope_id
            entry = pending_images.pop(effective_scope, None)
            if entry is not None:
                vision = getattr(app_components, "vision_manager", None)
                if vision is not None and vision.main_is_multimodal:
                    _patch_desc_later(entry)
                    if "image" in parameters:
                        kwargs["image"] = entry["url"]
                    if "image_path" in parameters:
                        kwargs["image_path"] = entry.get("path")
                    if "attach_image" in parameters:
                        kwargs["attach_image"] = True
                    logger.info("WebUI chat aggregated pending image (native vision)")
                else:
                    try:
                        vision_result = await entry["desc_task"]
                    except Exception as e:
                        logger.error(f"Pending image vision failed: {e}")
                        vision_result = ""
                    if _vision_failed(vision_result):
                        if "image_desc" in parameters:
                            kwargs["image_desc"] = "（图片识别失败，暂时无法看到这张图片的内容）"
                        if "image" in parameters:
                            kwargs["image"] = entry["url"]
                    else:
                        if "image" in parameters:
                            kwargs["image"] = entry["url"]
                        if "image_desc" in parameters:
                            kwargs["image_desc"] = VisionManager.single_line_description(
                                vision_result
                            )
                    logger.info("WebUI chat aggregated pending image for scope")
            _llm_req_token = set_llm_request_id(request_id)
            try:
                return await pipeline.process(
                    user_id, content, persona_id, **kwargs,
                )
            finally:
                reset_llm_request_id(_llm_req_token)

        async def _run():
            try:
                return await registry.submit(
                    effective_scope, request_id or uuid.uuid4().hex,
                    _generate, dedup=dedup and bool(effective_scope),
                )
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        task = asyncio.create_task(_run())

        async def _send(event: str, data: dict):
            payload = json.dumps(data, ensure_ascii=False)
            await response.write(
                f"event: {event}\ndata: {payload}\n\n".encode("utf-8")
            )

        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                await _send(event, data)
            reply, level = await task
            display_reply, want_voice = parse_voice_markers(reply)
            voice_url = None
            if want_voice and display_reply:
                try:
                    voice_url = await _synthesize_for_chat(persona_id, display_reply)
                except Exception as e:
                    logger.warning(f"chat TTS hook failed: {e}")
            await _send("done", {
                "reply": display_reply,
                "level": level,
                "voice_url": voice_url,
            })
        except Exception as e:
            logger.error(f"WebUI chat error: {e}")
            try:
                await _send("error", {"error": "暂时无法生成回复，请稍后重试"})
            except Exception:
                pass
        finally:
            if not task.done():
                task.cancel()
            try:
                await response.write_eof()
            except Exception:
                pass
        return response

    @routes.post("/api/upload/image")
    async def upload_image(request):
        vision = getattr(app_components, "vision_manager", None)
        attach_web_dir = DATA_DIR / "attachments" / "web"

        try:
            reader = await request.multipart()
        except (AssertionError, ValueError):
            return web.json_response({"error": "invalid multipart request"}, status=400)

        image_path: Path | None = None
        conversation_id = ""
        user_id_override = ""
        committed = False
        attach_web_dir.mkdir(parents=True, exist_ok=True)

        try:
            async for part in reader:
                if part.name == "image":
                    content_type = (
                        (part.headers.get("Content-Type") or "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    ext = _IMAGE_EXT_BY_CONTENT_TYPE.get(content_type)
                    if ext is None or content_type not in ALLOWED_IMAGE_TYPES:
                        return web.json_response({"error": "unsupported image type"}, status=415)
                    if image_path is not None:
                        image_path.unlink(missing_ok=True)
                        image_path = None
                    candidate_path = attach_web_dir / f"{uuid.uuid4().hex}{ext}"
                    size = 0
                    too_large = False
                    with open(candidate_path, "wb") as f:
                        while True:
                            chunk = await part.read_chunk()
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > MAX_IMAGE_UPLOAD_SIZE:
                                too_large = True
                                break
                            f.write(chunk)
                    if too_large:
                        candidate_path.unlink(missing_ok=True)
                        return web.json_response({"error": "image too large"}, status=413)
                    image_path = candidate_path
                elif part.name == "caption":
                    await part.text()
                elif part.name == "conversation_id":
                    conversation_id = (await part.text()).strip()
                elif part.name == "user_id":
                    user_id_override = (await part.text()).strip()

            if image_path is None:
                return web.json_response({"error": "no image"}, status=400)

            if vision is None:
                return web.json_response(
                    {"error": "视觉识别未配置"}, status=400
                )

            try:
                resolved_user_id, _conv, bound_persona_id = _resolve_user_id_from_conversation(
                    conversation_id, app_components,
                )
            except _ConversationNotFound as e:
                return web.json_response(
                    {"error": f"conversation not found: {e}"}, status=404
                )
            forged = _guard_client_identity(user_id_override, resolved_user_id, where="/api/upload")
            if forged is not None:
                return forged
            user_id = resolved_user_id
            persona_id = bound_persona_id or DEFAULT_PERSONA_ID
            scope_id = _memory_scope_from_conversation(
                _conv, app_components, resolved_user_id, persona_id,
            )
            effective_scope = _effective_scope(scope_id, user_id)
            history_user_id = effective_scope
            image_url = f"/attachments/web/{image_path.name}"

            vision_prompt = (
                "请客观描述这张图片的内容：画面里有什么、是什么场景、"
                "有什么值得注意的细节。只描述事实，不要加表情、语气和评价。"
            )
            desc_task = asyncio.create_task(
                vision.process(str(image_path), vision_prompt)
            )
            entry = {
                "url": image_url,
                "path": str(image_path),
                "desc_task": desc_task,
                "ts": asyncio.get_running_loop().time(),
                "user_id": user_id,
                "persona_id": persona_id,
                "history_uid": history_user_id,
                "scope_id": scope_id,
                "effective_scope": effective_scope,
            }
            old = pending_images.pop(effective_scope, None)
            if old is not None:
                asyncio.create_task(_consume_pending_image(old, text=""))
            pending_images[effective_scope] = entry
            committed = True

            _deb = float(
                (getattr(app_components, "advanced_config", {}) or {}).get("debounce_seconds", 3) or 3
            )
            _watchdog_delay = max(8.0, _deb + 3.0)

            async def _watchdog():
                await asyncio.sleep(_watchdog_delay)
                if pending_images.get(effective_scope) is entry:
                    pending_images.pop(effective_scope, None)
                    await _consume_pending_image(entry, text="")

            asyncio.create_task(_watchdog())
            logger.info(
                f"WebUI image accepted: {image_url} (watchdog {_watchdog_delay:.0f}s)"
            )
            return web.json_response({"ok": True, "image_url": image_url})
        finally:
            if not committed and image_path is not None:
                image_path.unlink(missing_ok=True)
