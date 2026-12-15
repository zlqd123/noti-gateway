"""Approved reminder/whale-AI cards: synthetic stores and captured queue only."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from noti_gateway.plugins import PluginCtx
from noti_gateway.plugins._cards import CardReply, ai_text_card, two_heading_card
from noti_gateway.plugins.ai import AiPlugin
from noti_gateway.plugins.reminders import ReminderStore, RemindersPlugin


class Capture:
    def __init__(self, fail_at=None):
        self.items = []
        self.options = []
        self.fail_at = fail_at

    async def submit(self, n, **kwargs):
        self.items.append(n)
        self.options.append(kwargs)
        return {"queued": len(self.items) != self.fail_at, "targets": ["synthetic:owner"]}


def make_ai(disp):
    plugin = object.__new__(AiPlugin)
    plugin.ctx = SimpleNamespace(disp=disp)
    return plugin


def test_header_time_is_fixed_china_time():
    assert two_heading_card("🐳", "AI", "✅", "问题", "回答", ts=0) == (
        "# 🐳 AI ✅ 01-01 08:00\n\n# 问题\n\n回答")


@pytest.mark.parametrize("text,status,title", [
    ("已切换会话", "✅", "AI 会话"),
    ("⏳ 还在思考…", "❓", "正在思考"),
    ("❌ 请求未完成", "❌", "本次操作未完成"),
])
def test_ai_status_card(text, status, title):
    content = ai_text_card(text, ts=0)
    assert content.startswith(f"# 🐳 AI {status} 01-01 08:00\n\n# {title}\n\n")
    assert content.endswith(text)
    assert "🟦" not in content


def test_title_newlines_cannot_add_headings():
    content = two_heading_card("🐳", "AI", "✅", "问题\n# 新标题", "回答", ts=0)
    assert content.splitlines()[2] == "# 问题 \\# 新标题"
    assert len([line for line in content.splitlines() if line.startswith("# ")]) == 2


def test_answer_keeps_body_code_passive_metadata_and_numbering():
    async def run():
        disp = Capture()
        plugin = make_ai(disp)
        answer = "说明\n\n```python\nprint('你好')\n```"
        assert await plugin._send_answer([answer], {"id": "synthetic-message"}, 123,
                                          question="读取文件？", session_name="代码助手")
        n = disp.items[0]
        md = n.markdown["content"]
        assert md.startswith("# 🐳 AI ✅ ")
        assert "\n\n# 代码助手\n\n问题：读取文件？\n\n" + answer + "\n\n" in md
        assert md.endswith("会话：代码助手 · 回复 1/1")
        assert n.title == n.body == ""
        assert n.meta["passive"] == {"msg_id": "synthetic-message", "recv_ts": 123}
        assert n.meta["part"] == "1/1"
        assert disp.options == [{"wait": False, "dedup": False}]
    asyncio.run(run())


def test_long_code_preserves_every_line_and_stays_below_fallback_limit():
    async def run():
        disp = Capture()
        answer = "```python\n" + "print('line')\n" * 450 + "```"
        with patch("noti_gateway.plugins.ai.asyncio.sleep", new=AsyncMock()):
            assert await make_ai(disp)._send_answer([answer], {}, 0,
                question="*" * 500, session_name="[" * 200)
        cards = [n.markdown["content"] for n in disp.items]
        assert len(cards) > 1
        assert sum(c.count("print('line')") for c in cards) == 450
        assert all(c.count("```") % 2 == 0 and len(c) <= 1900 for c in cards)
        assert [n.meta["part"] for n in disp.items] == [f"{i+1}/{len(cards)}" for i in range(len(cards))]
    asyncio.run(run())


def test_queue_rejection_stops_following_parts():
    async def run():
        disp = Capture(fail_at=2)
        with patch("noti_gateway.plugins.ai.asyncio.sleep", new=AsyncMock()):
            assert not await make_ai(disp)._send_answer(["字" * 6500], {}, 0)
        assert len(disp.items) == 2
    asyncio.run(run())


def test_ai_error_card_preserves_fallback_text():
    async def run():
        disp = Capture()
        assert await make_ai(disp)._send_text("❌ 请求未完成", {"id": "synthetic"}, 1)
        n = disp.items[0]
        assert n.body == "❌ 请求未完成"
        assert n.markdown["content"].startswith("# 🐳 AI ❌ ")
        assert n.meta["passive"]["msg_id"] == "synthetic"
    asyncio.run(run())


def test_created_reminder_card_reaches_command_reply_without_changing_schedule(tmp_path):
    async def run():
        store = ReminderStore(str(tmp_path / "synthetic.db"))
        try:
            plugin = object.__new__(RemindersPlugin)
            plugin.store = store
            reply = await plugin._create("30分钟后 喝水", {"author": {"user_openid": "synthetic-owner"}})
            assert isinstance(reply, CardReply) and "✅ 已添加 #1" in reply
            assert "取消方式：#取消 1" in reply
            assert reply.markdown["content"].startswith("# ⏰ 提醒 ✅ ")
            assert "\n\n# 提醒已安排\n\n" in reply.markdown["content"]
            assert "事项：喝水" in reply.markdown["content"]
            disp = Capture()
            context = SimpleNamespace(disp=disp, _passive_meta=lambda event: {"msg_id": "synthetic"},
                                      claim_event=lambda *args, **kwargs: None)
            await PluginCtx._send_reply(context, reply, {}, title="提醒")
            n = disp.items[0]
            assert n.body == str(reply) and n.markdown == reply.markdown
            assert n.meta["passive"]["msg_id"] == "synthetic"
            assert disp.options[0] == {"wait": False, "dedup": False}
            rows = store.list_items("active", 10)
            assert len(rows) == 1 and rows[0]["title"] == "喝水"
        finally:
            store.close()
    asyncio.run(run())


def test_due_reminder_retains_rule_late_note_and_real_id(tmp_path):
    async def run():
        store = ReminderStore(str(tmp_path / "synthetic.db"))
        try:
            plugin = object.__new__(RemindersPlugin)
            plugin.store, plugin.hub, plugin.disp = store, None, Capture()
            plugin.cfg = SimpleNamespace(source="reminder")
            await plugin._create("30分钟后 喝水\n先倒一杯温水", {})
            row = store.list_items("active", 10)[0]
            original_due = row["next_at"]
            await plugin._fire(row, 120)
            n = plugin.disp.items[0]
            md = n.markdown["content"]
            assert md.startswith("# ⏰ 提醒 🔔 ") and "\n\n# 喝水\n\n" in md
            assert "先倒一杯温水" in md and "错过补发，原定" in md
            assert "到期时间：" in md and "重复：" in md and "取消方式：\\#取消 1" in md
            assert n.meta["reminder_id"] == row["id"] and n.meta["rule"] == row["human"]
            assert row["next_at"] == original_due and n.title == row["title"]
            assert "⏰ 提醒#1" in n.body
        finally:
            store.close()
    asyncio.run(run())


def test_other_commands_stay_plain_text_but_ai_commands_use_whale():
    async def run():
        disp = Capture()
        context = SimpleNamespace(disp=disp, _passive_meta=lambda event: None,
                                  claim_event=lambda *args, **kwargs: None)
        await PluginCtx._send_reply(context, "普通状态", {}, title="状态")
        await PluginCtx._send_reply(context, "已切换会话", {}, title="ai")
        assert disp.items[0].markdown is None
        assert disp.items[1].markdown["content"].startswith("# 🐳 AI ✅ ")
    asyncio.run(run())
