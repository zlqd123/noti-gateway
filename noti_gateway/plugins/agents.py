"""Agent 通知处理插件（agents）：ZCode/OpenCode/DSH/WorkBuddy 等来源的通知中间件。

挂在 Dispatcher.submit 入队前（框架级通知中间件链），按 source 做确定性处理：

- **静默时段**：quiet_hours（如 "23:00-07:30"，支持跨午夜）内的 quiet_levels 通知
  直接丢弃（账本仍记 SSE dropped 事件），防半夜被 agent 刷屏；
- **per-source 模板**：templates.<source> 用网关的 {{ var }} 模板改写标题/正文，
  不同 agent 有不同呈现风格；未配置的 source 原样通过；
- **MD 卡片**：md_card 开启后，为 md_card_sources（缺省同 sources）的通知自动把
  title/body/fields 组装成 QQ markdown 卡片（msg_type=2）；显式富消息原样通过，
  仅 DSH 固定前缀的 raw_qq 终态回执改为两行；普通卡片无权限时由 targets 降级纯文本；
- **来源统计**：/_stats 的 agents 段暴露每来源 seen/sent/quiet_dropped 计数。

丢弃语义：middleware 返回 None -> Dispatcher 计入 dropped 计数并广播 SSE
``dropped`` 事件（/stream 订阅 &types=dropped 可见），HTTP 提交方收到
{"queued": false, "dropped": true}。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any

from ..models import Notification
from . import PluginMeta
from ._cron import TZ_CN
from ._cards import card_session_title
from ._question_cards import format_question_card
from ..targets import render

log = logging.getLogger("noti.agents")

META = PluginMeta(name="agents", desc="Agent 通知静默时段 / per-source 模板 / MD 卡片 / 来源统计",
                  version="1.1.0")

# QQ markdown 码点上限（契约同 dsh qq-gw 的 QQ_MARKDOWN_MAX_CODEPOINTS）
MD_CARD_MAX_CODEPOINTS = 3000

_LEVEL_ICON = {"debug": "🔍", "info": "✅", "warn": "⚠️", "error": "❌"}


def _old_md_card(n: Notification) -> str:
    """保留 OpenCode / 其他来源的原有卡片格式。"""
    icon = _LEVEL_ICON.get(n.level, "🔔")
    lines = [f"**{icon} {n.title}**"]
    if n.body:
        lines.append("")
        lines.append(n.body)
    if n.fields:
        lines.append("")
        for k, v in n.fields.items():
            v = str(v)
            lines.append(f"> {k}：{v[:120]}{'…' if len(v) > 120 else ''}")
    lines.append("")
    lines.append(f"*{n.source} · {time.strftime('%m-%d %H:%M', time.localtime(n.ts))}*")
    text = "\n".join(lines)
    if len(text) > MD_CARD_MAX_CODEPOINTS:  # len(str) 即码点数
        text = text[: MD_CARD_MAX_CODEPOINTS - 1] + "…"
    return text


# 仅显示层识别大小写；来源白名单、模板、去重和路由继续使用原始 source。
_FORMAL_PLATFORMS = {"zcode": ("🆉", "ZCode"), "workbuddy": ("🟩", "WorkBuddy"),
                     "dsh": ("🐋", "DSH")}
_FAILURE_STATUS = {"失败", "任务失败", "执行失败", "运行失败", "构建失败", "错误", "出错",
                   "error", "failed", "failure", "session.error", "task.failed", "task.error",
                   "turn.failed", "turn.error", "response.failed"}
_PENDING_STATUS = {"权限请求", "请求权限", "需要授权", "等待授权", "等待确认", "需要确认",
                   "等待审批", "需要审批", "提问", "问题", "permission", "question", "approval",
                   "permission.asked", "permission.request", "question.asked", "approval.required",
                   "approval.request", "waiting", "waiting_confirmation", "waiting.confirmation",
                   "waiting_confirm", "waiting_for_confirmation", "waiting_for_approval",
                   "awaiting_approval", "pending_approval", "pending_confirmation", "input_required"}
_SUCCESS_STATUS = {"完成", "已完成", "任务完成", "任务已完成", "执行完成", "成功", "任务成功",
                   "done", "complete", "completed", "success"}
_TITLE_STATUS = re.compile(
    r"^(?:\[|【)?(" + "|".join(re.escape(s) for s in sorted(
        _FAILURE_STATUS | _PENDING_STATUS | _SUCCESS_STATUS, key=len, reverse=True))
    + r")(?:\]|】|(?=$|[\s:：|｜·—–-]))[\s:：|｜·—–-]*", re.I)
_LEGACY_TIME = re.compile(
    r"^(?:\[|【)?(?:\d{4}[-/])?\d{2}[-/]\d{2}[ T]\d{2}:\d{2}(?::\d{2})?"
    r"(?:\]|】|(?=$|[\s|｜·—–-]))[\s|｜·—–-]*")
_TITLE_ICON = re.compile(r"^(✅|❓|❔|❌|⚠️?|🆉|🐋|🐳|⚫|🟩|🟦|🔵|🟢|🔔|🛠️?|🤖|🎉|⏳)\s*")


def _formal_title(title: str, display: str) -> tuple[str, set[str]]:
    """只剥离已知的前置包装；换行压成单行，不从正文猜任务或状态。"""
    text = " ".join(title.splitlines()).strip()
    original = text
    statuses: set[str] = set()
    platform = re.compile(r"^(?:\[|【)?" + re.escape(display)
                          + r"(?:\]|】|(?=$|[\s:：|｜·—–-]))[\s:：|｜·—–-]*", re.I)
    while text:
        before = text
        text = re.sub(r"^#{1,6}\s+", "", text).strip()
        for marker in ("**", "__", "`"):
            if text.startswith(marker) and text.endswith(marker) and len(text) > 2 * len(marker):
                text = text[len(marker):-len(marker)].strip()
        icon = _TITLE_ICON.match(text)
        if icon:
            if icon[1] == "❌":
                statuses.add("failed")
            elif icon[1] in {"❓", "❔", "⚠", "⚠️", "⏳"}:
                statuses.add("waiting")
            text = text[icon.end():].strip()
        text = platform.sub("", text, count=1).strip()
        text = _LEGACY_TIME.sub("", text, count=1).strip()
        status = _TITLE_STATUS.match(text)
        if status:
            statuses.add(status[1].casefold())
            # 只有状态而没有任务时保留文字，避免凭空改写成另一个任务。
            if text[status.end():].strip():
                text = text[status.end():].strip()
        if text == before:
            break
    return text or original or display, statuses


def _plain_md(text: str) -> str:
    """转义显示内容，保留原文字符而不让摘要意外生成标题/加粗/列表。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", text)
    text = re.sub(r"(?m)^([ \t]*)([-+])(?=\s)", r"\1\\\2", text)
    return re.sub(r"(?m)^([ \t]*\d+)([.)])(?=\s)", r"\1\\\2", text)


def _approval_result_card(n: Notification, text: str) -> str | None:
    """仅识别明确的终态回执前缀；不从请求正文猜测审批决定。"""
    platform = _FORMAL_PLATFORMS.get(n.source.casefold())
    match = re.match(r"^\[(?:审批结果|Approval result)\]\s*(.+)$", text.strip(), re.I | re.S)
    if platform is None or match is None:
        return None
    title = " ".join(match[1].split())
    marker = re.match(r"^(✅|❌|⚠️?|⏳|❓|⏰)\s*", title)
    icon = marker[1] if marker else ""
    if marker:
        title = title[marker.end():]
    if icon == "❌" or re.match(r"^(?:已拒绝|拒绝|已取消|rejected\b|denied\b|cancelled\b)", title, re.I):
        status = "❌"
    elif icon == "✅" or re.match(r"^(?:已批准|已允许|已作答|已提交|approved\b|allowed\b|answered\b)", title, re.I):
        status = "✅"
    else:
        status = "❓"
    title = title or "审批已处理"
    session = card_session_title(n)
    if session:
        title = f"{session} · {title}"
    if len(title) > 160:
        title = title[:159] + "…"
    emoji, display = platform
    stamp = datetime.fromtimestamp(n.ts, TZ_CN).strftime("%m-%d %H:%M")
    return f"# {emoji} {display} {status} {stamp}\n\n# {_plain_md(title)}"


_DSH_AUTO_HEADLINES = {
    "🚀 任务开始", "✅ 任务完成", "❌ 任务出错", "🚫 任务被阻塞", "⏹ 任务已中止",
    "⚠️ 达到 Token 上限", "⏸ 任务异常中断", "🔐 需要你批准", "❌ Agent 执行出错",
    "🚀 Task started", "✅ Task complete", "🚫 Task blocked", "⏹ Task aborted", "⏸ Task interrupted",
}


def _session_heading(n: Notification, title: str) -> tuple[str, str]:
    """提升客户端已明确标记的标题；DSH 仅匹配已知自动推送的双段契约。"""
    explicit = card_session_title(n)
    source, body = n.source.casefold(), n.body
    detected = ""
    if source == "workbuddy":
        match = re.fullmatch(r"🗂️?\s+(.+)", n.title.strip())
        if match:
            detected = match[1].strip()
    first, separator, rest = body.replace("\r\n", "\n").partition("\n")
    if source == "zcode" and first.startswith("📌 "):
        detected, body = first[2:].strip(), rest.lstrip("\n")
    elif source == "dsh" and n.title.strip() in _DSH_AUTO_HEADLINES:
        paragraph, gap, remaining = body.replace("\r\n", "\n").partition("\n\n")
        if gap and remaining.strip() and "\n" not in paragraph and 0 < len(paragraph.strip()) <= 240:
            detected, body = paragraph.strip(), remaining
    return explicit or detected or title, body


def _md_card(n: Notification) -> str:
    """已知平台生成正式卡片；其他来源完整保留原有格式。"""
    platform = _FORMAL_PLATFORMS.get(n.source.casefold())
    if platform is None:
        return _old_md_card(n)
    emoji, display = platform
    title, statuses = _formal_title(n.title, display)
    result_card = _approval_result_card(n, title)
    if result_card is not None:
        return result_card
    for key in ("status", "event", "event_type", "type", "kind"):
        value = n.meta.get(key)
        if isinstance(value, str):
            statuses.add(value.strip().casefold())
    if n.level == "error" or statuses & _FAILURE_STATUS:
        status = "❌"
    elif statuses & _PENDING_STATUS or n.level in {"warn", "debug"}:
        status = "❓"
    else:
        status = "✅"
    stamp = datetime.fromtimestamp(n.ts, TZ_CN).strftime("%m-%d %H:%M")
    title, body = _session_heading(n, title)
    summary = _plain_md(body)
    if n.fields:
        fields = "\n".join(_plain_md(f"{k}：{v}") for k, v in n.fields.items())
        summary += ("\n\n" if summary else "") + fields
    heading = "" if title.strip("[]【】") in {"任务完成", "任务已完成"} else f"\n\n# {_plain_md(title)}"
    text = f"# {emoji} {display} {status} {stamp}{heading}\n\n{summary}"
    if len(text) > MD_CARD_MAX_CODEPOINTS:
        text = text[: MD_CARD_MAX_CODEPOINTS - 1] + "…"
    return text


def _parse_hm(s: str) -> int | None:
    parts = s.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    h, m = int(parts[0]), int(parts[1])
    return h * 60 + m if 0 <= h <= 23 and 0 <= m <= 59 else None


class AgentProcessor:
    def __init__(self, cfg: Any, hub: Any = None) -> None:
        self.cfg = cfg
        self.hub = hub
        self.stats: dict[str, dict[str, int]] = {}
        q = self._parse_range(cfg.quiet_hours)
        if cfg.quiet_hours and q is None:
            raise SystemExit(f"agents.quiet_hours 格式非法: {cfg.quiet_hours!r}（应为 HH:MM-HH:MM）")
        self._quiet = q
        # MD 卡片：来源清单缺省同 sources
        self._card_sources = set(cfg.md_card_sources or cfg.sources)

    @staticmethod
    def _parse_range(s: str) -> tuple[int, int] | None:
        if not s or "-" not in s:
            return None
        a, b = s.split("-", 1)
        start, end = _parse_hm(a), _parse_hm(b)
        return (start, end) if start is not None and end is not None else None

    def _in_quiet(self) -> bool:
        if self._quiet is None:
            return False
        start, end = self._quiet
        m = datetime.now(TZ_CN).hour * 60 + datetime.now(TZ_CN).minute
        return (start <= m < end) if start <= end else (m >= start or m < end)

    def _stat(self, source: str, key: str) -> None:
        row = self.stats.setdefault(source, {"seen": 0, "sent": 0, "quiet_dropped": 0})
        row[key] += 1

    async def process(self, n: Notification) -> Notification | None:
        if n.source not in self.cfg.sources:
            return n
        self._stat(n.source, "seen")

        if n.level in self.cfg.quiet_levels and self._in_quiet():
            self._stat(n.source, "quiet_dropped")
            log.info("agents: %s 的 %s 通知在静默时段被过滤（%s）", n.source, n.level, n.title)
            if self.hub is not None:
                try:
                    self.hub.publish("dropped", {"source": n.source, "level": n.level,
                                                 "title": n.title, "reason": "quiet_hours"})
                except Exception:
                    pass
            return None

        tpl = (self.cfg.templates or {}).get(n.source)
        if tpl:
            text = render(tpl, n, default="")
            lines = text.splitlines()
            if lines and lines[0].strip():
                n.title = lines[0].strip()
                n.body = "\n".join(lines[1:]).strip()

        # 已选 Q3 提问布局：只重排展示，按钮动作和权限由原载荷保留。
        if (self.cfg.md_card and n.source in self._card_sources
                and n.source.casefold() in _FORMAL_PLATFORMS):
            format_question_card(n, *_FORMAL_PLATFORMS[n.source.casefold()])

        # DSH 的终态回执使用 raw_qq 文本；只格式化固定前缀，不触碰请求与回调。
        if (self.cfg.md_card and n.source in self._card_sources and n.source.casefold() == "dsh"
                and n.raw_qq and n.raw_qq.get("msg_type") == 0
                and isinstance(n.raw_qq.get("content"), str)
                and not any((n.markdown, n.keyboard, n.ark, n.image, n.file, n.video, n.audio,
                             n.raw_qq.get("keyboard"), n.raw_qq.get("markdown"), n.raw_qq.get("ark")))):
            result_card = _approval_result_card(n, n.raw_qq["content"])
            if result_card is not None:
                raw = dict(n.raw_qq)
                raw.pop("content")
                raw.update(msg_type=2, markdown={"content": result_card})
                n.raw_qq = raw

        # 其他显式 markdown/keyboard/ark/raw_qq 与富媒体仍按原载荷发送。
        if (self.cfg.md_card and n.source in self._card_sources
                and not (n.keyboard and n.source.casefold() in _FORMAL_PLATFORMS)
                and not any((n.markdown, n.ark, n.raw_qq, n.image, n.file, n.video, n.audio))):
            n.markdown = {"content": _md_card(n)}

        self._stat(n.source, "sent")
        return n

    def info(self) -> dict:
        return {
            "sources": list(self.cfg.sources),
            "quiet_hours": self.cfg.quiet_hours or "无",
            "stats": self.stats,
        }


def setup(ctx: Any) -> None:
    """注册 agents：通知中间件 + /_stats 观测段。"""
    cfg = ctx.cfg.agents
    if not cfg.enabled:
        log.info("agents 插件未启用（agents.enabled=false）")
        return
    proc = AgentProcessor(cfg, hub=ctx.hub)
    ctx.notification_middleware.append(proc.process)
    ctx.stats_providers["agents"] = proc.info
