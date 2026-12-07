"""QQ 正式卡片的显示层：两行标题、常规正文，不涉及调度或模型调用。"""
from __future__ import annotations

import re
import time
from datetime import datetime

from ._cron import TZ_CN

# 为两行标题、会话名与分段标识留出空间，完整 AI 卡仍低于 1900 字。
AI_CARD_BODY_LIMIT = 1500


def card_plain_text(text: str) -> str:
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", text)


def card_line(text: str, limit: int = 72) -> str:
    """标题与短元数据限为一行；转义 Markdown，避免内容改变标题层级。"""
    text = " ".join(str(text).split())
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", text)


def card_body(text: str) -> str:
    """正文保持普通字号；代码块内的 # 与原始缩进保持不动。"""
    lines = str(text).splitlines(keepends=True)
    result = []
    fence = None
    container = r"[ ]{0,3}(?:>[ \t]?[ ]{0,3})*"
    prefix = container + r"(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)?"
    for line in lines:
        match = re.match(r"^" + prefix + r"(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
        if fence is not None:
            result.append(line)
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                fence = None
            continue
        if match:
            fence = (match[1][0], len(match[1]))
            result.append(line)
            continue
        # ATX 标题可嵌在引用或列表中，但四空格缩进仍作为代码原样保留。
        heading = re.match(r"^(" + container + r"(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)?)(#{1,6})(?:[ \t]+(.*)|[ \t]*)$", line.rstrip("\r\n"))
        if heading:
            ending = line[len(line.rstrip("\r\n")):]
            value = re.sub(r"[ \t]+#+[ \t]*$", "", heading[3] or "")
            line = heading[1] + value + ending
        elif result and result[-1].strip() and re.fullmatch(container + r"(?:=+|-+)[ \t]*", line.rstrip("\r\n")):
            previous = lines[len(result) - 1].rstrip("\r\n")
            view = re.sub(r"^" + prefix, "", previous)
            block = re.match(r"(?:#{1,6}(?:[ \t]+|$)|`{3,}|~{3,}|(?:=+|-+)[ \t]*$)", view)
            if view.strip() and not previous.startswith(("    ", "\t")) and not block:
                # 仅去掉真实 Setext 字号语法；代码块后的普通分隔线保留。
                line = "\n" if line.endswith("\n") else ""
        result.append(line)
    return "".join(result)


def card_session_title(n: object) -> str:
    """只取明确上报的名称，不用会话 ID 或最近活跃会话猜标题。"""
    for mapping in (getattr(n, "fields", None), getattr(n, "meta", None)):
        if isinstance(mapping, dict):
            for key in ("session_title", "sessionTitle", "session_name", "sessionName"):
                value = mapping.get(key)
                if isinstance(value, str) and value.strip():
                    return " ".join(value.split())
    return ""


def two_heading_card(icon: str, channel: str, status: str, title: str, body: str,
                     *, ts: float | None = None, limit: int = 3000) -> str:
    stamp = datetime.fromtimestamp(time.time() if ts is None else ts, TZ_CN).strftime("%m-%d %H:%M")
    text = f"# {icon} {channel} {status} {stamp}\n\n# {card_line(title)}\n\n{card_body(body)}"
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


class CardReply(str):
    """仍兼容原文本指令协议，并为发送侧携带明确的 Markdown 呈现。"""
    markdown: dict[str, str]

    def __new__(cls, text: str, markdown: str):
        instance = super().__new__(cls, text)
        instance.markdown = {"content": markdown}
        return instance


def ai_text_card(text: str, *, ts: float | None = None) -> str:
    value = text.lstrip()
    if value.startswith("❌"):
        status, title = "❌", "本次操作未完成"
    elif value.startswith("⏳"):
        status, title = "❓", "正在思考"
    elif value.startswith(("⚠", "❓")):
        status, title = "❓", "需要确认"
    else:
        status, title = "✅", "AI 会话"
    return two_heading_card("🐳", "AI", status, title, text, ts=ts)
