"""人设与会话路由域。"""

from __future__ import annotations

import re
import uuid

from aiohttp import web
from loguru import logger

from core.config import DEFAULT_PERSONA_ID
from core.persona.models import Persona
from webui.stores.common import AVATAR_DIR
from webui.stores.state_scope import (
    _memory_scope_from_conversation,
    _storage_user_id_from_binding,
)
from webui.stores.wechat_accounts import _get_wechat_accounts_config

_PERSONA_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
AVATAR_CONTENT_TYPE_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}
AVATAR_MAX_SIZE = 2 * 1024 * 1024  # 2MB


def _is_valid_persona_id(persona_id: str) -> bool:
    return bool(persona_id and _PERSONA_ID_RE.fullmatch(persona_id))


def register(routes, app_components):
    @routes.get("/api/persona")
    async def list_personas(_request):
        """返回人设列表。"""
        try:
            personas = app_components.persona_loader.list_all()
            items = []
            for p in personas:
                summary = ""
                bg = (getattr(p, "background", "") or "").strip()
                if bg:
                    summary = bg.splitlines()[0][:60]
                items.append({
                    "id": p.id,
                    "name": p.name,
                    "avatar": getattr(p, "avatar", "") or "",
                    "age": getattr(p, "age", None),
                    "gender": getattr(p, "gender", "") or "",
                    "occupation": getattr(p, "occupation", "") or "",
                    "personality": list(getattr(p, "personality", []) or []),
                    "relationship_level": getattr(p, "relationship_level", None),
                    "summary": summary,
                })
            return web.json_response(items)
        except Exception as e:
            logger.error(f"WebUI list_personas error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    # 注意：固定路径 /api/persona/tags 与 /api/persona/tags/preview 必须注册在
    # /api/persona/{persona_id} 之前，否则会被动态路由吞掉。
    @routes.get("/api/persona/tags")
    async def get_persona_tags(_request):
        """返回性格标签选择器所需的全部元数据。"""
        try:
            from core.persona.tags import (
                is_v2,
                max_tags,
                mutex_groups,
                tag_names,
                tag_specs,
            )

            return web.json_response(
                {
                    "version": 2 if is_v2() else 1,
                    "tags": tag_names(),
                    "specs": tag_specs(),
                    "max_tags": max_tags(),
                    "mutex_groups": mutex_groups(),
                }
            )
        except Exception as e:
            logger.error(f"WebUI get_persona_tags error: {e}")
            return web.json_response(
                {"version": 1, "tags": [], "specs": [], "max_tags": 3, "mutex_groups": []}
            )

    @routes.post("/api/persona/tags/preview")
    async def preview_persona_tags(request):
        """把选中的标签翻译成三组可编辑草稿，**不落库**。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid JSON"}, status=400)
        try:
            from core.persona.tags import preview_persona_tags as _preview_tags

            tags = body.get("tags") or []
            if not isinstance(tags, list):
                tags = [tags]
            tags = [str(t).strip() for t in tags if str(t).strip()]
            return web.json_response(_preview_tags(tags))
        except Exception as e:
            logger.error(f"WebUI preview_persona_tags error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/persona/{persona_id}")
    async def get_persona(request):
        """返回单个人设的 USER_FIELDS（脱敏，不含 ADVANCED_FIELDS）。"""
        persona_id = request.match_info["persona_id"]
        try:
            persona = app_components.persona_loader.get(persona_id)
            if not persona:
                return web.json_response({"error": "persona not found"}, status=404)
            data = {f: getattr(persona, f, None) for f in app_components.persona_loader.USER_FIELDS}
            data["id"] = persona.id
            return web.json_response(data)
        except Exception as e:
            logger.error(f"WebUI get_persona error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/persona/{persona_id}/advanced")
    async def get_persona_advanced(request):
        """返回单个人设的 ADVANCED_FIELDS（高级折叠区用）。"""
        persona_id = request.match_info["persona_id"]
        try:
            persona = app_components.persona_loader.get(persona_id)
            if not persona:
                return web.json_response({"error": "persona not found"}, status=404)
            data = {f: getattr(persona, f, None) for f in app_components.persona_loader.ADVANCED_FIELDS}
            return web.json_response(data)
        except Exception as e:
            logger.error(f"WebUI get_persona_advanced error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/persona/{persona_id}")
    async def update_persona(request):
        """更新人设字段。"""
        persona_id = request.match_info["persona_id"]
        try:
            persona = app_components.persona_loader.get(persona_id)
            if not persona:
                return web.json_response({"error": "persona not found"}, status=404)
            body = await request.json()
            fields = body.get("fields", {})
            loader = app_components.persona_loader
            allowed = loader.USER_FIELDS | loader.ADVANCED_FIELDS
            invalid = set(fields.keys()) - allowed
            if invalid:
                return web.json_response(
                    {"error": f"invalid fields: {invalid}"}, status=400
                )
            updated = loader.update(persona_id, **fields)
            return web.json_response({"ok": True, "persona": {"id": updated.id, "name": updated.name}})
        except Exception as e:
            logger.error(f"WebUI update_persona error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/persona")
    async def create_persona(request):
        """新建人设。"""
        try:
            body = await request.json()
            persona_id = str(body.get("id") or "").strip()
            name = str(body.get("name") or "").strip()
            if not name:
                return web.json_response({"error": "name required"}, status=400)

            generated = False
            if not persona_id:
                base = "".join(c for c in name.lower() if c.isalnum()) or "persona"
                if not (base.isascii() and base[0].isalpha()):
                    base = "persona"
                base = base[:57]
                persona_id = f"{base}_{uuid.uuid4().hex[:6]}"
                generated = True
            elif not _is_valid_persona_id(persona_id):
                return web.json_response(
                    {"error": "invalid persona_id"}, status=400
                )

            loader = app_components.persona_loader
            if loader.get(persona_id):
                return web.json_response(
                    {"error": "persona id already exists"}, status=409
                )

            description = str(body.get("description") or "").strip()
            personality = body.get("personality") or []
            if not isinstance(personality, list):
                personality = [personality] if personality else []
            personality = [str(t).strip() for t in personality if str(t).strip()]

            drafts = body.get("drafts")
            if not isinstance(drafts, dict):
                drafts = {}

            persona = Persona(id=persona_id, name=name, personality=personality)
            if description:
                persona.background = description
            if personality or drafts:
                from core.persona.tags import apply_drafts, apply_persona_tags

                merged = apply_persona_tags(persona.model_dump(), personality)
                apply_drafts(merged, drafts)
                persona = Persona(**merged)
            loader.add(persona)
            logger.info(
                f"WebUI persona created: {persona_id} "
                f"(tags={personality}, drafts={sorted(drafts)})"
            )
            return web.json_response(
                {
                    "ok": True,
                    "generated_id": generated,
                    "persona": {"id": persona.id, "name": persona.name},
                }
            )
        except Exception as e:
            logger.error(f"WebUI create_persona error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.delete("/api/persona/{persona_id}")
    async def delete_persona(request):
        """删除人设。不允许删除 DEFAULT_PERSONA_ID 或最后一个人设。"""
        persona_id = request.match_info["persona_id"]
        if not _is_valid_persona_id(persona_id):
            return web.json_response({"error": "invalid persona_id"}, status=400)
        loader = app_components.persona_loader
        if not loader.get(persona_id):
            return web.json_response({"error": "persona not found"}, status=404)
        if persona_id == DEFAULT_PERSONA_ID:
            return web.json_response(
                {"error": "不能删除默认人设"}, status=409
            )
        if len(loader.list_all()) <= 1:
            return web.json_response(
                {"error": "至少保留一个人设"}, status=409
            )
        assigned_accounts = [
            account["id"] for account in _get_wechat_accounts_config()
            if account.get("persona_id") == persona_id
        ]
        if assigned_accounts:
            return web.json_response(
                {"error": "这个角色仍被微信账号使用，请先为账号选择其他角色"},
                status=409,
            )
        store = getattr(app_components, "conversation_store", None)
        if store is not None and any(
            binding.persona_id == persona_id for binding in store.list()
        ):
            return web.json_response(
                {"error": "这个角色仍有对话记录，请先删除对应对话"},
                status=409,
            )
        deleted = loader.delete(persona_id)
        if not deleted:
            return web.json_response({"error": "delete failed"}, status=500)
        logger.info(f"WebUI persona deleted: {persona_id}")
        return web.json_response({"ok": True})

    @routes.post("/api/persona/{persona_id}/avatar")
    async def upload_persona_avatar(request):
        """上传人设头像。multipart/form-data, field 'file', <2MB, png/jpg/webp。"""
        persona_id = request.match_info["persona_id"]
        if not _is_valid_persona_id(persona_id):
            return web.json_response({"error": "invalid persona_id"}, status=400)
        loader = app_components.persona_loader
        if not loader.get(persona_id):
            return web.json_response({"error": "persona not found"}, status=404)

        try:
            reader = await request.multipart()
        except (AssertionError, ValueError):
            return web.json_response({"error": "invalid multipart request"}, status=400)

        file_part = None
        async for part in reader:
            if part.name == "file":
                file_part = part
                break
        if file_part is None:
            return web.json_response({"error": "no file field"}, status=400)

        content_type = (
            (file_part.headers.get("Content-Type") or "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        ext = AVATAR_CONTENT_TYPE_EXT.get(content_type)
        if ext is None:
            return web.json_response(
                {"error": f"unsupported content type: {content_type}"}, status=415
            )

        AVATAR_DIR.mkdir(parents=True, exist_ok=True)
        temp_path = AVATAR_DIR / f".tmp_{persona_id}_{uuid.uuid4().hex}.{ext}"
        avatar_path = AVATAR_DIR / f"{persona_id}.{ext}"
        size = 0
        too_large = False
        try:
            with open(temp_path, "wb") as f:
                while True:
                    chunk = await file_part.read_chunk()
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > AVATAR_MAX_SIZE:
                        too_large = True
                        break
                    f.write(chunk)

            if too_large:
                temp_path.unlink(missing_ok=True)
                return web.json_response(
                    {"error": "file too large (max 2MB)"}, status=413
                )

            for old in AVATAR_DIR.glob(f"{persona_id}.*"):
                if old != temp_path and old != avatar_path:
                    old.unlink(missing_ok=True)
            temp_path.replace(avatar_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

        avatar_url = f"/avatars/{persona_id}.{ext}"
        loader.update(persona_id, avatar=avatar_url)
        logger.info(f"WebUI avatar uploaded for {persona_id}: {avatar_url}")
        return web.json_response({"ok": True, "avatar_url": avatar_url})

    @routes.delete("/api/persona/{persona_id}/avatar")
    async def delete_persona_avatar(request):
        """删除人设头像文件 + 清空 avatar 字段。"""
        persona_id = request.match_info["persona_id"]
        if not _is_valid_persona_id(persona_id):
            return web.json_response({"error": "invalid persona_id"}, status=400)
        loader = app_components.persona_loader
        persona = loader.get(persona_id)

        AVATAR_DIR.mkdir(parents=True, exist_ok=True)
        for old in AVATAR_DIR.glob(f"{persona_id}.*"):
            old.unlink(missing_ok=True)

        if not persona:
            return web.json_response({"error": "persona not found"}, status=404)

        loader.update(persona_id, avatar="")
        logger.info(f"WebUI avatar deleted for {persona_id}")
        return web.json_response({"ok": True})

    @routes.get("/api/conversations")
    async def list_conversations(_request):
        """返回所有会话绑定，每条附带 persona name。"""
        try:
            store = app_components.conversation_store
            persona_loader = app_components.persona_loader
            bindings = store.list()
            result = []
            for b in bindings:
                d = b.to_dict()
                persona = persona_loader.get(b.persona_id) if persona_loader else None
                d["persona_name"] = getattr(persona, "name", "") if persona else ""
                result.append(d)
            return web.json_response(result)
        except Exception as e:
            logger.error(f"WebUI list_conversations error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.get("/api/conversations/{conversation_id}")
    async def get_conversation(request):
        """返回单个会话绑定详情。"""
        conversation_id = request.match_info["conversation_id"]
        try:
            store = app_components.conversation_store
            b = store.get(conversation_id)
            if not b:
                return web.json_response(
                    {"error": "conversation not found"}, status=404
                )
            d = b.to_dict()
            persona_loader = app_components.persona_loader
            persona = persona_loader.get(b.persona_id) if persona_loader else None
            d["persona_name"] = getattr(persona, "name", "") if persona else ""
            return web.json_response(d)
        except Exception as e:
            logger.error(f"WebUI get_conversation error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.post("/api/conversations")
    async def create_conversation(request):
        """创建会话绑定。"""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)

        platform = str(body.get("platform", "")).strip()
        account_id = str(body.get("account_id", "")).strip()
        contact_id = str(body.get("contact_id", "")).strip()
        persona_id = str(body.get("persona_id", "")).strip()
        if not (platform and persona_id):
            return web.json_response(
                {"error": "platform and persona_id are required"}, status=400
            )

        if platform == "web" and not contact_id:
            contact_id = persona_id
        elif not contact_id:
            return web.json_response(
                {"error": "contact_id is required for WeChat conversations"},
                status=400,
            )

        try:
            store = app_components.conversation_store
            binding = store.create(platform, account_id, contact_id, persona_id)
            return web.json_response(binding.to_dict())
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=409)
        except Exception as e:
            logger.error(f"WebUI create_conversation error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.patch("/api/conversations/{conversation_id}")
    async def update_conversation(request):
        """更新会话绑定。"""
        conversation_id = request.match_info["conversation_id"]
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)

        persona_id = body.get("persona_id")
        title = body.get("title")

        if not persona_id and title is None:
            return web.json_response(
                {"error": "persona_id or title is required"}, status=400
            )

        try:
            store = app_components.conversation_store
            binding = None
            if persona_id:
                binding = store.update_persona(conversation_id, persona_id)
                if not binding:
                    return web.json_response(
                        {"error": "conversation not found"}, status=404
                    )
            if title is not None:
                binding = store.rename(conversation_id, title)
                if not binding:
                    return web.json_response(
                        {"error": "conversation not found"}, status=404
                    )
            return web.json_response(binding.to_dict())
        except Exception as e:
            logger.error(f"WebUI update_conversation error: {e}")
            return web.json_response({"error": str(e)}, status=500)

    @routes.delete("/api/conversations/{conversation_id}")
    async def delete_conversation(request):
        """删除会话绑定并在无其他会话共享时清理 chat_history。"""
        conversation_id = request.match_info["conversation_id"]
        try:
            store = app_components.conversation_store
            binding = store.get(conversation_id)
            if not binding:
                return web.json_response(
                    {"error": "conversation not found"}, status=404
                )
            ok = store.delete(conversation_id)
            if not ok:
                return web.json_response(
                    {"error": "conversation not found"}, status=404
                )

            chat_history = getattr(app_components, "chat_history", None)
            if chat_history is not None:
                try:
                    uid = _storage_user_id_from_binding(binding)
                    scope_uid = _memory_scope_from_conversation(
                        conversation_id, app_components, uid, binding.persona_id,
                    )
                    storage_key = scope_uid or uid
                    remaining_bindings = store.list() if hasattr(store, "list") else []
                    shared = False
                    for other in remaining_bindings:
                        other_uid = _storage_user_id_from_binding(other)
                        other_scope = _memory_scope_from_conversation(
                            getattr(other, "conversation_id", None),
                            app_components,
                            other_uid,
                            getattr(other, "persona_id", None),
                        )
                        if (other_scope or other_uid) == storage_key:
                            shared = True
                            break
                    if not shared:
                        chat_history.delete_user(storage_key)
                except Exception as e:
                    logger.warning(
                        f"WebUI: clean chat_history for conv {conversation_id} failed: {e}"
                    )
            return web.json_response({"ok": True})
        except Exception as e:
            logger.error(f"WebUI delete_conversation error: {e}")
            return web.json_response({"error": str(e)}, status=500)
