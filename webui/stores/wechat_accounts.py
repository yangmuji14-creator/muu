"""微信多账号：配置读写、凭证路径、运行时联动与自动启动。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from loguru import logger

from core.config import DATA_DIR, normalize_wechat_accounts
from webui.stores.settings_store import _load_settings, _save_settings

WECHAT_CREDS_DIR = DATA_DIR / "credentials"

# WeChat account_id validation (matches adapters/wechat.py _ACCOUNT_ID_PATTERN).
# "default" is exempt from the length requirement (backward compat).
_WECHAT_ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")

# Per-account SSE login locks — keyed by account_id. Concurrent login to the
# same account returns 409. Module-level so locks survive across requests.
_wechat_login_locks: dict[str, asyncio.Lock] = {}


def _validate_wechat_account_id(account_id: str) -> bool:
    """Return True if account_id is 'default' or matches ^[a-zA-Z0-9_-]{3,32}$."""
    if account_id == "default":
        return True
    return bool(_WECHAT_ACCOUNT_ID_RE.match(account_id))


def _wechat_credentials_path(account_id: str) -> Path:
    """Return the credentials file path for a wechat account_id."""
    if account_id == "default":
        return WECHAT_CREDS_DIR / "wechat.json"
    return WECHAT_CREDS_DIR / f"wechat_{account_id}.json"


def _get_wechat_accounts_config() -> list[dict]:
    """Read wechat accounts from settings.json."""
    settings = _load_settings()
    wechat_cfg = settings.get("advanced", {}).get("adapters", {}).get("wechat", {})
    return normalize_wechat_accounts(wechat_cfg)


def _save_wechat_accounts_config(accounts: list[dict]) -> None:
    """Write wechat accounts array to settings.json (preserves other keys)."""
    settings = _load_settings()
    settings.setdefault("advanced", {}).setdefault("adapters", {}).setdefault("wechat", {})["accounts"] = accounts
    _save_settings(settings)


def _set_runtime_wechat_accounts(app_components, accounts: list[dict]) -> None:
    """Keep live message routing aligned with account changes from the WebUI."""
    advanced = getattr(app_components, "advanced_config", None)
    if not isinstance(advanced, dict):
        return
    advanced.setdefault("adapters", {}).setdefault("wechat", {})["accounts"] = [
        dict(account) for account in accounts
    ]


def _make_session_expired_callback(account_id: str):
    """构造 session_expired 回调，注入到 WeChatAdapter.on_session_expired。"""
    def _on_session_expired(acc_id: str) -> None:
        logger.warning(
            f"WeChat[{acc_id}] session expired, flag set; WebUI will poll session_expired=true"
        )
    return _on_session_expired


async def _autostart_wechat_adapters(app_components) -> None:
    """服务器启动时：为 auto_start=True 且已有凭证的微信账号注册并启动 WeChatAdapter。"""
    adapter_manager = getattr(app_components, "adapter_manager", None)
    if adapter_manager is None:
        return

    try:
        import weixin_ilink  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        logger.info("WeChat autostart: SDK not installed, skipping all accounts")
        return

    from adapters.wechat import WeChatAdapter

    accounts = _get_wechat_accounts_config()
    if not accounts:
        logger.info("WeChat autostart: no accounts configured in settings.json")
    for acc in accounts:
        acc_id = acc.get("id", "default")
        auto_start = acc.get("auto_start", True)
        if not auto_start:
            logger.info(f"WeChat autostart: skip {acc_id} (auto_start=false)")
            continue
        creds_path = _wechat_credentials_path(acc_id)
        if not creds_path.exists():
            logger.info(f"WeChat autostart: skip {acc_id} (no credentials)")
            continue
        try:
            existing = adapter_manager.get("wechat", acc_id)
            if existing is not None:
                continue
        except Exception:
            pass
        try:
            adapter = WeChatAdapter(account_id=acc_id)
            registry = getattr(app_components, "registry", None)
            if registry is not None and getattr(registry, "available_models", None):
                try:
                    adapter._main_model = registry.get()
                except Exception:
                    pass
            adapter.on_session_expired = _make_session_expired_callback(acc_id)
            adapter_manager.register(adapter, account_id=acc_id)
            await adapter.start()
            logger.info(f"WeChat autostart: started {acc_id}")
        except Exception as e:
            logger.warning(f"WeChat autostart: failed for {acc_id}: {e}")
            try:
                adapter_manager.unregister("wechat", acc_id)
            except Exception:
                pass
