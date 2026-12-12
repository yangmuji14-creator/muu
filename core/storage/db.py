"""统一数据库连接管理

基于 SQLite 最佳实践：
- 单文件 `companion.db`，WAL 模式
- 每个连接统一 PRAGMA 配置
- 线程本地连接，上下文管理器保证事务安全
- 引用：https://sqlite.org/appfileformat.html, https://sqlite.org/wal.html

用法:
    from core.storage.db import get_db, configure_connection

    with get_db("data/companion.db") as conn:
        conn.execute("SELECT * FROM mood_states WHERE user_id = ?", (user_id,))
"""

from __future__ import annotations

import os
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from loguru import logger

from .constants import CONSOLIDATED_DB_NAME
from .migrations import apply_schema_migrations


# 默认数据库路径
DEFAULT_DB_NAME = CONSOLIDATED_DB_NAME

# 统一 PRAGMA 配置（每个连接必须设置）
PRAGMA_CONFIG = {
    "journal_mode": "WAL",       # 写入前日志（已在使用 — 保留）
    "foreign_keys": "ON",        # ⚠ 关键：默认 OFF，必须显式开启
    "busy_timeout": 15000,       # 遇到锁时等待 15s（原 5s：首个消息启动期多组件并发写，
                                 # 实测 5s 不够会 "database is locked" 炸掉整轮回复）
    "synchronous": "NORMAL",     # WAL 下安全，比 FULL 快 2-5x
    "cache_size": -64000,        # 64MB 缓存（默认仅 2MB）
    "temp_store": "MEMORY",      # 临时表放内存，减少 IO
    "mmap_size": 268435456,      # 256MB 内存映射，读更快
}

# 线程本地连接缓存
_local = threading.local()

# 进程级连接注册表（线程安全）：跟踪所有通过 open_db 打开的连接以便优雅关闭
_registry_lock = threading.Lock()
_registered_connections: dict[int, weakref.ref[sqlite3.Connection]] = {}


class _TrackedConnection(sqlite3.Connection):
    """可弱引用且在关闭时自动反注册的 SQLite 连接子类。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._closed = False

    def close(self) -> None:
        self._closed = True
        with _registry_lock:
            _registered_connections.pop(id(self), None)
        super().close()


def _register_connection(conn: sqlite3.Connection) -> None:
    conn_id = id(conn)

    def _on_gc(_ref, cid=conn_id):
        with _registry_lock:
            _registered_connections.pop(cid, None)

    with _registry_lock:
        _registered_connections[conn_id] = weakref.ref(conn, _on_gc)


def _resolve_db_key(db_path: str | Path = "") -> str:
    if not db_path:
        from core.config import DATA_DIR
        db_path = DATA_DIR / DEFAULT_DB_NAME
    return ":memory:" if str(db_path) == ":memory:" else str(Path(db_path).resolve())


def configure_connection(conn: sqlite3.Connection) -> None:
    """对连接应用统一 PRAGMA 配置。

    所有模块在打开连接后必须调用此函数。
    """
    conn.row_factory = sqlite3.Row
    for pragma, value in PRAGMA_CONFIG.items():
        try:
            if isinstance(value, str):
                conn.execute(f"PRAGMA {pragma}={value}")
            else:
                conn.execute(f"PRAGMA {pragma}={value}")
        except sqlite3.OperationalError as e:
            logger.warning(f"PRAGMA {pragma}={value} failed: {e}")


def open_db(db_path: str | Path) -> sqlite3.Connection:
    """打开数据库连接并应用统一配置。

    Args:
        db_path: 数据库文件路径

    Returns:
        已配置的 sqlite3.Connection
    """
    is_memory = str(db_path) == ":memory:"
    if not is_memory:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), factory=_TrackedConnection)
    _register_connection(conn)
    configure_connection(conn)
    apply_schema_migrations(conn)
    conn.commit()
    logger.debug(f"DB opened: {db_path}")
    return conn


def get_connection(db_path: str | Path = "") -> sqlite3.Connection:
    """获取线程本地的数据库连接（延迟创建）。

    同一线程多次调用返回相同连接。线程安全。

    Args:
        db_path: 数据库路径（为空时使用默认 data/companion.db）

    Returns:
        已配置的 sqlite3.Connection
    """
    resolved = _resolve_db_key(db_path)
    if not hasattr(_local, "connections"):
        _local.connections = {}
    conn = _local.connections.get(resolved)
    if conn is None or getattr(conn, "_closed", False):
        conn = open_db(resolved)
        _local.connections[resolved] = conn
    return conn


@contextmanager
def get_db(db_path: str | Path = "") -> Generator[sqlite3.Connection, None, None]:
    """上下文管理器：获取连接，支持嵌套 SAVEPOINT 事务与自动提交/回滚。

    用法:
        with get_db() as conn:
            conn.execute("INSERT INTO ...")
        # 退出时自动 conn.commit()

        with get_db() as conn:
            conn.execute("INSERT INTO ...")
            with get_db() as inner:
                inner.execute("INSERT INTO ...")
            # 内层仅 RELEASE SAVEPOINT，不会提前提交外层事务
    """
    resolved = _resolve_db_key(db_path)
    conn = get_connection(resolved)
    tx_depths = getattr(_local, "tx_depths", None)
    if tx_depths is None:
        tx_depths = {}
        _local.tx_depths = tx_depths
    depth = tx_depths.get(resolved, 0)
    sp_seq = getattr(_local, "sp_seq", 0) + 1
    _local.sp_seq = sp_seq
    sp_name = f"cc_sp_{sp_seq}"

    conn.execute(f"SAVEPOINT {sp_name}")
    tx_depths[resolved] = depth + 1
    try:
        yield conn
        if depth == 0:
            try:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except sqlite3.OperationalError:
                pass
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
    except Exception:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except sqlite3.OperationalError:
            if depth == 0:
                conn.rollback()
        if depth == 0 and conn.in_transaction:
            conn.rollback()
        raise
    finally:
        remaining = tx_depths.get(resolved, 1) - 1
        if remaining <= 0:
            tx_depths.pop(resolved, None)
        else:
            tx_depths[resolved] = remaining


def close_db() -> None:
    """关闭当前线程的数据库连接"""
    connections = getattr(_local, "connections", {})
    for conn in list(connections.values()):
        try:
            conn.close()
        except Exception:
            pass
    connections.clear()


def close_all_connections() -> int:
    """关闭所有已注册的数据库连接（用于进程优雅退出）。

    先关闭当前线程本地缓存的连接，再遍历进程级注册表关闭其余可关闭的连接。
    仍属于其他存活线程的连接在跨线程 close 抛 ProgrammingError 时会被安全跳过。

    Returns:
        成功关闭的连接数。
    """
    closed = 0
    connections = getattr(_local, "connections", {})
    for conn in list(connections.values()):
        try:
            if not getattr(conn, "_closed", False):
                conn.close()
                closed += 1
        except Exception:
            pass
    connections.clear()

    with _registry_lock:
        snapshot = list(_registered_connections.items())

    for conn_id, ref in snapshot:
        conn = ref()
        if conn is None:
            with _registry_lock:
                _registered_connections.pop(conn_id, None)
            continue
        if getattr(conn, "_closed", False):
            with _registry_lock:
                _registered_connections.pop(conn_id, None)
            continue
        try:
            conn.close()
            closed += 1
        except sqlite3.ProgrammingError:
            # Connection belongs to another thread; skip cleanly.
            pass
        except Exception:
            pass
    return closed


def get_db_path(data_dir: str | Path = "", db_name: str = "") -> Path:
    """获取数据库文件路径（不打开连接）。

    Args:
        data_dir: 数据目录，默认 DATA_DIR
        db_name: 数据库文件名，默认 companion.db

    Returns:
        数据库文件的 Path
    """
    if not data_dir:
        from core.config import DATA_DIR
        data_dir = DATA_DIR
    if not db_name:
        db_name = DEFAULT_DB_NAME
    return Path(data_dir) / db_name
