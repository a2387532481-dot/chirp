"""基于标准库 SQLite 的线程安全持久化层（会话记忆、播报去重、群播报、待办、定时提醒与群聊爬楼缓存）。"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _local_now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class BotStorage:
    """线程安全的本地 SQLite 存储。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session
                    ON chat_messages (session_id, id);

                CREATE TABLE IF NOT EXISTS sent_events (
                    event_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS report_targets (
                    channel TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (channel, target_type, target_id)
                );

                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    done INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notes_scope
                    ON notes (scope_id, done, id);

                CREATE TABLE IF NOT EXISTS known_groups (
                    chat_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS known_users (
                    open_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_label TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    trigger_at TEXT NOT NULL DEFAULT '',
                    repeat_rule TEXT NOT NULL DEFAULT '',
                    creator_id TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    last_fired_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reminders_active
                    ON reminders (active, id);

                CREATE TABLE IF NOT EXISTS group_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_group_messages_chat
                    ON group_messages (chat_id, id);

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tag TEXT NOT NULL DEFAULT '默认',
                    content TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bookmarks_tag
                    ON bookmarks (tag, id);

                CREATE TABLE IF NOT EXISTS rss_feeds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT '偏好',
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_user_memories_cat
                    ON user_memories (category, id);

                CREATE TABLE IF NOT EXISTS knowledge_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    embedding TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_knowledge_source
                    ON knowledge_chunks (source_type, source_id, chunk_index);

                CREATE TABLE IF NOT EXISTS telemetry_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    task_type TEXT NOT NULL DEFAULT 'chat',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    tool_calls INTEGER NOT NULL DEFAULT 0,
                    tool_errors INTEGER NOT NULL DEFAULT 0,
                    fallback_used INTEGER NOT NULL DEFAULT 0,
                    ok INTEGER NOT NULL DEFAULT 1,
                    error_msg TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_telemetry_created
                    ON telemetry_logs (created_at, id);

                CREATE TABLE IF NOT EXISTS skill_states (
                    name TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # 无损向后迁移：为老版本 knowledge_chunks 表补充 embedding 列
            kc_cols = {
                str(r["name"]) for r in cur.execute("PRAGMA table_info(knowledge_chunks)").fetchall()
            }
            if "embedding" not in kc_cols:
                cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN embedding TEXT NOT NULL DEFAULT ''")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- 会话历史记忆 ---

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        max_history: int = 24,
    ) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, content, _utc_now()),
            )
            if max_history > 0:
                cur.execute(
                    """
                    DELETE FROM chat_messages
                    WHERE session_id = ?
                      AND id NOT IN (
                          SELECT id FROM chat_messages
                          WHERE session_id = ?
                          ORDER BY id DESC
                          LIMIT ?
                      )
                    """,
                    (session_id, session_id, max_history),
                )
            self._conn.commit()

    def get_history(self, session_id: str, limit: int = 24) -> list[dict[str, str]]:
        with self._lock:
            cur = self._conn.cursor()
            rows = cur.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content
                    FROM chat_messages
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) sub
                ORDER BY id ASC
                """,
                (session_id, limit),
            ).fetchall()
            return [{"role": str(r["role"]), "content": str(r["content"])} for r in rows]

    def clear_history(self, session_id: str) -> int:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            deleted = cur.rowcount
            self._conn.commit()
            return int(deleted)

    # --- 事件播报去重 ---

    def has_event(self, event_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM sent_events WHERE event_key = ?",
                (event_key,),
            ).fetchone()
            return row is not None

    def mark_event(self, event_key: str, category: str = "general") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sent_events (event_key, category, created_at) VALUES (?, ?, ?)",
                (event_key, category, _utc_now()),
            )
            self._conn.commit()

    # --- 轻量键值状态 ---

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_state WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return default
            return str(row["value"])

    def set_kv(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _utc_now()),
            )
            self._conn.commit()

    # --- 动态绑定的成果播报目标（支持一键绑定飞书群） ---

    def add_report_target(
        self,
        channel: str,
        target_type: str,
        target_id: str,
        label: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO report_targets (channel, target_type, target_id, label, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel, target_type, target_id) DO UPDATE SET
                    label = excluded.label
                """,
                (channel, target_type, target_id, label, _utc_now()),
            )
            self._conn.commit()

    def remove_report_target(self, channel: str, target_type: str, target_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM report_targets WHERE channel = ? AND target_type = ? AND target_id = ?",
                (channel, target_type, target_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_report_targets(self, channel: str) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT target_type, target_id, label, created_at
                FROM report_targets
                WHERE channel = ?
                ORDER BY created_at ASC
                """,
                (channel,),
            ).fetchall()
            return [
                {
                    "target_type": str(r["target_type"]),
                    "target_id": str(r["target_id"]),
                    "label": str(r["label"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    # --- 群/个人随手记待办与灵感 ---

    def add_note(self, scope_id: str, content: str, author: str = "") -> dict[str, Any]:
        clean = content.strip()
        if not clean:
            raise ValueError("待办内容不能为空。")
        now = _utc_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO notes (scope_id, content, author, done, created_at) VALUES (?, ?, ?, 0, ?)",
                (scope_id, clean, author.strip(), now),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid or 0),
                "scope_id": scope_id,
                "content": clean,
                "author": author.strip(),
                "done": False,
                "created_at": now,
            }

    def list_notes(self, scope_id: str, include_done: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            if include_done:
                rows = self._conn.execute(
                    "SELECT id, content, author, done, created_at FROM notes WHERE scope_id = ? ORDER BY done ASC, id DESC LIMIT ?",
                    (scope_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, content, author, done, created_at FROM notes WHERE scope_id = ? AND done = 0 ORDER BY id DESC LIMIT ?",
                    (scope_id, limit),
                ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "content": str(r["content"]),
                    "author": str(r["author"]),
                    "done": bool(r["done"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def complete_note(self, scope_id: str, note_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE notes SET done = 1 WHERE scope_id = ? AND id = ?",
                (scope_id, int(note_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- 已知飞书群聊缓存（与实时拉取接口互补） ---

    def upsert_known_group(self, chat_id: str, name: str = "") -> None:
        cid = chat_id.strip()
        if not cid:
            return
        with self._lock:
            existing = self._conn.execute(
                "SELECT name FROM known_groups WHERE chat_id = ?",
                (cid,),
            ).fetchone()
            resolved_name = name.strip() or (str(existing["name"]) if existing else "")
            self._conn.execute(
                """
                INSERT INTO known_groups (chat_id, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (cid, resolved_name, _utc_now()),
            )
            self._conn.commit()

    def list_known_groups(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id, name, updated_at FROM known_groups ORDER BY updated_at DESC"
            ).fetchall()
            return [
                {
                    "chat_id": str(r["chat_id"]),
                    "name": str(r["name"]) or str(r["chat_id"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]

    # --- 已知飞书用户缓存（用于群聊精准 @指定人） ---

    def upsert_known_user(self, open_id: str, name: str) -> None:
        oid = open_id.strip()
        clean_name = name.strip()
        if not oid or not clean_name:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO known_users (open_id, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(open_id) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (oid, clean_name, _utc_now()),
            )
            self._conn.commit()

    def list_known_users(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT open_id, name, updated_at FROM known_users ORDER BY updated_at DESC"
            ).fetchall()
            return [
                {
                    "open_id": str(r["open_id"]),
                    "name": str(r["name"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]

    def get_known_user_name(self, open_id: str) -> str:
        oid = open_id.strip()
        if not oid:
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT name FROM known_users WHERE open_id = ?",
                (oid,),
            ).fetchone()
            return str(row["name"]).strip() if row else ""

    # --- 定时提醒与定时群发 ---

    def add_reminder(
        self,
        *,
        target_type: str,
        target_id: str,
        target_label: str,
        content: str,
        trigger_at: str = "",
        repeat_rule: str = "",
        creator_id: str = "",
    ) -> dict[str, Any]:
        clean = content.strip()
        if not clean:
            raise ValueError("提醒内容不能为空。")
        now = _local_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO reminders (
                    target_type, target_id, target_label, content,
                    trigger_at, repeat_rule, creator_id, active, last_fired_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
                """,
                (
                    target_type.strip(),
                    target_id.strip(),
                    target_label.strip(),
                    clean,
                    trigger_at.strip(),
                    repeat_rule.strip(),
                    creator_id.strip(),
                    now,
                ),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid or 0),
                "target_type": target_type.strip(),
                "target_id": target_id.strip(),
                "target_label": target_label.strip(),
                "content": clean,
                "trigger_at": trigger_at.strip(),
                "repeat_rule": repeat_rule.strip(),
                "active": True,
                "created_at": now,
            }

    def list_reminders(self, active_only: bool = True, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            if active_only:
                rows = self._conn.execute(
                    "SELECT * FROM reminders WHERE active = 1 ORDER BY id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM reminders ORDER BY active DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "target_type": str(r["target_type"]),
                    "target_id": str(r["target_id"]),
                    "target_label": str(r["target_label"]),
                    "content": str(r["content"]),
                    "trigger_at": str(r["trigger_at"]),
                    "repeat_rule": str(r["repeat_rule"]),
                    "creator_id": str(r["creator_id"]),
                    "active": bool(r["active"]),
                    "last_fired_at": str(r["last_fired_at"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def cancel_reminder(self, reminder_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reminders SET active = 0 WHERE id = ? AND active = 1",
                (int(reminder_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_reminder_fired(
        self,
        reminder_id: int,
        fired_marker: str,
        *,
        deactivate: bool = False,
    ) -> None:
        with self._lock:
            if deactivate:
                self._conn.execute(
                    "UPDATE reminders SET active = 0, last_fired_at = ? WHERE id = ?",
                    (fired_marker, int(reminder_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE reminders SET last_fired_at = ? WHERE id = ?",
                    (fired_marker, int(reminder_id)),
                )
            self._conn.commit()

    # --- 群聊爬楼本地缓存（每群滚动保留最近 200 条） ---

    def append_group_message(
        self,
        chat_id: str,
        sender_name: str,
        content: str,
        max_per_group: int = 200,
    ) -> None:
        cid = chat_id.strip()
        clean = content.strip()
        if not cid or not clean:
            return
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "INSERT INTO group_messages (chat_id, sender_name, content, created_at) VALUES (?, ?, ?, ?)",
                (cid, sender_name.strip() or "群成员", clean, _local_now()),
            )
            if max_per_group > 0:
                cur.execute(
                    """
                    DELETE FROM group_messages
                    WHERE chat_id = ?
                      AND id NOT IN (
                          SELECT id FROM group_messages
                          WHERE chat_id = ?
                          ORDER BY id DESC
                          LIMIT ?
                      )
                    """,
                    (cid, cid, max_per_group),
                )
            self._conn.commit()

    def get_group_messages(self, chat_id: str, limit: int = 50) -> list[dict[str, str]]:
        clamped = max(1, min(200, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT sender_name, content, created_at FROM (
                    SELECT id, sender_name, content, created_at
                    FROM group_messages
                    WHERE chat_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) sub
                ORDER BY id ASC
                """,
                (chat_id.strip(), clamped),
            ).fetchall()
            return [
                {
                    "sender_name": str(r["sender_name"]),
                    "content": str(r["content"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def clear_group_messages(self, chat_id: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM group_messages WHERE chat_id = ?", (chat_id.strip(),))
            self._conn.commit()
            return int(cur.rowcount)

    # --- 随身灵感与知识收藏夹 ---

    def add_bookmark(self, content: str, tag: str = "默认", author: str = "") -> dict[str, Any]:
        clean = content.strip()
        if not clean:
            raise ValueError("收藏内容不能为空。")
        clean_tag = tag.lstrip("#").strip() or "默认"
        now = _local_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO bookmarks (tag, content, author, created_at) VALUES (?, ?, ?, ?)",
                (clean_tag, clean, author.strip(), now),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid or 0),
                "tag": clean_tag,
                "content": clean,
                "author": author.strip(),
                "created_at": now,
            }

    def search_bookmarks(self, query: str = "", tag: str = "", limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip()
        t = tag.lstrip("#").strip()
        with self._lock:
            if t and q:
                rows = self._conn.execute(
                    "SELECT id, tag, content, author, created_at FROM bookmarks WHERE tag LIKE ? AND content LIKE ? ORDER BY id DESC LIMIT ?",
                    (f"%{t}%", f"%{q}%", limit),
                ).fetchall()
            elif t:
                rows = self._conn.execute(
                    "SELECT id, tag, content, author, created_at FROM bookmarks WHERE tag LIKE ? ORDER BY id DESC LIMIT ?",
                    (f"%{t}%", limit),
                ).fetchall()
            elif q:
                rows = self._conn.execute(
                    "SELECT id, tag, content, author, created_at FROM bookmarks WHERE content LIKE ? OR tag LIKE ? ORDER BY id DESC LIMIT ?",
                    (f"%{q}%", f"%{q}%", limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, tag, content, author, created_at FROM bookmarks ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "tag": str(r["tag"]),
                    "content": str(r["content"]),
                    "author": str(r["author"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def delete_bookmark(self, bookmark_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM bookmarks WHERE id = ?", (int(bookmark_id),))
            self._conn.commit()
            return cur.rowcount > 0

    # --- RSS 订阅源管理 ---

    def add_rss_feed(self, name: str, url: str) -> dict[str, Any]:
        clean_name = name.strip()
        clean_url = url.strip()
        if not clean_name or not clean_url:
            raise ValueError("订阅名称和 RSS 链接均不能为空。")
        now = _local_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO rss_feeds (name, url, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET name = excluded.name
                """,
                (clean_name, clean_url, now),
            )
            row = self._conn.execute(
                "SELECT id, name, url, created_at FROM rss_feeds WHERE url = ?",
                (clean_url,),
            ).fetchone()
            self._conn.commit()
            return {
                "id": int(row["id"]),
                "name": str(row["name"]),
                "url": str(row["url"]),
                "created_at": str(row["created_at"]),
            }

    def list_rss_feeds(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT id, name, url, created_at FROM rss_feeds ORDER BY id ASC").fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "name": str(r["name"]),
                    "url": str(r["url"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def remove_rss_feed(self, key: str) -> bool:
        k = key.lstrip("#").strip()
        if not k:
            return False
        with self._lock:
            if k.isdigit():
                cur = self._conn.execute("DELETE FROM rss_feeds WHERE id = ?", (int(k),))
            else:
                cur = self._conn.execute("DELETE FROM rss_feeds WHERE name = ? OR url = ?", (k, k))
            self._conn.commit()
            return cur.rowcount > 0

    # --- 长期用户画像记忆（Long-term Memory） ---

    def add_user_memory(self, content: str, category: str = "偏好") -> dict[str, Any]:
        clean = content.strip()
        if not clean:
            raise ValueError("记忆内容不能为空。")
        cat = category.lstrip("#").strip() or "偏好"
        now = _local_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO user_memories (category, content, created_at) VALUES (?, ?, ?)",
                (cat, clean, now),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid or 0),
                "category": cat,
                "content": clean,
                "created_at": now,
            }

    def list_user_memories(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, category, content, created_at FROM user_memories ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "category": str(r["category"]),
                    "content": str(r["content"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def delete_user_memory(self, memory_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM user_memories WHERE id = ?", (int(memory_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def add_user_memory_if_new(self, content: str, category: str = "偏好") -> dict[str, Any] | None:
        """去重写入长期记忆（避免后台自动提炼反复存入相同事实）。"""
        clean = content.strip()
        if not clean:
            return None
        norm = "".join(clean.lower().split())
        existing = self.list_user_memories(limit=60)
        for item in existing:
            old_norm = "".join(str(item["content"]).lower().split())
            if not old_norm:
                continue
            if norm == old_norm or norm in old_norm or old_norm in norm:
                return None
            # 字符集重叠度超过 75% 视为高度重复
            s1, s2 = set(norm), set(old_norm)
            if s1 and s2 and (len(s1 & s2) / max(len(s1), len(s2))) >= 0.78:
                return None
        return self.add_user_memory(clean, category=category)

    # --- 轻量知识库分块存储（RAG，支持 BM25 + 语义向量混合检索） ---

    def upsert_knowledge_chunks(
        self,
        source_type: str,
        source_id: str,
        title: str,
        chunks: list[str],
        embeddings: list[list[float]] | None = None,
    ) -> int:
        import json as _json

        now = _local_now()
        with self._lock:
            self._conn.execute(
                "DELETE FROM knowledge_chunks WHERE source_type = ? AND source_id = ?",
                (source_type, str(source_id)),
            )
            inserted = 0
            for idx, chunk in enumerate(chunks, start=1):
                clean = chunk.strip()
                if not clean:
                    continue
                emb_str = ""
                if embeddings and (idx - 1) < len(embeddings) and embeddings[idx - 1]:
                    emb_str = _json.dumps(embeddings[idx - 1], separators=(",", ":"))
                self._conn.execute(
                    """
                    INSERT INTO knowledge_chunks (source_type, source_id, title, chunk_index, content, embedding, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (source_type, str(source_id), title.strip() or source_id, idx, clean, emb_str, now),
                )
                inserted += 1
            self._conn.commit()
            return inserted

    def delete_knowledge_source(self, source_type: str, source_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM knowledge_chunks WHERE source_type = ? AND source_id = ?",
                (source_type, str(source_id)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def list_knowledge_chunks(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, source_type, source_id, title, chunk_index, content, embedding, created_at
                FROM knowledge_chunks
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "source_type": str(r["source_type"]),
                    "source_id": str(r["source_id"]),
                    "title": str(r["title"]),
                    "chunk_index": int(r["chunk_index"]),
                    "content": str(r["content"]),
                    "embedding": str(r["embedding"] or ""),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def get_knowledge_stats(self) -> dict[str, int]:
        with self._lock:
            total_chunks = int(self._conn.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()[0])
            total_sources = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT source_type, source_id FROM knowledge_chunks)"
                ).fetchone()[0]
            )
            return {"chunks": total_chunks, "sources": total_sources}

    # --- Skills 开关状态 ---

    def get_skill_states(self) -> dict[str, bool]:
        with self._lock:
            rows = self._conn.execute("SELECT name, enabled FROM skill_states").fetchall()
            return {str(r["name"]): bool(r["enabled"]) for r in rows}

    def set_skill_enabled(self, name: str, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO skill_states (name, enabled, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (name.strip(), 1 if enabled else 0, _local_now()),
            )
            self._conn.commit()

    # --- 全链路可观测性（Telemetry & Eval） ---

    def record_telemetry(
        self,
        *,
        provider: str,
        model: str,
        task_type: str = "chat",
        latency_ms: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        tool_calls: int = 0,
        tool_errors: int = 0,
        fallback_used: bool = False,
        ok: bool = True,
        error_msg: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO telemetry_logs (
                    provider, model, task_type, latency_ms,
                    prompt_tokens, completion_tokens, tool_calls, tool_errors,
                    fallback_used, ok, error_msg, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider.strip() or "unknown",
                    model.strip() or "unknown",
                    task_type.strip() or "chat",
                    max(0, int(latency_ms)),
                    max(0, int(prompt_tokens)),
                    max(0, int(completion_tokens)),
                    max(0, int(tool_calls)),
                    max(0, int(tool_errors)),
                    1 if fallback_used else 0,
                    1 if ok else 0,
                    error_msg[:240],
                    _local_now(),
                ),
            )
            self._conn.commit()

    def get_telemetry_summary(self, days: int = 7) -> dict[str, Any]:
        since = (dt.datetime.now() - dt.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT provider, model, task_type, latency_ms,
                       prompt_tokens, completion_tokens, tool_calls, tool_errors,
                       fallback_used, ok
                FROM telemetry_logs
                WHERE created_at >= ?
                ORDER BY id DESC
                """,
                (since,),
            ).fetchall()

        total = len(rows)
        if total == 0:
            return {
                "days": days,
                "total_calls": 0,
                "success_rate": 0.0,
                "avg_latency_ms": 0,
                "p95_latency_ms": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "tool_calls": 0,
                "tool_success_rate": 100.0,
                "fallback_count": 0,
                "by_provider": {},
                "by_task": {},
            }

        ok_cnt = sum(1 for r in rows if r["ok"])
        latencies = sorted(int(r["latency_ms"]) for r in rows)
        p95_idx = min(total - 1, max(0, int(total * 0.95) - 1))
        prompt_sum = sum(int(r["prompt_tokens"]) for r in rows)
        comp_sum = sum(int(r["completion_tokens"]) for r in rows)
        tool_sum = sum(int(r["tool_calls"]) for r in rows)
        tool_err = sum(int(r["tool_errors"]) for r in rows)
        fb_cnt = sum(1 for r in rows if r["fallback_used"])

        by_provider: dict[str, dict[str, Any]] = {}
        by_task: dict[str, int] = {}
        for r in rows:
            prov = str(r["provider"])
            entry = by_provider.setdefault(prov, {"calls": 0, "ok": 0, "tokens": 0, "lat_sum": 0})
            entry["calls"] += 1
            entry["ok"] += 1 if r["ok"] else 0
            entry["tokens"] += int(r["prompt_tokens"]) + int(r["completion_tokens"])
            entry["lat_sum"] += int(r["latency_ms"])
            task = str(r["task_type"])
            by_task[task] = by_task.get(task, 0) + 1

        for entry in by_provider.values():
            entry["avg_latency_ms"] = int(entry["lat_sum"] / max(1, entry["calls"]))
            del entry["lat_sum"]

        return {
            "days": days,
            "total_calls": total,
            "success_rate": round(ok_cnt * 100.0 / total, 1),
            "avg_latency_ms": int(sum(latencies) / total),
            "p95_latency_ms": latencies[p95_idx],
            "prompt_tokens": prompt_sum,
            "completion_tokens": comp_sum,
            "total_tokens": prompt_sum + comp_sum,
            "tool_calls": tool_sum,
            "tool_success_rate": round((tool_sum - tool_err) * 100.0 / tool_sum, 1) if tool_sum > 0 else 100.0,
            "fallback_count": fb_cnt,
            "by_provider": by_provider,
            "by_task": by_task,
        }

    # --- 近 N 天活动聚合（供 /周报 自动生成） ---

    def list_recent_activity(self, days: int = 7) -> dict[str, Any]:
        since_local = (dt.datetime.now() - dt.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d %H:%M:%S")
        since_utc = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(days)))).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        with self._lock:
            done_notes = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, content, author, created_at FROM notes WHERE done = 1 AND created_at >= ? ORDER BY id DESC LIMIT 30",
                    (since_utc,),
                ).fetchall()
            ]
            open_notes = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, content, author, created_at FROM notes WHERE done = 0 ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            bookmarks = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, tag, content, created_at FROM bookmarks WHERE created_at >= ? ORDER BY id DESC LIMIT 25",
                    (since_local,),
                ).fetchall()
            ]
            group_msgs = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT chat_id, sender_name, content, created_at FROM group_messages WHERE created_at >= ? ORDER BY id DESC LIMIT 60",
                    (since_local,),
                ).fetchall()
            ]
        return {
            "days": days,
            "done_notes": done_notes,
            "open_notes": open_notes,
            "bookmarks": bookmarks,
            "group_messages": group_msgs,
        }

    # --- 群聊免 @ 活跃模式与机器人发出消息追踪（用于识别引用回复小鸡） ---

    def get_group_mode(self, chat_id: str, default: str = "smart") -> str:
        cid = (chat_id or "").strip()
        if not cid:
            return default
        saved = (self.get_kv(f"group_mode:{cid}") or "").strip().lower()
        return saved if saved in ("smart", "active", "mention_only") else default

    def set_group_mode(self, chat_id: str, mode: str) -> None:
        cid = (chat_id or "").strip()
        if not cid:
            return
        clean_mode = (mode or "smart").strip().lower()
        if clean_mode not in ("smart", "active", "mention_only"):
            clean_mode = "smart"
        self.set_kv(f"group_mode:{cid}", clean_mode)

    def record_bot_message_id(self, message_id: str, chat_id: str = "") -> None:
        mid = (message_id or "").strip()
        if not mid:
            return
        self.mark_event(f"feishu_bot_msg:{mid}", category=f"bot_sent:{chat_id[:32]}")

    def is_bot_message_id(self, message_id: str) -> bool:
        mid = (message_id or "").strip()
        if not mid:
            return False
        return self.has_event(f"feishu_bot_msg:{mid}")
