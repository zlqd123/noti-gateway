"""Gateway-only formal agent cards; all delivery tests use MockTransport."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import AgentsCfg, QQCfg, TargetCfg  # noqa: E402
from noti_gateway.models import Notification  # noqa: E402
from noti_gateway.plugins import agents as A  # noqa: E402
from noti_gateway import targets as T  # noqa: E402


def process(n: Notification, cfg: AgentsCfg | None = None) -> Notification | None:
    if cfg is None:
        cfg = AgentsCfg(sources=[n.source], md_card=True)
    return asyncio.run(A.AgentProcessor(cfg).process(n))


def card(**kwargs) -> str:
    return A._md_card(Notification(source="zcode", title="修复重试逻辑", body="结果摘要", ts=0,
                                   **kwargs))


@pytest.mark.parametrize("source,emoji,display", [
    ("zcode", "🆉", "ZCode"), ("ZcOdE", "🆉", "ZCode"),
    ("workbuddy", "🟩", "WorkBuddy"), ("WORKBUDDY", "🟩", "WorkBuddy"),
    ("dsh", "🐋", "DSH"), ("DsH", "🐋", "DSH"),
])
def test_exact_platform_mapping_and_layout(source, emoji, display):
    n = Notification(source=source, title="修复重试逻辑", body="结果摘要", ts=0)
    assert A._md_card(n) == f"# {emoji} {display} ✅ 01-01 08:00\n\n# 修复重试逻辑\n\n结果摘要"


def test_timestamp_uses_notification_china_time_not_server_local_time():
    with patch.object(A.time, "localtime", side_effect=AssertionError("server localtime used")):
        assert card().splitlines()[0] == "# 🆉 ZCode ✅ 01-01 08:00"


@pytest.mark.parametrize("level,expected", [
    ("info", "✅"), ("warn", "❓"), ("debug", "❓"), ("error", "❌"),
])
def test_level_status(level, expected):
    assert card(level=level).startswith(f"# 🆉 ZCode {expected} ")


@pytest.mark.parametrize("title,meta,level,expected", [
    ("失败：部署网关", {}, "info", "❌"),
    ("[任务失败] 部署网关", {}, "warn", "❌"),
    ("❌ ZCode 部署网关", {}, "info", "❌"),
    ("部署网关", {"status": "FAILED"}, "info", "❌"),
    ("部署网关", {"event": "session.error"}, "info", "❌"),
    ("部署网关", {"event_type": "task.failed"}, "info", "❌"),
    ("权限请求：部署网关", {}, "info", "❓"),
    ("Question: 部署网关", {}, "info", "❓"),
    ("Approval: 部署网关", {}, "info", "❓"),
    ("等待确认：部署网关", {}, "info", "❓"),
    ("部署网关", {"kind": "permission.asked"}, "info", "❓"),
    ("部署网关", {"type": "question.asked"}, "info", "❓"),
    ("部署网关", {"status": "pending_approval"}, "info", "❓"),
    ("部署网关", {"status": "waiting_for_confirmation"}, "info", "❓"),
    ("等待确认：部署网关", {"status": "failed"}, "info", "❌"),
    ("等待确认：部署网关", {}, "error", "❌"),
])
def test_only_explicit_title_or_known_metadata_controls_status(title, meta, level, expected):
    n = Notification(source="dsh", title=title, meta=meta, level=level, ts=0)
    assert A._md_card(n).startswith(f"# 🐋 DSH {expected} ")


@pytest.mark.parametrize("title,meta", [
    ("修复失败重试逻辑", {}),
    ("失败重试逻辑优化", {}),
    ("部署网关", {"status": "修复失败重试逻辑"}),
    ("部署网关", {"description": "failed", "receipt": {"status": "failed"}}),
])
def test_body_and_arbitrary_failure_words_never_imply_failure(title, meta):
    n = Notification(source="workbuddy", title=title, body="失败 ERROR ❌ 等待确认", meta=meta, ts=0)
    text = A._md_card(n)
    assert text.startswith("# 🟩 WorkBuddy ✅ ")
    assert f"\n\n# {title}\n\n" in text
    assert text.endswith("失败 ERROR ❌ 等待确认")


@pytest.mark.parametrize("title,expected", [
    ("**⚫ ZCode ✅ 12-06 20:01 · 任务完成：修复重试逻辑**", "修复重试逻辑"),
    ("[2026-12-06 20:01:02] [ZCode] [已完成] 修复重试逻辑", "修复重试逻辑"),
    ("# 🆉 ZCode ✅ 12-06 20:01\n\n# 修复重试逻辑", "修复重试逻辑"),
    ("[ZCode] [任务失败]：修复重试逻辑", "修复重试逻辑"),
    ("构建完成", "构建完成"),
    ("修复失败重试逻辑 - 保留后半段：不要截断 | 主任务", "修复失败重试逻辑 - 保留后半段：不要截断 | 主任务"),
])
def test_normalize_known_prefixes_without_lossy_title_parsing(title, expected):
    text = A._md_card(Notification(source="zcode", title=title, body="原摘要", ts=0))
    heading = text.split("\n\n")[1]
    assert heading == "# " + A._plain_md(expected)
    assert text.count("# 🆉 ZCode ") == 1


def test_title_newlines_are_sanitized_and_summary_is_plain_markdown_text():
    title = "部署\r\n# 注入标题\n**原字符**"
    body = "# 摘要标题\n**重点** 与 _原文_ `code`\n> 引用\n- 条目\n1. 编号\n[链接](url)"
    n = Notification(source="dsh", title=title, body=body, fields={"# 分支": "**main**"}, ts=0)
    text = A._md_card(n)
    assert text.split("\n\n")[1] == "# 部署 \\# 注入标题 \\*\\*原字符\\*\\*"
    assert "\\# 摘要标题\n\\*\\*重点\\*\\* 与 \\_原文\\_ \\`code\\`" in text
    assert "\\> 引用\n\\- 条目\n1\\. 编号\n\\[链接\\](url)" in text
    assert text.endswith("\\# 分支：\\*\\*main\\*\\*")
    assert len(re.findall(r"(?m)^# ", text)) == 2
    assert n.title == title and n.body == body


def test_fields_are_normal_text_and_whole_card_retains_3000_codepoint_limit():
    n = Notification(source="zcode", title="任务" * 350, body="摘要", fields={"分支": "main"}, ts=0)
    text = A._md_card(n)
    assert "\n\n# " + n.title + "\n\n摘要\n\n分支：main" in text
    assert "> " not in text and "*zcode" not in text
    n.body = "😀" * 5000
    text = A._md_card(n)
    assert len(text) == A.MD_CARD_MAX_CODEPOINTS == 3000
    assert text.endswith("…") and n.body == "😀" * 5000


@pytest.mark.parametrize("payload", [
    {"markdown": {"content": "# 自带 **markdown**"}},
    {"markdown": {"template_id": "existing", "params": []}},
    {"markdown": {"content": "现有"}, "keyboard": {"id": "K"}},
    {"keyboard": {"content": {"rows": []}}},
    {"ark": {"template_id": 23}},
    {"raw_qq": {"msg_type": 2, "markdown": {"content": "原始卡片"}}},
    {"image": {"url": "https://invalid.example/a.png"}},
    {"file": {"ref": "existing-file"}},
    {"video": {"ref": "existing-video"}},
    {"audio": {"ref": "existing-audio"}},
])
def test_explicit_payloads_including_keyboard_are_unchanged(payload):
    n = Notification(source="zcode", title="原标题", body="原正文", **payload)
    before = copy.deepcopy(n.to_dict())
    assert process(n) is n
    assert n.to_dict() == before


def test_auto_card_changes_no_original_data_dedup_route_or_receipt_metadata():
    n = Notification(source="DSH", title="✅ [DSH] 修复重试逻辑", body="原始 **正文**",
                     fields={"branch": "main"}, route="receipt-route", ts=0,
                     meta={"receipt": {"event_id": "R"}, "passive": {"msg_id": "M"}})
    before = copy.deepcopy(n.to_dict())
    key = n.dedup_key
    assert process(n) is n and n.markdown
    after = n.to_dict()
    after["markdown"] = None
    assert after == before and n.dedup_key == key


def test_source_membership_and_card_source_membership_remain_case_sensitive():
    n = Notification(source="DSH", title="原标题")
    cfg = AgentsCfg(sources=["dsh"], md_card=True, templates={"dsh": "改写"})
    assert process(n, cfg) is n and n.markdown is None and n.title == "原标题"
    cfg = AgentsCfg(sources=["DSH"], md_card=True, md_card_sources=["dsh"])
    assert process(n, cfg) is n and n.markdown is None


def test_unrelated_source_and_disabled_cards_are_unchanged():
    n = Notification(source="ci", title="原标题", body="**原正文**", fields={"k": "v"})
    before = copy.deepcopy(n.to_dict())
    assert process(n, AgentsCfg(sources=["zcode"], md_card=True)) is n
    assert n.to_dict() == before
    assert process(n, AgentsCfg(sources=["ci"], md_card=False)) is n
    assert n.to_dict() == before


@pytest.mark.parametrize("source", ["opencode", "OpenCode", "ci"])
def test_other_sources_keep_exact_legacy_markdown(source):
    n = Notification(source=source, level="warn", title="**原标题**", body="# 原正文",
                     fields={"分支": "main", "长字段": "x" * 300}, ts=0)
    with patch.object(A.time, "strftime", return_value="legacy-time"):
        text = A._md_card(n)
    assert text == ("**⚠️ **原标题****\n\n# 原正文\n\n> 分支：main\n> 长字段："
                    + "x" * 120 + f"…\n\n*{source} · legacy-time*")


def test_per_source_text_templates_still_transform_title_body_before_card():
    cfg = AgentsCfg(sources=["zcode"], md_card=True,
                    templates={"zcode": "[ZCode] ✅ {{ title }}\n前缀 {{ body }}\n分支 {{ branch }}"})
    n = Notification(source="zcode", title="修复失败重试逻辑", body="**原正文**",
                     fields={"branch": "main"}, ts=0)
    process(n, cfg)
    assert n.title == "[ZCode] ✅ 修复失败重试逻辑"
    assert n.body == "前缀 **原正文**\n分支 main"
    assert n.markdown["content"] == ("# 🆉 ZCode ✅ 01-01 08:00\n\n# 修复失败重试逻辑\n\n"
                                     "前缀 \\*\\*原正文\\*\\*\n分支 main\n\nbranch：main")
    plain = Notification(source="zcode", title="标题", body="正文")
    process(plain, AgentsCfg(sources=["zcode"], templates={"zcode": "🛠 {{ title }}\n{{ body }}"}))
    assert (plain.title, plain.body, plain.markdown) == ("🛠 标题", "正文", None)


def test_quiet_hours_stats_and_drop_event_still_precede_templates_and_cards():
    class Hub:
        def __init__(self):
            self.events = []

        def publish(self, kind, payload):
            self.events.append((kind, payload))

    hub = Hub()
    cfg = AgentsCfg(sources=["dsh"], md_card=True, quiet_hours="23:00-07:30",
                    templates={"dsh": "改写"})
    proc = A.AgentProcessor(cfg, hub)
    n = Notification(source="dsh", title="原标题", level="info")
    with patch.object(proc, "_in_quiet", return_value=True):
        assert asyncio.run(proc.process(n)) is None
    assert n.title == "原标题" and n.markdown is None
    assert proc.stats == {"dsh": {"seen": 1, "sent": 0, "quiet_dropped": 1}}
    assert hub.events[0][0] == "dropped" and hub.events[0][1]["title"] == "原标题"


def test_actual_formal_card_fallback_uses_original_notification_and_target_template():
    async def run():
        sent = []

        def handler(request):
            if request.url.path == "/app/getAppAccessToken":
                return httpx.Response(200, json={"access_token": "FAKE", "expires_in": 7200})
            sent.append(json.loads(request.content))
            if len(sent) == 1:
                return httpx.Response(400, json={"message": "markdown not supported"})
            return httpx.Response(200, json={"id": "FALLBACK"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            qq = QQCfg(app_id="A", client_secret="S")
            cfg = TargetCfg(id="qq:test", type="qq", user_openid="fake",
                            template="{{ title }}｜{{ body }}")
            target = T.QQBotTarget(cfg, qq, T.QQTokenCache(qq, client), client)
            n = Notification(source="dsh", title="✅ [DSH] 修复失败重试逻辑", body="# 原正文", ts=0)
            await A.AgentProcessor(AgentsCfg(sources=["dsh"], md_card=True)).process(n)
            result = await target.send(n)
            assert result.ok
            assert sent[0]["msg_type"] == 2
            assert sent[0]["markdown"]["content"].startswith("# 🐋 DSH ✅ ")
            assert sent[1]["msg_type"] == 0
            assert sent[1]["content"] == "✅ [DSH] 修复失败重试逻辑｜# 原正文"
            assert n.title == "✅ [DSH] 修复失败重试逻辑" and n.body == "# 原正文"

    asyncio.run(run())
