"""Exact client question-card presentation; callbacks and delivery fields stay opaque."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import re
from typing import Any

from ._cards import card_body, card_line, card_session_title
from ._cron import TZ_CN

_SOURCES = {"dsh", "zcode", "workbuddy"}
_ZCODE_HEADER = re.compile(r"^❓ \*\*Zcode 提问（选择题 \d+/\d+）\*\*(?:  🕐 \d{2}:\d{2}:\d{2})?$")
_ZCODE_QUESTION = re.compile(r"^\*\*【Q\d+·(?:单选|多选)】\*\*(.+)$")
_OPTION = re.compile(r"^\*\*(\d+)\.\*\*\s*(.+)$", re.MULTILINE)
_CLOCK = re.compile(r"^🕐 \d{2}:\d{2}:\d{2}$")
_PENCIL = re.compile(r"^(?:✍\ufe0f?\s*)+")


def _question(content: str, source: str) -> tuple[str, str] | None:
    lines = content.splitlines()
    if not lines:
        return None
    first, rest = lines[0], lines[1:]
    if source == "dsh":
        prefix = next((p for p in ("提问：", "Question: ") if first.startswith(p)), None)
        if prefix is None:
            return None
        title = first[len(prefix):].strip()
    elif source == "zcode":
        if not _ZCODE_HEADER.fullmatch(first):
            return None
        match = next((_ZCODE_QUESTION.fullmatch(line) for line in rest if line.strip()), None)
        if match is None:
            return None
        title = match.group(1).strip()
    else:
        header = "❓ **WorkBuddy 提问**"
        if first != header and not first.startswith(header + " · 🗂 "):
            return None
        # The clock belongs to the old card heading, not the question body.
        if rest and _CLOCK.fullmatch(rest[0]):
            rest = rest[1:]
        title = next((line.strip() for line in rest if line.strip()), "")
        if first.startswith(header + " · 🗂 "):
            title = first[len(header + " · 🗂 "):].strip() or title
    return (title, "\n".join(rest).strip()) if title else None


def _short(text: str, limit: int = 15) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _custom(button: dict[str, Any]) -> bool:
    render = button["render_data"]
    label = _PENCIL.sub("", str(render.get("label", ""))).strip()
    action = button["action"]
    data = str(action.get("data", ""))
    return (button.get("id") == "q_custom"
            or label in {"自定义回答", "Custom answer"}
            or (action.get("type") == 2 and (data == "reply:" or data.startswith("回答: Q"))))


def _pen(text: str) -> str:
    return _short("✍️ " + _PENCIL.sub("", text).strip())


def _keyboard(keyboard: dict[str, Any], body: str, source: str) -> dict[str, Any] | None:
    content = keyboard.get("content")
    rows = content.get("rows") if isinstance(content, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    buttons = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("buttons"), list):
            return None
        for button in row["buttons"]:
            if (not isinstance(button, dict) or not isinstance(button.get("render_data"), dict)
                    or not isinstance(button.get("action"), dict)):
                return None
            buttons.append(deepcopy(button))
    if not buttons:
        return None
    options = {int(number): label.strip() for number, label in _OPTION.findall(body)}
    main, custom = [], []
    for button in buttons:
        render = button["render_data"]
        if _custom(button):
            old_label = str(render.get("label", "自定义回答"))
            render["label"] = _pen(old_label)
            render["visited_label"] = _pen(str(render.get("visited_label", old_label)))
            custom.append(button)
        else:
            label = str(render.get("label", ""))
            if source == "dsh" and label.isascii() and label.isdecimal() and int(label) in options:
                render["label"] = _short(options[int(label)])
                if str(render.get("visited_label", "")) == label:
                    render["visited_label"] = render["label"]
            main.append(button)
    # Two main buttons per row normally. If that would exceed QQ's five-row
    # keyboard, increase main-row width (at most five) without losing a button.
    custom_rows = (len(custom) + 4) // 5
    available = 5 - custom_rows
    if available < (1 if main else 0):
        return None
    width = max(2, (len(main) + available - 1) // available) if main else 2
    if width > 5:
        return None  # No legal five-row packing: keep the original card intact.
    new_rows = [{"buttons": main[i:i + width]} for i in range(0, len(main), width)]
    new_rows.extend({"buttons": custom[i:i + 5]} for i in range(0, len(custom), 5))
    result = deepcopy(keyboard)
    result["content"]["rows"] = new_rows
    return result


def format_question_card(n: Any, emoji: str, display: str) -> bool:
    """Replace only an explicitly known question's Markdown/button presentation.

    Return True when formatted; False leaves every field untouched. Both raw_qq
    and top-level markdown/keyboard paths are supported. Existing caller-owned
    dictionaries are never mutated, including nested actions and passive fields.
    """
    source = str(n.source).casefold()
    if source not in _SOURCES:
        return False
    raw = getattr(n, "raw_qq", None)
    if raw is not None:
        if not isinstance(raw, dict) or raw.get("msg_type") != 2:
            return False
        markdown, keyboard = raw.get("markdown"), raw.get("keyboard")
    else:
        markdown, keyboard = getattr(n, "markdown", None), getattr(n, "keyboard", None)
    if (not isinstance(markdown, dict) or not isinstance(markdown.get("content"), str)
            or not isinstance(keyboard, dict)):
        return False
    parsed = _question(markdown["content"], source)
    if parsed is None:
        return False
    title, body = parsed
    arranged = _keyboard(keyboard, body, source)
    if arranged is None:
        return False
    try:
        stamp = datetime.fromtimestamp(n.ts, TZ_CN).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    session = card_session_title(n)
    if session and session != title:
        body = card_line(title, limit=100) + "\n\n" + body
        title = session
    rendered = f"# {emoji} {display} ❓ {stamp}\n\n# {card_line(title, limit=100)}\n\n{card_body(body)}"
    if len(rendered) > 3000:
        return False  # Preserve all actual question text rather than truncating it.
    new_markdown = deepcopy(markdown)
    new_markdown["content"] = rendered
    if raw is not None:
        result = deepcopy(raw)
        result["markdown"], result["keyboard"] = new_markdown, arranged
        n.raw_qq = result
    else:
        n.markdown, n.keyboard = new_markdown, arranged
    return True
