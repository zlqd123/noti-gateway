"""chatdownload 归档筛选：只保存没有被其他插件接管/响应的事件。

覆盖：
  [1] claim_event 只在 dispatch_event 的同一事件上有效
  [2] 监听者认领 / 指令命中（含不回复）/ 会话接管 / 成功回复 都会跳过归档
  [3] 无人认领的普通消息、未知指令 仍然归档；非 C2C 事件不归档
  [4] skip_handled=false 恢复全量归档
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import ChatdownloadCfg  # noqa: E402
from noti_gateway.plugins import PluginCtx  # noqa: E402
from noti_gateway.plugins.chatdownload import ChatDownloader  # noqa: E402


class FakeDisp:
    def __init__(self) -> None:
        self.sent = []

    async def submit(self, n, wait=False, dedup=True):
        self.sent.append(n)
        return {"queued": True, "event_id": n.event_id, "targets": ["qq:only"]}


def event(text: str, mid: str) -> dict:
    return {"id": mid, "content": text, "author": {"user_openid": "U1"}}


async def scenario(tmp_path: Path) -> None:
    disp = FakeDisp()
    ctx = PluginCtx(app=None, cfg=None, db_path=str(tmp_path / "test.db"), disp=disp, hub=None, client=None)
    assert ctx.claim_event({"id": "outside"}, "nope") is False

    seen: dict[str, set[str]] = {}

    async def observe(type_: str, e: dict, claims: frozenset[str]) -> None:
        seen[str(e.get("id"))] = set(claims)

    async def listener(type_: str, e: dict) -> None:
        if e.get("content") == "claimed by listener":
            assert ctx.claim_event(e, "listener") is True

    async def cmd_echo(args: str, e: dict) -> str | None:
        return f"echo:{args}" if args else None

    async def session_handler(session, text: str, e: dict) -> str | None:
        return "会话已处理" if text == "session reply" else None

    ctx.event_listeners.append(listener)
    ctx.command("echo", handler=cmd_echo)

    cd = ChatDownloader(ChatdownloadCfg(enabled=True, data_dir=str(tmp_path / "archive"), target_users=[]))
    ctx.event_settled.extend([cd.on_settled, observe])
    await cd.start()
    try:
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("plain", "M1"))
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("claimed by listener", "M2"))
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("#echo hi", "M3"))
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("#echo", "M4"))
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("#unknown", "M5"))
        ctx.sessions.open("U1", session_handler)
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("session reply", "M6"))
        ctx.sessions.open("U1", session_handler)
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", event("silent session end", "M7"))
        await ctx.dispatch_event("GROUP_AT_MESSAGE_CREATE", event("group", "M8"))
        await cd._queue.join()
    finally:
        await cd.stop()

    lines = (tmp_path / "archive" / "chat.txt").read_text(encoding="utf-8").splitlines()
    assert lines == ["plain", "#unknown"], lines
    saved = [json.loads(line)["id"] for line in
             (tmp_path / "archive" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert saved == ["M1", "M5"], saved
    assert (cd.received, cd.archived, cd.skipped) == (7, 2, 5)
    assert len(disp.sent) == 2  # #echo hi、会话回复；#echo 空参数不回复
    assert seen["M1"] == set()
    assert seen["M2"] == {"listener"}
    assert seen["M3"] == {"command:echo", "reply"}
    assert seen["M4"] == {"command:echo"}
    assert seen["M5"] == set()
    assert seen["M6"] == {"session", "reply"}
    assert seen["M7"] == {"session"}

    # 关闭筛选：已被指令处理的原文也要归档
    ctx2 = PluginCtx(app=None, cfg=None, db_path=str(tmp_path / "test2.db"), disp=FakeDisp(), hub=None, client=None)
    ctx2.command("echo", handler=cmd_echo)
    cd2 = ChatDownloader(ChatdownloadCfg(
        enabled=True, data_dir=str(tmp_path / "archive-all"), target_users=[], skip_handled=False))
    ctx2.event_settled.append(cd2.on_settled)
    await cd2.start()
    try:
        await ctx2.dispatch_event("C2C_MESSAGE_CREATE", event("#echo keep me", "M9"))
        await cd2._queue.join()
    finally:
        await cd2.stop()
    lines2 = (tmp_path / "archive-all" / "chat.txt").read_text(encoding="utf-8").splitlines()
    assert lines2 == ["#echo keep me"], lines2
    assert (cd2.received, cd2.archived, cd2.skipped) == (1, 1, 0)


class DummyClient:
    """附件下载客户端替身：本测试没有附件，只为避开 httpx 代理探测的开销。"""

    async def aclose(self) -> None:
        pass


def test_chatdownload_only_saves_unhandled(tmp_path: Path, monkeypatch) -> None:
    async def fake_client():
        return DummyClient()

    monkeypatch.setattr("noti_gateway.plugins.chatdownload._new_dl_client", fake_client)
    asyncio.run(scenario(tmp_path))
