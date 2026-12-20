"""Life Summary SQLite 持久化层。

统一通过 ``core.storage.db.get_connection(self._db_path)`` 共享线程级数据库连接，
不再维护独立的 ad-hoc ``threading.local`` 连接池。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .life_summary_models import LifeSummary


class LifeSummaryStorage:
    """人生摘要持久化 — SQLite"""

    def __init__(self, data_dir: str | Path):
        from core.storage.db import get_db_path

        self._db_path = get_db_path(data_dir)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @property
    def db_path(self) -> Path:
        """统一 SQLite 数据库文件路径。"""
        return self._db_path

    @property
    def _conn(self) -> sqlite3.Connection:
        """统一通过 ``core.storage.db.get_connection`` 获取线程级连接。"""
        from core.storage.db import get_connection
        return get_connection(self._db_path)

    def _init_db(self) -> None:
        from core.storage.db import open_db

        with closing(open_db(self._db_path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS life_summaries (
                    id                TEXT PRIMARY KEY,
                    user_id           TEXT NOT NULL,
                    persona_id        TEXT NOT NULL DEFAULT '',
                    summary_type      TEXT NOT NULL DEFAULT 'periodic',
                    recent_status     TEXT NOT NULL DEFAULT '',
                    current_goals     TEXT NOT NULL DEFAULT '[]',
                    project_progress  TEXT NOT NULL DEFAULT '',
                    interest_changes  TEXT NOT NULL DEFAULT '',
                    emotional_trends  TEXT NOT NULL DEFAULT '',
                    relationship_changes TEXT NOT NULL DEFAULT '',
                    key_events        TEXT NOT NULL DEFAULT '[]',
                    conversation_count INTEGER NOT NULL DEFAULT 0,
                    created_at        TEXT NOT NULL,
                    summary_text      TEXT NOT NULL DEFAULT ''
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_summaries_user
                ON life_summaries(user_id)
            """)
            conn.commit()

    def save(self, summary: LifeSummary) -> None:
        self._conn.execute(
            """INSERT OR REPLACE INTO life_summaries
               (id, user_id, persona_id, summary_type, recent_status, current_goals,
                project_progress, interest_changes, emotional_trends,
                relationship_changes, key_events, conversation_count,
                created_at, summary_text)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                summary.id, summary.user_id, summary.persona_id, summary.summary_type,
                summary.recent_status, json.dumps(summary.current_goals, ensure_ascii=False),
                summary.project_progress, summary.interest_changes,
                summary.emotional_trends or summary.emotion_trend,
                summary.relationship_changes,
                json.dumps(summary.key_events, ensure_ascii=False),
                summary.conversation_count or summary.message_count,
                summary.created_at,
                summary.summary_text or summary.summary,
            ),
        )
        self._conn.commit()

    def load_latest(
        self,
        user_id: str,
        persona_id: str = "",
    ) -> LifeSummary | None:
        if persona_id:
            cur = self._conn.execute(
                "SELECT * FROM life_summaries "
                "WHERE user_id=? AND persona_id IN (?, '') "
                "ORDER BY CASE WHEN persona_id=? THEN 0 ELSE 1 END, created_at DESC "
                "LIMIT 1",
                (user_id, persona_id, persona_id),
            )
        else:
            cur = self._conn.execute(
                "SELECT * FROM life_summaries WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (user_id,),
            )
        row = cur.fetchone()
        return LifeSummary.from_dict(dict(row)) if row else None

    def load_by_user(
        self,
        user_id: str,
        limit: int = 10,
        persona_id: str = "",
    ) -> list[LifeSummary]:
        if persona_id:
            cur = self._conn.execute(
                "SELECT * FROM life_summaries "
                "WHERE user_id=? AND persona_id IN (?, '') "
                "ORDER BY created_at DESC LIMIT ?",
                (user_id, persona_id, limit),
            )
        else:
            cur = self._conn.execute(
                "SELECT * FROM life_summaries WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            )
        return [LifeSummary.from_dict(dict(row)) for row in cur.fetchall()]

    def count_by_user(self, user_id: str, persona_id: str = "") -> int:
        if persona_id:
            cur = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM life_summaries "
                "WHERE user_id=? AND persona_id IN (?, '')",
                (user_id, persona_id),
            )
        else:
            cur = self._conn.execute(
                "SELECT COUNT(*) as cnt FROM life_summaries WHERE user_id=?",
                (user_id,),
            )
        return cur.fetchone()["cnt"]

    def close(self) -> None:
        """关闭当前线程的数据库连接并清理 WAL 文件。"""
        from core.storage import db as db_mod

        connections = getattr(db_mod._local, "connections", None)
        if not connections:
            return
        resolved = db_mod._resolve_db_key(self._db_path)
        conn = connections.pop(resolved, None)
        if conn is not None and not getattr(conn, "_closed", False):
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


__all__ = ["LifeSummaryStorage"]
