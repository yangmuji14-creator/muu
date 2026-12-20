"""WeChat Adapter — 微信适配器

基于 weixin-ilink 官方 SDK 实现微信 Bot 接入。

流程:
  1. 启动时显示二维码
  2. 用户扫码确认
  3. 保存凭证并启动长轮询
  4. 收到消息 → 通过 handler 回调处理
  5. 发送回复时自动回传 context_token

凭证存储:
  data/credentials/wechat.json — 扫码后自动保存
  data/credentials/wechat.json.sync — 长轮询游标（重启续传）
"""

import asyncio
import json
import os
import re
import signal as _signal
import threading
import time
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from core.config import CONFIG_DIR, DATA_DIR
from .base import BaseAdapter, AdapterMessage, AdapterConfig
from .segmenter import MessageSegmenter
from .wechat_auth import (
    ACCOUNT_ID_MAX_LEN as _ACCOUNT_ID_MAX_LEN,
    ACCOUNT_ID_MIN_LEN as _ACCOUNT_ID_MIN_LEN,
    ACCOUNT_ID_PATTERN as _ACCOUNT_ID_PATTERN,
    CREDENTIALS_DIR as _CREDENTIALS_DIR,
    SessionExpiredError,
    credential_paths_for,
    ensure_credentials_dir,
    extract_raw_wechat_id as _extract_raw_wechat_id,
    load_credentials as _load_credentials,
    perform_qr_login,
    persist_cursor as _persist_bot_cursor,
    probe_existing_bot,
    qrcode_to_terminal as _qrcode_to_terminal,
    validate_account_id as _validate_account_id,
)

# 附件文件名清洗：剔除路径分隔符、Windows 非法字符、控制字符与 ".." 路径遍历段
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# 多账号并发启动 weixin-ilink bot.run() 时，保护 signal.signal 不被竞态覆盖为 no-op
_SIGNAL_PATCH_LOCK = threading.Lock()
_SIGNAL_PATCH_REFCOUNT = 0
_SIGNAL_ORIGINAL = None


def _acquire_signal_suppression() -> None:
    """引用计数式屏蔽 signal.signal（0->1 时打补丁，避免多账号竞态）。"""
    global _SIGNAL_PATCH_REFCOUNT, _SIGNAL_ORIGINAL
    with _SIGNAL_PATCH_LOCK:
        if _SIGNAL_PATCH_REFCOUNT == 0:
            _SIGNAL_ORIGINAL = _signal.signal
            _signal.signal = lambda _signum, _handler: None
        _SIGNAL_PATCH_REFCOUNT += 1


def _release_signal_suppression() -> None:
    """引用计数归零（1->0）时恢复原始 signal.signal。"""
    global _SIGNAL_PATCH_REFCOUNT, _SIGNAL_ORIGINAL
    with _SIGNAL_PATCH_LOCK:
        if _SIGNAL_PATCH_REFCOUNT <= 0:
            return
        _SIGNAL_PATCH_REFCOUNT -= 1
        if _SIGNAL_PATCH_REFCOUNT == 0 and _SIGNAL_ORIGINAL is not None:
            _signal.signal = _SIGNAL_ORIGINAL
            _SIGNAL_ORIGINAL = None


def _sanitize_attachment_component(value: Any, fallback: str = "unknown") -> str:
    """清洗来自外部消息的标识，构造跨平台安全的附件文件名片段。"""
    text = str(value or "")
    text = _INVALID_FILENAME_CHARS_RE.sub("_", text)
    while ".." in text:
        text = text.replace("..", "_")
    text = text.strip(" ._")
    if not text:
        return fallback
    return text[:80]


def _safe_attachment_path(base_dir: Path, raw_user: Any, message_id: Any, ext: str) -> str:
    """在 base_dir 下构造防路径遍历的附件路径。"""
    safe_user = _sanitize_attachment_component(raw_user, fallback="user")
    safe_msg_id = _sanitize_attachment_component(message_id, fallback="msg")
    suffix = ext if ext.startswith(".") else f".{ext}"
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / f"{safe_user}_{safe_msg_id}{suffix}").resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"Unsafe attachment path resolved outside {base_resolved}")
    return str(candidate)


def _ensure_credentials_dir() -> None:
    ensure_credentials_dir(_CREDENTIALS_DIR)


def _credential_paths_for(account_id: str) -> tuple[Path, Path]:
    return credential_paths_for(account_id, _CREDENTIALS_DIR)


class WeChatAdapter(BaseAdapter):
    """微信适配器

    使用 weixin-ilink SDK 实现:
    - 二维码登录 / 自动保存凭证
    - 长轮询收消息
    - 发送文本 / 打字状态
    - context_token 自动管理
    """

    def __init__(
        self,
        config: AdapterConfig | None = None,
        account_id: str = "default",
        main_model: Any = None,
    ):
        account_id = _validate_account_id(account_id)
        if config is None:
            config = AdapterConfig(platform="wechat", enabled=True, account_id=account_id)
        else:
            config.account_id = account_id
        super().__init__(config)

        # 凭证 / sync 文件路径按 account_id 隔离
        self._credentials_file, self._sync_file = _credential_paths_for(account_id)

        self._bot = None
        self._main_model = main_model
        self._credentials: dict[str, Any] | None = None
        self._running = False
        self._task: asyncio.Task | None = None

        # 图片聚合状态：等待短暂窗口合并随后到达的配文，交由统一 handler 处理
        self._pending_vision: dict[str, dict] = {}
        self._image_text_wait: float = 2.0

        # Session 过期检测（watchdog 触发后置 True，WebUI 轮询读此标记弹 QR）
        self.session_expired: bool = False
        # 回调签名: (account_id: str) -> None。由 server.py 注入，触发后只记日志，
        # 前端通过 GET /api/wechat/accounts 的 session_expired 字段轮询发现。
        self.on_session_expired: Callable[[str], None] | None = None

        # probe 期间（start() 主动探测 token）收到的消息暂存，
        # _poll_messages 注册 handler 后立即 dispatch，避免丢失。
        # 背景：client.poll() 是 long-poll，会拿走 pending 消息并推进 cursor，
        # 若不暂存，probe 期间用户发的消息会被永久丢弃。
        self._pending_probe_msgs: list[dict] = []

    # ---- 生命周期 ----

    async def start(self) -> None:
        """启动微信适配器

        1. 尝试复用已有凭证（主动探测 token 有效性，过期则走重登）
        2. 否则启动二维码登录
        3. 启动长轮询消息接收
        """
        try:
            from weixin_ilink import WeixinBot, login  # noqa: F811 -- login 由 _do_relogin 使用
        except ImportError as e:
            logger.error(f"weixin-ilink not installed: {e}")
            print("\n  [错误] 微信 SDK 未安装")
            print("  请先运行: python install.py")
            return

        _ensure_credentials_dir()

        # 尝试复用已有凭证
        self._credentials = _load_credentials(self._credentials_file)

        if self._credentials:
            logger.info(f"WeChat[{self.account_id}]: reusing existing credentials")
            try:
                self._bot = WeixinBot(
                    credentials=self._credentials,
                    cursor_file=str(self._sync_file),
                    auto_save_cursor=True,
                )
                loop = asyncio.get_running_loop()
                valid, probe_msgs = await probe_existing_bot(
                    self._bot, self.account_id, loop
                )
                if not valid:
                    self._bot = None
                    self._credentials = None
                elif probe_msgs:
                    self._pending_probe_msgs = probe_msgs
            except Exception as e:
                logger.warning(f"WeChat credentials invalid: {e}")
                self._credentials = None

        # 需要重新登录
        if not self._credentials:
            await self._do_relogin()

        # 启动消息轮询
        self._running = True
        self._task = asyncio.create_task(self._poll_messages())
        logger.info(f"WeChat[{self.account_id}] adapter started")
        print("\n  微信 Bot 已启动")
        print(f"  账号: {self.account_id}")
        print("  现在可以通过微信发送消息给 AI 了")
        print("=" * 50 + "\n")

    def _persist_cursor(self) -> None:
        """把 bot.client.cursor 持久化到 cursor_file（probe 后立即调用）。"""
        _persist_bot_cursor(self._bot, self.account_id)

    async def _do_relogin(self) -> None:
        """走 QR 登录流程（终端打印 + SDK login），成功后构造新 WeixinBot。

        供 start() 初次启动（无凭证 / probe 失败）和 trigger_relogin() 调用。
        WebUI 模式下用户扫码的入口是 server.py 的 SSE 端点，不走这里；
        本方法主要用于 CLI 模式 + 程序化重登场景。
        """
        loop = asyncio.get_running_loop()
        creds, bot = await perform_qr_login(
            self.account_id, self._credentials_file, self._sync_file, loop
        )
        self._credentials = creds
        self._bot = bot

    async def stop(self) -> None:
        """停止微信适配器"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._bot:
            try:
                self._bot.stop()
            except Exception:
                pass
        logger.info(f"WeChat[{self.account_id}] adapter stopped")

    # ---- 消息轮询 ----

    async def _poll_messages(self) -> None:
        """在后台线程中运行 weixin-ilink 的长轮询

        注意：bot.run() 内部使用 signal 模块，必须在主线程之外的
        独立线程中运行，不能用 run_in_executor（线程池线程）。
        """
        if not self._bot:
            return

        loop = asyncio.get_running_loop()

        # 注册消息处理回调
        def _handle_text(msg) -> None:
            """处理文本消息"""
            future = asyncio.run_coroutine_threadsafe(
                self._on_inbound_message(msg), loop
            )

            def _on_done(f):
                try:
                    f.result()
                except Exception as e:
                    logger.error(f"WeChat handler exception: {e}")

            future.add_done_callback(_on_done)

        self._bot.on_text(_handle_text)

        def _handle_image(msg) -> None:
            """处理图片消息：下载 → 视觉识别 → 回复"""
            future = asyncio.run_coroutine_threadsafe(
                self._on_image_message(msg), loop
            )
            def _on_done(f):
                try: f.result()
                except Exception as e: logger.error(f"WeChat image handler: {e}")
            future.add_done_callback(_on_done)

        self._bot.on_image(_handle_image)

        def _handle_voice(msg) -> None:
            """处理语音消息：下载解密 → 落库（Web 语音条可听）→ 友好回复"""
            future = asyncio.run_coroutine_threadsafe(
                self._on_voice_message(msg), loop
            )
            def _on_done(f):
                try: f.result()
                except Exception as e: logger.error(f"WeChat voice handler: {e}")
            future.add_done_callback(_on_done)

        self._bot.on_voice(_handle_voice)

        # dispatch probe 期间暂存的消息（避免丢失）
        # 必须在 on_text/on_image 注册之后、bot_thread 启动之前执行，
        # 这样 handler 已就绪，且不会与 bot.run() 的 dispatch 竞争。
        if self._pending_probe_msgs:
            from weixin_ilink.bot import IncomingMessage
            from weixin_ilink.types import MessageType as _MsgType
            pending = self._pending_probe_msgs
            self._pending_probe_msgs = []
            dispatched = 0
            for msg in pending:
                if msg.get("message_type") != int(_MsgType.USER):
                    continue
                from_user = msg.get("from_user_id")
                if not from_user:
                    continue
                if msg.get("context_token"):
                    self._bot._ctx_cache[from_user] = msg["context_token"]
                for item in msg.get("item_list") or []:
                    im = IncomingMessage(raw_message=msg, raw_item=item, _bot=self._bot)
                    try:
                        self._bot._dispatch(im)
                        dispatched += 1
                    except Exception as e:
                        logger.error(
                            f"WeChat[{self.account_id}] probe msg dispatch failed: {e}"
                        )
            if dispatched:
                logger.info(
                    f"WeChat[{self.account_id}]: dispatched {dispatched} pending probe msg(s)"
                )

        # 在独立守护线程中运行 bot.run()（不能用 run_in_executor，
        # 因为 bot.run() 内部使用 signal 模块，只能在主线程中设置信号）
        def _run_bot():
            _acquire_signal_suppression()
            try:
                self._bot.run()
            finally:
                _release_signal_suppression()

        bot_thread = threading.Thread(target=_run_bot, daemon=True)
        bot_thread.start()

        # Watchdog：每 60s 检查 client.cursor 是否变化。
        # SDK 的 messages() 迭代器遇到 errcode=-14 只 print + sleep(3600) + continue，
        # 不抛异常、不通知外层。1h 内 cursor 无变化 + bot 线程仍 alive → 判定卡在 -14 死循环。
        WATCHDOG_CHECK_INTERVAL = 60   # 每 60 次循环（~60s）检查一次
        WATCHDOG_SILENCE_THRESHOLD = 3600  # 1h 无 cursor 变化 → 触发
        last_cursor = self._bot.client.cursor
        last_change_time = time.monotonic()
        iteration = 0

        while self._running and bot_thread.is_alive():
            await asyncio.sleep(1)
            iteration += 1
            if iteration % WATCHDOG_CHECK_INTERVAL != 0:
                continue
            if not self._bot:
                break
            current_cursor = self._bot.client.cursor
            if current_cursor != last_cursor:
                last_cursor = current_cursor
                last_change_time = time.monotonic()
                continue
            # cursor 未变化
            silence_seconds = time.monotonic() - last_change_time
            if silence_seconds >= WATCHDOG_SILENCE_THRESHOLD:
                logger.error(
                    f"WeChat[{self.account_id}]: bot silent >1h "
                    f"({silence_seconds:.0f}s), likely session expired (-14 death loop)"
                )
                self.session_expired = True
                # 停掉 bot 线程（stop() 设 _stop=True，但 sleep(3600) 不会立即响应；
                # join 超时后 daemon 线程会在 sleep 结束后自然退出）
                try:
                    self._bot.stop()
                except Exception as e:
                    logger.warning(f"WeChat[{self.account_id}]: bot.stop() failed: {e}")
                bot_thread.join(timeout=5)
                # 通知 WebUI（回调由 server.py 注入，只记日志；
                # 前端通过 GET /api/wechat/accounts 的 session_expired 字段轮询发现）
                if self.on_session_expired:
                    try:
                        self.on_session_expired(self.account_id)
                    except Exception as cb_err:
                        logger.error(
                            f"WeChat[{self.account_id}]: on_session_expired callback failed: {cb_err}"
                        )
                # 不自动重登 —— 等待 WebUI 用户扫码（SSE QR 流程）
                self._running = False
                return

        # 如果线程还在运行，说明需要停止
        if bot_thread.is_alive():
            try:
                self._bot.stop()
            except Exception:
                pass
            bot_thread.join(timeout=5)

    async def trigger_relogin(self) -> None:
        """触发重新登录（程序化入口，主要用于 CLI 模式或未来扩展）。

        流程：清状态 → 调 _do_relogin()（终端 QR 扫码）→ 启动 _poll_messages。
        注意：trigger_relogin 已包含 start，外层不要重复调用 start()。

        WebUI 模式下用户扫码的入口是 server.py 的 SSE 端点（/api/wechat/login/{id}/qrcode），
        SSE 流程自己调 SDK login() 并保存凭证，随后构造新 WeChatAdapter + start()；
        本方法不参与 WebUI SSE 流程。
        """
        logger.info(f"WeChat[{self.account_id}] trigger_relogin: clearing state + re-login")
        self.session_expired = False
        self._credentials = None
        self._bot = None
        self._running = False
        # 停掉可能存在的旧 _poll_messages task
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

        # 重新走 QR 登录 + 构造新 bot
        await self._do_relogin()

        # 启动轮询
        self._running = True
        self._task = asyncio.create_task(self._poll_messages())
        logger.info(f"WeChat[{self.account_id}] relogin: adapter restarted")

    async def _on_voice_message(self, msg) -> None:
        """处理微信语音消息：下载解密音频 → 落库（Web 语音条可听）→ 友好回复。

        对齐 weixin-ilink SDK 能力（on_voice + save() AES 解密）。
        语音转文字（ASR）已移除，此处只做「能收到、能播放」。
        """
        user_id = f"wechat::{self.account_id}::{msg.from_user}"
        raw_user = msg.from_user
        logger.info(f"WeChat[{self.account_id}] voice from {raw_user}")

        voice_dir = DATA_DIR / "attachments" / "wechat" / "voices"
        voice_dir.mkdir(parents=True, exist_ok=True)
        voice_path = _safe_attachment_path(voice_dir, raw_user, msg.message_id, ".mp3")

        try:
            loop = asyncio.get_running_loop()
            if hasattr(msg, "save"):
                await loop.run_in_executor(None, lambda: msg.save(voice_path))
            elif hasattr(msg, "download"):
                data = await loop.run_in_executor(None, msg.download)
                if data:
                    Path(voice_path).write_bytes(data)
                else:
                    raise ValueError("voice download returned empty")
            else:
                logger.warning("WeChat voice: no save/download method")
                return
        except Exception as e:
            logger.error(f"WeChat voice save failed: {e}")
            try:
                await loop.run_in_executor(
                    None, lambda: msg.reply_text("语音接收失败了~")
                )
            except Exception:
                pass
            return

        # 走统一 handler（core/app.py 的 is_voice 分支负责落库+回复+SSE）
        if self._handler:
            meta = {
                "context_token": getattr(msg, "context_token", ""),
                "from_user": msg.from_user,
                "raw_message": msg,
                "is_voice": True,
                "voice_path": voice_path,
            }
            try:
                message = AdapterMessage(
                    user_id=user_id,
                    content="[语音]",
                    message_id=str(msg.message_id),
                    platform="wechat",
                    timestamp="",
                    metadata=meta,
                )
                reply = await self._handler(message)
                if reply:
                    if hasattr(msg, "reply_text"):
                        await self._send_segmented(asyncio.get_running_loop(), msg, reply)
                    else:
                        await self.send(
                            user_id,
                            reply,
                            context_token=getattr(msg, "context_token", None),
                        )
                    logger.info(f"WeChat[{self.account_id}] voice reply to {msg.from_user}")
            except Exception as e:
                logger.error(f"WeChat voice handler: {e}")

    async def _on_image_message(self, msg) -> None:
        """处理微信图片消息

        SDK 会把图片+文字拆成两个独立事件。此处暂存图片，
        等待 2 秒内是否有文字到达，有则合并处理。
        """
        user_id = f"wechat::{self.account_id}::{msg.from_user}"
        raw_user = msg.from_user
        logger.info(f"WeChat[{self.account_id}] image from {raw_user}")

        # 1. 下载图片（存到 attachments 下，WebUI 通过 /attachments 静态展示）
        image_dir = DATA_DIR / "attachments" / "wechat"
        image_dir.mkdir(parents=True, exist_ok=True)
        image_path = _safe_attachment_path(image_dir, raw_user, msg.message_id, ".jpg")

        try:
            loop = asyncio.get_running_loop()
            if hasattr(msg, "save"):
                await loop.run_in_executor(None, lambda: msg.save(image_path))
            elif hasattr(msg, "download"):
                await loop.run_in_executor(None, lambda: msg.download(image_path))
            elif hasattr(msg, "get_image"):
                img_data = await loop.run_in_executor(None, msg.get_image)
                with open(image_path, "wb") as f:
                    f.write(img_data)
            else:
                logger.warning(f"WeChat image: no save/download method")
                await loop.run_in_executor(None, lambda: msg.reply_text("收到图片了，但我暂时无法处理~"))
                return

            logger.info(f"WeChat image saved: {image_path}")
        except Exception as e:
            logger.error(f"WeChat image save failed: {e}")
            try:
                await loop.run_in_executor(None, lambda: msg.reply_text("图片接收失败了~"))
            except Exception:
                pass
            return

        # 统一交由 core/app.py 的 _handler → ChatPipeline / app.vision_manager
        # 进行单次视觉路由（尊重 image_mode 与人设语音），不在适配器层重复调用视觉模型。
        text_event = asyncio.Event()
        text_buffer = [""]

        if not hasattr(self, '_pending_vision'):
            self._pending_vision = {}
        # 若该用户已有等待配文的上一张图片，立即放行上一张，避免被新图覆盖丢失
        previous = self._pending_vision.get(raw_user)
        if previous is not None:
            previous["text_event"].set()

        entry = {
            "image_path": image_path,
            "text_event": text_event,
            "text_buffer": text_buffer,
            "raw_msg": msg,
        }
        self._pending_vision[raw_user] = entry

        wait_seconds = float(getattr(self, "_image_text_wait", 2.0))

        async def _dispatch_image():
            try:
                if wait_seconds > 0:
                    try:
                        await asyncio.wait_for(text_event.wait(), timeout=wait_seconds)
                        combined_text = text_buffer[0]
                    except asyncio.TimeoutError:
                        combined_text = ""
                else:
                    combined_text = text_buffer[0] if text_event.is_set() else ""
                if self._pending_vision.get(raw_user) is entry:
                    self._pending_vision.pop(raw_user, None)
                await self._process_image_with_text(msg, image_path, combined_text)
            except Exception as e:
                logger.error(f"WeChat image dispatch failed: {e}")
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None, lambda: msg.reply_text("图片识别失败了~"))
                except Exception:
                    pass
            finally:
                if self._pending_vision.get(raw_user) is entry:
                    self._pending_vision.pop(raw_user, None)

        task = asyncio.create_task(_dispatch_image())
        task.add_done_callback(
            lambda t: logger.error(f"WeChat image task crashed: {t.exception()}") if not t.cancelled() and t.exception() else None
        )

    async def _process_image_with_text(self, msg, image_path: str, text: str,
                                        vision_result: str = "") -> None:
        """合并图片描述+文字，发给主 LLM"""
        user_id = f"wechat::{self.account_id}::{msg.from_user}"
        loop = asyncio.get_running_loop()

        try:
            if self._handler:
                content = f"/img {image_path}"
                if text:
                    content += f" {text}"

                meta = {
                    "context_token": getattr(msg, "context_token", ""),
                    "from_user": msg.from_user,
                    "raw_message": msg,
                    "is_image": True,
                    "image_path": image_path,
                    "image_text": text,
                }
                if vision_result:
                    meta["_vision_result"] = vision_result

                message = AdapterMessage(
                    user_id=user_id,
                    content=content,
                    message_id=str(msg.message_id),
                    platform="wechat",
                    timestamp="",
                    metadata=meta,
                )
                reply = await self._handler(message)
                if reply:
                    await self._send_segmented(loop, msg, reply)
                    logger.info(f"WeChat[{self.account_id}] image+text reply to {msg.from_user}")
                else:
                    await loop.run_in_executor(None, lambda: msg.reply_text("收到啦~"))
            else:
                await loop.run_in_executor(None, lambda: msg.reply_text("[收到图片]"))
        except Exception as e:
            logger.error(f"WeChat image process failed: {e}")
            try:
                await loop.run_in_executor(None, lambda: msg.reply_text("图片识别失败了~"))
            except Exception:
                pass

    async def _send_segmented(self, loop, msg, reply: str) -> None:
        """分段发送长回复，模拟真人聊天节奏

        分段长度从 config/settings.json 读取（默认 16 字）。
        """
        # [语音]/[voice] 标记：TTS 合成 → 以音频文件发送。
        # （iLink 通道会丢弃 bot 方向的 VOICE 消息——SDK 源码明示——
        #   所以按 PawzoChat 同款做法：语音作为音频文件发。）
        # 剩余文字照常分段；TTS 未配置/失败则降级纯文本。
        if reply.startswith("[语音]") or reply.startswith("[voice]"):
            text = reply.split("]", 1)[1].strip()
            voice_file = await self._synthesize_tts_file(text or "嗯")
            if voice_file:
                try:
                    await loop.run_in_executor(
                        None,
                        lambda: self._bot.send_file(
                            to=msg.from_user,
                            path=voice_file,
                            file_name="语音消息.mp3",
                        ),
                    )
                except Exception as e:
                    logger.error(f"WeChat send voice file failed: {e}")
            if not text:
                return
            reply = text

        segments = MessageSegmenter.split_by_length(reply, config_dir=CONFIG_DIR)
        if not segments:
            return
        if len(segments) == 1:
            await loop.run_in_executor(None, lambda: msg.reply_text(segments[0]))
            return

        async def _send_one(seg: str) -> None:
            await loop.run_in_executor(None, lambda s=seg: msg.reply_text(s))

        try:
            await MessageSegmenter.send_segments(segments, _send_one)
        except Exception:
            await loop.run_in_executor(None, lambda: msg.reply_text(reply))

    async def _synthesize_tts_file(self, text: str) -> str | None:
        """TTS 合成 → mp3 临时文件；未配置/失败返回 None（调用方降级纯文本）。"""
        try:
            from core.multimodal.tts import TTSManager, TTSStore
            manager = TTSManager(TTSStore(CONFIG_DIR))
            data = await manager.synthesize(text)
            out = DATA_DIR / "attachments" / "wechat" / "tts"
            out.mkdir(parents=True, exist_ok=True)
            path = out / f"tts_{int(time.time() * 1000)}.mp3"
            path.write_bytes(data)
            olds = sorted(out.glob("tts_*.mp3"))
            for old in olds[:-50]:  # 只留最近 50 个，防堆积
                old.unlink(missing_ok=True)
            return str(path)
        except Exception as e:
            logger.warning(f"WeChat TTS synth skipped: {e}")
            return None

    async def _on_inbound_message(self, msg) -> None:
        """将 weixin-ilink 消息转换为 AdapterMessage 并回调

        使用 msg.reply_text() 直接回复，SDK 自动处理 context_token。

        特殊处理：如果 2 秒内先收到图片再收到文字，合并处理。
        """
        if not self._handler:
            return

        loop = asyncio.get_running_loop()
        raw_user = msg.from_user

        # 检查是否有正在识别中的图片（图片+文字合并发送场景）
        pending_vis = self._pending_vision.get(raw_user) if hasattr(self, '_pending_vision') else None
        if pending_vis:
            # 把文字注入到视觉任务的 buffer 里，触发 text_event
            pending_vis["text_buffer"][0] = msg.text
            pending_vis["text_event"].set()
            logger.info(f"WeChat[{self.account_id}]: text merged with pending vision for {raw_user}")
            return

        # 显示"正在输入"状态
        try:
            await loop.run_in_executor(None, lambda: msg.reply_typing())
        except Exception:
            pass

        # 构建统一消息格式
        user_id = f"wechat::{self.account_id}::{msg.from_user}"
        message = AdapterMessage(
            user_id=user_id,
            content=msg.text,
            message_id=str(msg.message_id),
            platform="wechat",
            timestamp="",
            metadata={
                "context_token": getattr(msg, "context_token", ""),
                "from_user": msg.from_user,
                "raw_message": msg,
            },
        )

        try:
            reply = await self._handler(message)
            if reply:
                # 分段发送长回复
                await self._send_segmented(loop, msg, reply)
                logger.info(f"WeChat[{self.account_id}] reply to {msg.from_user}: {reply[:40]}...")
        except Exception as e:
            logger.error(f"WeChat handler error: {e}")
            # 发送错误提示
            try:
                await loop.run_in_executor(None, lambda: msg.reply_text("抱歉，处理消息时出错了，请稍后再试~"))
            except Exception:
                pass

    # ---- 发送 ----

    async def send(self, user_id: str, content: str, **kwargs) -> bool:
        """主动发送消息给微信用户"""
        if not self._bot:
            return False

        # 提取真实微信用户 ID
        # user_id 格式: wechat::{account_id}::{from_user}（双冒号分隔，T5 parse_uid 解析）
        raw_id = _extract_raw_wechat_id(user_id)
        ctx_token = kwargs.get("context_token")

        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                lambda: self._bot.send_text(
                    to=raw_id,
                    text=content,
                    context_token=ctx_token,
                ),
            )
            return True
        except Exception as e:
            logger.error(f"WeChat send error: {e}")
            return False

    async def reply(self, message: AdapterMessage, content: str, **kwargs) -> bool:
        """回复微信消息"""
        ctx_token = message.metadata.get("context_token")
        return await self.send(
            message.user_id,
            content,
            context_token=ctx_token,
            **kwargs,
        )

    async def send_typing(self, user_id: str) -> bool:
        """发送"正在输入"状态"""
        if not self._bot:
            return False

        raw_id = _extract_raw_wechat_id(user_id)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                lambda: self._bot.send_typing(to=raw_id),
            )
            return True
        except Exception as e:
            logger.error(f"WeChat typing error: {e}")
            return False

    def get_info(self) -> dict[str, Any]:
        """获取适配器信息"""
        info = super().get_info()
        info.update({
            "credentials_file": str(self._credentials_file),
            "has_credentials": self._credentials_file.exists(),
        })
        return info
