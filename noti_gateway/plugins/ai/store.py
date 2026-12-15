"""AI 聊天存储：同一 SQLite 文件里的 ai_sessions / ai_messages / ai_users 三张表。

- ai_sessions：会话。每人可建多个，name 在同一 openid 下唯一；
               preset / overrides 是会话级设置（#AI 预设 …、#AI 配置 …）
- ai_messages：会话消息流水（role = user | assistant），id 升序即对话顺序
- ai_users   ：每人一条，记「当前会话」指针

同步方法，调用方用 asyncio.to_thread 包裹（同 reminders.ReminderStore）。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from typing import Any

# 每会话保留的最近消息条数（更早的在追加时裁掉，防长期聊天把库撑大）
KEEP_MESSAGES = 500


class NameTaken(ValueError):
    """会话名在该用户下已被占用。"""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    openid      TEXT    NOT NULL,
    name        TEXT    NOT NULL,
    preset      TEXT    NOT NULL DEFAULT '',
    overrides   TEXT    NOT NULL DEFAULT '{}',   -- JSON：会话级配置覆盖
    created_at  REAL    NOT NULL,
    updated_at  REAL    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_sessions_owner ON ai_sessions(openid, name);
CREATE TABLE IF NOT EXISTS ai_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL,
    role        TEXT    NOT NULL,               -- user | assistant
    content     TEXT    NOT NULL,
    ts          REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_messages_session ON ai_messages(session_id, id);
CREATE TABLE IF NOT EXISTS ai_users (
    openid              TEXT PRIMARY KEY,
    current_session_id  INTEGER
);
"""

_COUNT_SQL = "(SELECT COUNT(*) FROM ai_messages m WHERE m.session_id = s.id)"


class AiStore:
    """会话与消息的增删查。单个连接跨线程使用（check_same_thread=False），靠调用方串行化。"""

    def __init__(self, db_path: str) -> None:
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(_SCHEMA)
        # Additive migration: legacy QQ histories keep their exact role/content shape.
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(ai_messages)")}
        if "metadata" not in columns:
            self._db.execute("ALTER TABLE ai_messages ADD COLUMN metadata TEXT NOT NULL DEFAULT '{}'")
        self._db.commit()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._db.close()

    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        if "overrides" in d:
            try:
                d["overrides"] = json.loads(d["overrides"] or "{}")
            except ValueError:
                d["overrides"] = {}
        return d

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """单条写入并提交。唯一约束（会话重名）在执行 INSERT/UPDATE 时就会触发，
        所以执行与提交两处都要接住，统一转成 NameTaken。"""
        try:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur
        except sqlite3.IntegrityError:
            self._db.rollback()
            raise NameTaken("这个名字已经被其他会话占用了") from None

    # ---------------- 会话 ----------------

    def list_sessions(self, openid: str) -> list[dict]:
        """该用户的全部会话，按创建顺序（即列表里显示的序号）。"""
        rows = self._db.execute(
            f"SELECT s.*, {_COUNT_SQL} AS msg_count FROM ai_sessions s WHERE s.openid = ? ORDER BY s.id",
            (openid,),
        ).fetchall()
        return [self._row(r) for r in rows]  # type: ignore[misc]

    def get(self, session_id: int) -> dict | None:
        return self._row(self._db.execute(
            f"SELECT s.*, {_COUNT_SQL} AS msg_count FROM ai_sessions s WHERE s.id = ?", (session_id,)
        ).fetchone())

    def get_by_name(self, openid: str, name: str) -> dict | None:
        return self._row(self._db.execute(
            "SELECT * FROM ai_sessions WHERE openid = ? AND name = ?", (openid, name)
        ).fetchone())

    def create(self, openid: str, name: str, preset: str = "") -> dict:
        now = time.time()
        cur = self._write(
            "INSERT INTO ai_sessions (openid, name, preset, created_at, updated_at) VALUES (?,?,?,?,?)",
            (openid, name, preset, now, now),
        )
        return self.get(cur.lastrowid)  # type: ignore[return-value]

    def rename(self, session_id: int, new_name: str) -> None:
        self._write("UPDATE ai_sessions SET name = ?, updated_at = ? WHERE id = ?",
                    (new_name, time.time(), session_id))

    def delete(self, session_id: int) -> None:
        with self._db:  # 消息与会话一起删，要么都删要么都不删
            self._db.execute("DELETE FROM ai_messages WHERE session_id = ?", (session_id,))
            self._db.execute("DELETE FROM ai_sessions WHERE id = ?", (session_id,))

    def set_preset(self, session_id: int, preset: str) -> None:
        self._write("UPDATE ai_sessions SET preset = ?, updated_at = ? WHERE id = ?",
                    (preset, time.time(), session_id))

    def set_overrides(self, session_id: int, overrides: dict) -> None:
        self._write("UPDATE ai_sessions SET overrides = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(overrides, ensure_ascii=False), time.time(), session_id))

    # ---------------- 当前会话 ----------------

    def current(self, openid: str) -> dict | None:
        return self._row(self._db.execute(
            f"SELECT s.*, {_COUNT_SQL} AS msg_count FROM ai_users u "
            "JOIN ai_sessions s ON s.id = u.current_session_id WHERE u.openid = ?",
            (openid,),
        ).fetchone())

    def set_current(self, openid: str, session_id: int) -> None:
        self._write(
            "INSERT INTO ai_users (openid, current_session_id) VALUES (?,?) "
            "ON CONFLICT(openid) DO UPDATE SET current_session_id = excluded.current_session_id",
            (openid, session_id),
        )

    def ensure_current(self, openid: str, default_name: str = "默认") -> dict:
        """取当前会话；没有就建一个默认会话并设为当前（首次使用）。"""
        sess = self.current(openid)
        if sess is not None:
            return sess
        sess = self.get_by_name(openid, default_name)  # 默认会话曾建过但指针丢了
        if sess is None:
            sess = self.create(openid, default_name)
        self.set_current(openid, sess["id"])
        return sess

    # ---------------- 消息 ----------------

    def history(self, session_id: int, limit: int) -> list[dict]:
        """最近 limit 条，按时间正序返回（直接拼进 messages）。"""
        if limit <= 0:
            return []
        rows = self._db.execute(
            "SELECT role, content FROM ai_messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def history_detail(self, session_id: int, limit: int) -> list[dict]:
        """Browser history includes stored observations, never sent back to the model."""
        if limit <= 0:
            return []
        rows = self._db.execute(
            "SELECT role, content, metadata, ts FROM ai_messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        result = []
        for row in reversed(rows):
            item = {"role": row["role"], "content": row["content"], "ts": row["ts"]}
            if row["role"] == "assistant":
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                if isinstance(metadata, dict) and metadata:
                    item["metadata"] = metadata
            result.append(item)
        return result

    def append_pair(self, session_id: int, user_text: str, assistant_text: str,
                    metadata: dict | None = None) -> None:
        """一轮问答一起入库（任何一步失败都不会只留半轮）。"""
        encoded_metadata = json.dumps(metadata or {}, ensure_ascii=False, allow_nan=False)
        if len(encoded_metadata.encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("回答元数据超出大小限制")
        now = time.time()
        with self._db:
            # 旧请求即使绕过命令层防护，也不能给已删除会话留下无父会话的消息。
            if self._db.execute("SELECT 1 FROM ai_sessions WHERE id = ?", (session_id,)).fetchone() is None:
                raise ValueError("会话已删除，无法保存问答")
            self._db.execute(
                "INSERT INTO ai_messages (session_id, role, content, ts) VALUES (?,?,?,?)",
                (session_id, "user", user_text, now),
            )
            self._db.execute(
                "INSERT INTO ai_messages (session_id, role, content, ts, metadata) VALUES (?,?,?,?,?)",
                (session_id, "assistant", assistant_text, now + 0.001, encoded_metadata),
            )
            self._db.execute("UPDATE ai_sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            self._db.execute(
                "DELETE FROM ai_messages WHERE session_id = ? AND id NOT IN "
                "(SELECT id FROM ai_messages WHERE session_id = ? ORDER BY id DESC LIMIT ?)",
                (session_id, session_id, KEEP_MESSAGES),
            )

    def clear(self, session_id: int) -> int:
        """清空会话消息，返回删掉的条数。"""
        cur = self._write("DELETE FROM ai_messages WHERE session_id = ?", (session_id,))
        return cur.rowcount

    # ---------------- 观测 ----------------

    def totals(self) -> dict[str, int]:
        s = self._db.execute("SELECT COUNT(*) FROM ai_sessions").fetchone()[0]
        m = self._db.execute("SELECT COUNT(*) FROM ai_messages").fetchone()[0]
        return {"sessions": int(s), "messages": int(m)}
