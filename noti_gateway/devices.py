"""设备收件箱与在线流：自建推送的 Android 订阅者。

分两层：
- :class:`DeviceStore`：SQLite 持久化（与投递队列同库文件、独立连接，WAL 并发安全），
  负责设备注册、按游标查询、ack、动作与保留期清理；
- :class:`DeviceStreams`：进程内在线连接表，每台设备可有多条 SSE，队列满时投递
  ``{"resync": True}`` 哨兵让客户端带游标重连，而不是静默丢消息。

投递语义：at-least-once。消息先落库再唤醒在线流；客户端按 ``event_id`` 去重，
用 ``device_inbox.id`` 作游标补课，因此断线、重连、进程重启都不会丢。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .cards import category_matches
from .config import DevicesCfg
from .models import LEVELS, Notification

_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    device_id     TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    app_id        TEXT NOT NULL DEFAULT '',
    group_name    TEXT NOT NULL DEFAULT '',
    capabilities  TEXT NOT NULL DEFAULT '[]',
    filters       TEXT NOT NULL DEFAULT '{}',
    owner         TEXT NOT NULL DEFAULT '',
    cursor        INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL,
    last_seen_at  REAL NOT NULL DEFAULT 0,
    revoked_at    REAL
);

CREATE TABLE IF NOT EXISTS device_inbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT 'other',
    level       TEXT NOT NULL DEFAULT 'info',
    title       TEXT NOT NULL DEFAULT '',
    payload     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    acked_at    REAL,
    UNIQUE(device_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_inbox_device ON device_inbox(device_id, id);
CREATE INDEX IF NOT EXISTS idx_inbox_event ON device_inbox(event_id);

CREATE TABLE IF NOT EXISTS device_actions (
    id          TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    action_id   TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL DEFAULT 'pending',
    request     TEXT NOT NULL DEFAULT '{}',
    result      TEXT NOT NULL DEFAULT '{}',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_event ON device_actions(event_id);
"""

_LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}


class DeviceStore:
    """设备与收件箱的持久化层；所有阻塞调用都通过 ``asyncio.to_thread`` 包装。"""

    def __init__(self, path: str | Path, cfg: DevicesCfg) -> None:
        self.path = str(path)
        self.cfg = cfg
        self._lock = threading.Lock()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(_SCHEMA)
            self._db.commit()

    # ---------------- 同步底层 ----------------

    def _one_sync(self, sql: str, args: tuple = ()) -> dict | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all_sync(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def _exec_sync(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur.rowcount

    def _register_sync(self, device: dict[str, Any]) -> dict:
        now = time.time()
        did = device["device_id"]
        name = str(device.get("name") or "")
        app_id = str(device.get("app_id") or "")
        group = device.get("group_name")
        caps = device.get("capabilities")
        filters = device.get("filters")
        with self._lock:
            old = self._db.execute(
                "SELECT * FROM devices WHERE device_id = ?", (did,)
            ).fetchone()
            if old is None:
                self._db.execute(
                    """INSERT INTO devices
                       (device_id, name, app_id, group_name, capabilities, filters,
                        owner, cursor, created_at, last_seen_at)
                       VALUES (?,?,?,?,?,?,?,0,?,?)""",
                    (
                        did, name, app_id, group or "",
                        json.dumps(caps if caps is not None else [], ensure_ascii=False),
                        json.dumps(filters if filters is not None else {}, ensure_ascii=False),
                        device.get("owner") or "", now, now,
                    ),
                )
            else:
                if old["owner"] and device.get("owner") and old["owner"] != device["owner"]:
                    raise PermissionError(f"device {did} belongs to another key")
                self._db.execute(
                    """UPDATE devices SET name=?, app_id=?, group_name=?, capabilities=?,
                           filters=?, last_seen_at=? WHERE device_id=?""",
                    (
                        name or old["name"], app_id or old["app_id"],
                        group if group is not None else old["group_name"],
                        json.dumps(caps, ensure_ascii=False) if caps is not None else old["capabilities"],
                        json.dumps(filters, ensure_ascii=False) if filters is not None else old["filters"],
                        now, did,
                    ),
                )
            self._db.commit()
            row = self._db.execute("SELECT * FROM devices WHERE device_id = ?", (did,)).fetchone()
            cursor = self._db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM device_inbox WHERE device_id = ?", (did,)
            ).fetchone()[0]
        out = dict(row)
        out["cursor"] = int(out["cursor"] or 0)
        out["max_seq"] = int(cursor or 0)
        return self._public(out)

    @staticmethod
    def _public(row: dict) -> dict:
        out = dict(row)
        for key in ("capabilities", "filters"):
            try:
                out[key] = json.loads(out.get(key) or ("[]" if key == "capabilities" else "{}"))
            except (TypeError, ValueError):
                out[key] = [] if key == "capabilities" else {}
        return out

    def _touch_sync(self, device_id: str) -> None:
        self._exec_sync("UPDATE devices SET last_seen_at=? WHERE device_id=?", (time.time(), device_id))

    def _enqueue_sync(self, device_ids: list[str], n: Notification,
                      min_level: str = "debug", categories: list[str] | None = None) -> list[tuple[str, dict]]:
        payload = json.dumps(n.to_dict(), ensure_ascii=False)
        now = time.time()
        floor = _LEVEL_RANK.get(min_level, 0)
        if _LEVEL_RANK.get(n.level, 1) < floor:
            return []
        if categories and n.category not in categories:
            return []
        out: list[tuple[str, dict]] = []
        with self._lock:
            for did in device_ids:
                row = self._db.execute(
                    "SELECT filters, revoked_at FROM devices WHERE device_id = ?", (did,)
                ).fetchone()
                if row is None or row["revoked_at"]:
                    continue
                try:
                    filters = json.loads(row["filters"] or "{}")
                except ValueError:
                    filters = {}
                if not _passes(filters, n):
                    continue
                try:
                    self._db.execute(
                        """INSERT INTO device_inbox
                           (device_id, event_id, source, category, level, title, payload, created_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (did, n.event_id, n.source, n.category or "other", n.level,
                         n.title, payload, now),
                    )
                except sqlite3.IntegrityError:
                    continue  # 同一设备重复投递：幂等
                rid = self._db.execute("SELECT last_insert_rowid()").fetchone()[0]
                out.append((did, {"id": int(rid), "event_id": n.event_id, "payload": payload}))
            self._db.commit()
        return out

    def _inbox_sync(self, device_id: str, since: int, limit: int) -> list[dict]:
        rows = self._all_sync(
            """SELECT id, event_id, source, category, level, title, payload, created_at, acked_at
                 FROM device_inbox
                WHERE device_id = ? AND id > ?
                ORDER BY id ASC LIMIT ?""",
            (device_id, since, limit),
        )
        for r in rows:
            try:
                r["message"] = json.loads(r.pop("payload"))
            except ValueError:
                r["message"] = {}
        return rows

    def _ack_sync(self, device_id: str, cursor: int, event_ids: list[str]) -> int:
        now = time.time()
        changed = 0
        with self._lock:
            if event_ids:
                marks = ",".join("?" for _ in event_ids)
                cur = self._db.execute(
                    f"UPDATE device_inbox SET acked_at=? WHERE device_id=? AND event_id IN ({marks})",
                    (now, device_id, *event_ids),
                )
                changed = cur.rowcount
            else:
                cur = self._db.execute(
                    "UPDATE device_inbox SET acked_at=? WHERE device_id=? AND id<=? AND acked_at IS NULL",
                    (now, device_id, cursor),
                )
                changed = cur.rowcount
            if cursor > 0:
                self._db.execute(
                    "UPDATE devices SET cursor=MAX(cursor, ?), last_seen_at=? WHERE device_id=?",
                    (cursor, now, device_id),
                )
            self._db.commit()
        return changed

    def _sources_sync(self, device_id: str) -> list[dict]:
        return self._all_sync(
            """SELECT source, category, COUNT(*) AS total,
                      SUM(CASE WHEN acked_at IS NULL THEN 1 ELSE 0 END) AS unread,
                      MAX(created_at) AS latest
                 FROM device_inbox WHERE device_id = ?
                GROUP BY source, category ORDER BY latest DESC""",
            (device_id,),
        )

    def _resolve_sync(self, selector: str) -> list[str]:
        rows = self._all_sync("SELECT device_id, group_name, capabilities, filters FROM devices WHERE revoked_at IS NULL")
        want = (selector or "*").strip()
        out: list[str] = []
        for r in rows:
            did = r["device_id"]
            group = r["group_name"] or ""
            caps = _loads_list(r["capabilities"])
            match = (
                want in ("", "*")
                or did == want
                or (want.startswith("group:") and group == want[6:])
                or (want.startswith("cap:") and want[4:] in caps)
            )
            if not match:
                continue
            try:
                filters = json.loads(r["filters"] or "{}")
            except ValueError:
                filters = {}
            if filters.get("enabled") is False:
                continue
            out.append(did)
        return out

    def _prune_sync(self) -> int:
        cutoff = time.time() - self.cfg.retention_days * 86400
        removed = 0
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM device_inbox WHERE acked_at IS NOT NULL AND created_at < ?", (cutoff,)
            )
            removed += cur.rowcount
            # 每设备硬上限：先删已 ack 的最旧行
            over = self._db.execute(
                """SELECT device_id FROM device_inbox GROUP BY device_id
                    HAVING COUNT(*) > ?""",
                (self.cfg.max_rows_per_device,),
            ).fetchall()
            for (did,) in over:
                cur = self._db.execute(
                    """DELETE FROM device_inbox WHERE id IN (
                         SELECT id FROM device_inbox WHERE device_id=? AND acked_at IS NOT NULL
                          ORDER BY id ASC LIMIT 500)""",
                    (did,),
                )
                removed += cur.rowcount
            self._db.commit()
        return removed

    # ---------------- 异步包装 ----------------

    async def register(self, device: dict[str, Any]) -> dict:
        return await asyncio.to_thread(self._register_sync, device)

    async def get(self, device_id: str) -> dict | None:
        row = await asyncio.to_thread(self._one_sync, "SELECT * FROM devices WHERE device_id=?", (device_id,))
        return self._public(row) if row else None

    async def list(self, include_revoked: bool = False) -> list[dict]:
        sql = "SELECT * FROM devices" + ("" if include_revoked else " WHERE revoked_at IS NULL")
        return [self._public(r) for r in await asyncio.to_thread(self._all_sync, sql + " ORDER BY created_at")]

    async def update(self, device_id: str, fields: dict[str, Any]) -> dict | None:
        allowed = {"name", "app_id", "group_name", "capabilities", "filters"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("capabilities", "filters"):
                value = json.dumps(value, ensure_ascii=False)
            sets.append(f"{key}=?")
            args.append(value)
        if sets:
            await asyncio.to_thread(self._exec_sync,
                                   f"UPDATE devices SET {', '.join(sets)} WHERE device_id=?",
                                   (*args, device_id))
        return await self.get(device_id)

    async def touch(self, device_id: str) -> None:
        await asyncio.to_thread(self._touch_sync, device_id)

    async def revoke(self, device_id: str) -> bool:
        return bool(await asyncio.to_thread(
            self._exec_sync, "UPDATE devices SET revoked_at=? WHERE device_id=?", (time.time(), device_id)
        ))

    async def resolve(self, selector: str) -> list[str]:
        return await asyncio.to_thread(self._resolve_sync, selector)

    async def enqueue(self, device_ids: list[str], n: Notification,
                      min_level: str = "debug", categories: list[str] | None = None) -> list[tuple[str, dict]]:
        return await asyncio.to_thread(
            self._enqueue_sync, device_ids, n, min_level, categories or []
        )

    async def inbox(self, device_id: str, since: int = 0, limit: int = 200) -> list[dict]:
        return await asyncio.to_thread(self._inbox_sync, device_id, since, limit)

    async def ack(self, device_id: str, cursor: int = 0, event_ids: list[str] | None = None) -> int:
        return await asyncio.to_thread(self._ack_sync, device_id, cursor, event_ids or [])

    async def sources(self, device_id: str) -> list[dict]:
        return await asyncio.to_thread(self._sources_sync, device_id)

    async def prune(self) -> int:
        return await asyncio.to_thread(self._prune_sync)

    # ---------------- 动作 ----------------

    async def create_action(self, device_id: str, event_id: str, action: dict[str, Any],
                            request: dict[str, Any]) -> dict:
        aid = uuid.uuid4().hex
        now = time.time()
        await asyncio.to_thread(
            self._exec_sync,
            """INSERT INTO device_actions
               (id, device_id, event_id, action_id, kind, state, request, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (aid, device_id, event_id, str(action.get("id") or ""), str(action.get("kind") or ""),
             "pending", json.dumps(request, ensure_ascii=False), now, now),
        )
        return await self.get_action(aid) or {}

    async def get_action(self, action_id: str) -> dict | None:
        row = await asyncio.to_thread(self._one_sync, "SELECT * FROM device_actions WHERE id=?", (action_id,))
        if not row:
            return None
        for key in ("request", "result"):
            try:
                row[key] = json.loads(row.get(key) or "{}")
            except ValueError:
                row[key] = {}
        return row

    async def finish_action(self, action_id: str, state: str, result: dict[str, Any]) -> None:
        await asyncio.to_thread(
            self._exec_sync,
            "UPDATE device_actions SET state=?, result=?, updated_at=? WHERE id=?",
            (state, json.dumps(result, ensure_ascii=False), time.time(), action_id),
        )

    async def message(self, device_id: str, event_id: str) -> dict | None:
        row = await asyncio.to_thread(
            self._one_sync,
            "SELECT * FROM device_inbox WHERE device_id=? AND event_id=?", (device_id, event_id),
        )
        if row:
            try:
                row["message"] = json.loads(row.pop("payload"))
            except ValueError:
                row["message"] = {}
        return row

    async def receipts(self, event_id: str) -> list[dict]:
        rows = await asyncio.to_thread(
            self._all_sync,
            """SELECT device_id, created_at AS accepted_at, acked_at
                 FROM device_inbox WHERE event_id=? ORDER BY id""",
            (event_id,),
        )
        return rows


    def close(self) -> None:
        with self._lock:
            self._db.close()


def _loads_list(raw: str) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def _passes(filters: dict[str, Any], n: Notification) -> bool:
    """服务端粗过滤：只做便宜且确定的字段，静默时段留给客户端。"""
    if filters.get("enabled") is False:
        return False
    floor = _LEVEL_RANK.get(str(filters.get("min_level", "debug")), 0)
    if _LEVEL_RANK.get(n.level, 1) < floor:
        return False
    cats = filters.get("categories") or []
    if cats and not category_matches(n.category, cats):
        return False
    muted = filters.get("muted_sources") or []
    if n.source in muted:
        return False
    return True


class _Conn:
    __slots__ = ("device_id", "queue")

    def __init__(self, device_id: str, size: int) -> None:
        self.device_id = device_id
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, size))


class DeviceStreams:
    """进程内在线设备连接表；慢客户端只会被要求 resync，不阻塞投递。"""

    def __init__(self, buffer: int = 256) -> None:
        self.buffer = buffer
        self._conns: dict[str, set[_Conn]] = {}

    def connect(self, device_id: str) -> _Conn:
        conn = _Conn(device_id, self.buffer)
        self._conns.setdefault(device_id, set()).add(conn)
        return conn

    def disconnect(self, conn: _Conn) -> None:
        peers = self._conns.get(conn.device_id)
        if peers is not None:
            peers.discard(conn)
            if not peers:
                self._conns.pop(conn.device_id, None)

    def online(self, device_id: str) -> int:
        return len(self._conns.get(device_id, ()))

    def count(self) -> int:
        return sum(len(v) for v in self._conns.values())

    def publish(self, device_id: str, item: dict[str, Any]) -> int:
        delivered = 0
        for conn in list(self._conns.get(device_id, ())):
            try:
                conn.queue.put_nowait(item)
                delivered += 1
            except asyncio.QueueFull:
                # 丢最旧的一条，换成 resync 哨兵：客户端带游标重连即可补齐
                with contextlib.suppress(asyncio.QueueEmpty):
                    conn.queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    conn.queue.put_nowait({"resync": True})
        return delivered
