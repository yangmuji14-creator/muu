"""WeChat authentication, QR code login, and credential/account helpers.

Extracted from ``adapters/wechat.py`` to separate auth/credential lifecycle
from message polling and dispatch.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from loguru import logger

from core.config import DATA_DIR

# 凭证存储目录（所有 WeChat 账号共享同一目录，文件名按 account_id 区分）
CREDENTIALS_DIR = DATA_DIR / "credentials"

# account_id 校验规则：只允许字母/数字/下划线/连字符，"default" 豁免长度限制
ACCOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
ACCOUNT_ID_MAX_LEN = 32
ACCOUNT_ID_MIN_LEN = 3


class SessionExpiredError(Exception):
    """微信 session 过期（SDK errcode=-14），需要重新扫码登录。"""


def qrcode_to_terminal(qr_url: str) -> None:
    """在终端打印 ASCII 二维码（尝试用 qrcode 库生成，否则直接打印 URL）。"""
    try:
        import qrcode  # type: ignore[import]

        qr = qrcode.QRCode(border=1)
        qr.add_data(qr_url)
        qr.make()
        qr.print_ascii(invert=True)
    except Exception:
        print(f"\n[微信二维码] {qr_url}\n")


def ensure_credentials_dir(credentials_dir: Path | None = None) -> None:
    target = credentials_dir if credentials_dir is not None else CREDENTIALS_DIR
    target.mkdir(parents=True, exist_ok=True)


def load_credentials(path: Path) -> dict[str, Any] | None:
    """从指定路径加载凭证（多账号：每个账号独立凭证文件）。"""
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def validate_account_id(account_id: str) -> str:
    """校验 account_id，防 path traversal 与非法字符。

    规则：
    - "default" 豁免长度限制（向后兼容默认账号）
    - 其他账号：3-32 字符，只允许 [A-Za-z0-9_-]
    - 任何含 /、\\、.. 的输入一律 raise ValueError
    """
    if account_id == "default":
        return account_id
    if not account_id:
        raise ValueError("account_id 不能为空")
    if "/" in account_id or "\\" in account_id or ".." in account_id:
        raise ValueError(f"account_id 含非法路径字符: {account_id!r}")
    if not ACCOUNT_ID_PATTERN.match(account_id):
        raise ValueError(f"account_id 只允许字母/数字/下划线/连字符: {account_id!r}")
    if not (ACCOUNT_ID_MIN_LEN <= len(account_id) <= ACCOUNT_ID_MAX_LEN):
        raise ValueError(
            f"account_id 长度必须在 {ACCOUNT_ID_MIN_LEN}-{ACCOUNT_ID_MAX_LEN} 之间: {account_id!r}"
        )
    return account_id


def credential_paths_for(
    account_id: str,
    credentials_dir: Path | None = None,
) -> tuple[Path, Path]:
    """根据 account_id 计算凭证文件与 sync 文件路径。

    - account_id="default" -> wechat.json / wechat.json.sync（向后兼容旧路径）
    - 其他 -> wechat_{account_id}.json / wechat_{account_id}.json.sync
    """
    base = credentials_dir if credentials_dir is not None else CREDENTIALS_DIR
    if account_id == "default":
        return base / "wechat.json", base / "wechat.json.sync"
    return (
        base / f"wechat_{account_id}.json",
        base / f"wechat_{account_id}.json.sync",
    )


def extract_raw_wechat_id(user_id: str) -> str:
    """从 user_id 提取真实微信 from_user。

    支持两种格式（向后兼容）：
    - 新格式: "wechat::{account_id}::{from_user}" -> 取最后 :: 段
    - 旧格式: "wechat_{from_user}" -> 去 wechat_ 前缀
    """
    if user_id.startswith("wechat::"):
        parts = user_id.split("::", 2)
        return parts[2] if len(parts) >= 3 else ""
    if user_id.startswith("wechat_"):
        return user_id[len("wechat_"):]
    return user_id


def persist_cursor(bot: Any, account_id: str) -> None:
    """把 bot.client.cursor 持久化到 cursor_file（probe 后立即调用）。"""
    if bot and getattr(bot, "_cursor_file", None):
        try:
            bot._cursor_file.write_text(bot.client.cursor, encoding="utf-8")
        except OSError as e:
            logger.warning(f"WeChat[{account_id}]: persist cursor failed: {e}")


async def probe_existing_bot(
    bot: Any,
    account_id: str,
    loop: asyncio.AbstractEventLoop,
) -> tuple[bool, list[dict]]:
    """主动探测已有凭证的 token 有效性。

    Returns:
        (is_valid, pending_probe_msgs)
    """
    try:
        probe_resp = await loop.run_in_executor(None, bot.client.poll)
        errcode = probe_resp.get("errcode") or 0
        ret = probe_resp.get("ret") or 0
        if errcode == -14 or ret == -14:
            logger.warning(
                f"WeChat[{account_id}]: token expired (probe errcode=-14), will re-login"
            )
            persist_cursor(bot, account_id)
            return False, []
        persist_cursor(bot, account_id)
        probe_msgs = probe_resp.get("msgs") or []
        if probe_msgs:
            logger.info(
                f"WeChat[{account_id}]: probe captured {len(probe_msgs)} msg(s), "
                f"will dispatch after handlers registered"
            )
        return True, probe_msgs
    except Exception as e:
        logger.warning(f"WeChat[{account_id}]: probe poll failed: {e}, will re-login")
        persist_cursor(bot, account_id)
        return False, []


async def perform_qr_login(
    account_id: str,
    credentials_file: Path,
    sync_file: Path,
    loop: asyncio.AbstractEventLoop,
) -> tuple[dict[str, Any], Any]:
    """执行终端 QR 登录流程，成功后返回 (credentials, WeixinBot)。"""
    from weixin_ilink import WeixinBot, login

    logger.info(f"WeChat[{account_id}]: starting QR code login...")
    print("\n" + "=" * 50)
    print("  微信登录")
    print("=" * 50)
    print("\n  步骤：")
    print("  1. 确保手机上已安装微信 ClawBot 插件")
    print("  2. 打开微信，准备扫码")
    print("\n  正在获取二维码...")

    def _on_qr(url: str) -> None:
        print("\n  请使用微信扫描下方二维码:\n")
        qrcode_to_terminal(url)
        print("\n  等待扫码...")
        print("  （二维码 5 分钟后过期）")

    def _on_status(status: str) -> None:
        if status == "scaned":
            print("\n  已扫码，请在手机上确认登录...")
        elif status == "confirmed":
            print("\n  登录成功！")
        elif status == "expired":
            print("\n  二维码已过期，正在重新获取...")

    try:
        creds = await loop.run_in_executor(
            None,
            lambda: login(
                save_to=str(credentials_file),
                on_qrcode=_on_qr,
                on_status_change=_on_status,
            ),
        )
        bot = WeixinBot(
            credentials=creds,
            cursor_file=str(sync_file),
            auto_save_cursor=True,
        )
        return creds, bot
    except Exception as e:
        logger.error(f"WeChat login failed: {e}")
        print(f"\n  [错误] 登录失败: {e}")
        print("  请检查：")
        print("  - 是否已安装微信 ClawBot 插件")
        print("  - 网络连接是否正常")
        raise


__all__ = [
    "ACCOUNT_ID_MAX_LEN",
    "ACCOUNT_ID_MIN_LEN",
    "ACCOUNT_ID_PATTERN",
    "CREDENTIALS_DIR",
    "SessionExpiredError",
    "credential_paths_for",
    "ensure_credentials_dir",
    "extract_raw_wechat_id",
    "load_credentials",
    "perform_qr_login",
    "persist_cursor",
    "probe_existing_bot",
    "qrcode_to_terminal",
    "validate_account_id",
]
