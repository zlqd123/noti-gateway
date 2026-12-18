"""卡片与分类：把任意 Notification 归一化成 App 可渲染的 card v1。

设计约束：
- 卡片是「展示层超集」：QQ 的 markdown/keyboard/ark 仍原样保留在 Notification 里，
  卡片只是给它一个统一形状，App 与 QQ 各自取所需；
- 归一化必须是幂等的：同一个 Notification 重复 enrich 不改变结果；
- 所有字段有长度上限，App 端仍会二次校验，不假设服务端一定合规。
"""

from __future__ import annotations

import json
from typing import Any

from .models import Notification

CARD_VERSION = 1
MAX_CARD_BYTES = 64 * 1024
MAX_MD_CHARS = 32_000
MAX_ACTIONS = 20
MAX_FIELDS = 12
MAX_MEDIA = 10

CARD_TYPES = {"notice", "markdown", "question", "progress", "media", "qq"}
ACTION_KINDS = {"open_url", "reply", "http", "qq_callback", "ack"}
ACTION_STYLES = {"default", "primary", "danger"}

# 来源 -> 分类的默认映射；config.yaml 的 devices.categories 可覆盖/扩展
DEFAULT_CATEGORY_MAP: dict[str, str] = {
    "dsh": "agent",
    "zcode": "agent",
    "opencode": "agent",
    "workbuddy": "agent",
    "qq": "qq",
    "qqws": "qq",
    "remind": "reminder",
    "reminders": "reminder",
    "watchdog": "alarm",
    "ci": "ci",
    "git": "ci",
}

# 分类目录：分类的定义、展示名与顺序都由网关卡拥有，App 连接后拉取，
# 不再各自维护一份硬编码映射。
CATEGORIES: list[dict[str, Any]] = [
    {"id": "agent", "label": "Agent", "order": 10},
    {"id": "qq", "label": "QQ", "order": 20},
    {"id": "ci", "label": "CI", "order": 30},
    {"id": "alarm", "label": "告警", "order": 40},
    {"id": "reminder", "label": "提醒", "order": 50},
    {"id": "system", "label": "系统", "order": 60},
    {"id": "other", "label": "其他", "order": 999},
]


def category_catalog(mapping: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """完整分类目录：基类 + agent 子类（按来源展开），按 order 排序。

    子类的 id 与 [derive_category] 产生的值一致（``agent/dsh``），
    App 直接用 id 过滤、用 label 展示。
    """
    table = {**DEFAULT_CATEGORY_MAP, **(mapping or {})}
    items = [dict(item) for item in CATEGORIES]
    subs = sorted({src for src, cat in table.items() if cat == "agent"})
    for index, src in enumerate(subs):
        items.append({
            "id": f"agent/{clean_category(src)}",
            "label": f"Agent · {src}",
            "order": 10 + index,
            "parent": "agent",
        })
    return sorted(items, key=lambda item: (int(item["order"]), str(item["id"])))


def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
    return value[:limit]


def clean_category(value: Any) -> str:
    """分类名只保留 [a-z0-9/_-]，最长 32；非法/为空归到 other。'/' 表示层级。"""
    raw = _text(value, 64).strip().lower()
    out = "".join(c for c in raw if c.isascii() and (c.isalnum() or c in "-_/"))
    return out.strip("/")[:32] or "other"


def category_matches(category: str, allowed: Any) -> bool:
    """过滤匹配：空列表 = 全放行；精确匹配；``agent/*`` 匹配前缀。"""
    if not allowed:
        return True
    for item in allowed:
        text = str(item)
        if text == category:
            return True
        if text.endswith("/*") and category.startswith(text[:-1]):
            return True
    return False


def derive_category(source: str, explicit: str = "", mapping: dict[str, str] | None = None) -> str:
    """显式 category 优先；否则按来源精确匹配，再按 ``ci:build`` 这样的前缀匹配。

    agent 类再按工具细化成 ``agent/dsh``、``agent/zcode``……，过滤时可用 ``agent/*``
    一次覆盖所有 agent。
    """
    if explicit:
        base = clean_category(explicit)
    else:
        table = {**DEFAULT_CATEGORY_MAP, **(mapping or {})}
        src = (source or "").strip()
        if src in table:
            base = clean_category(table[src])
        else:
            head = src.split(":", 1)[0].split("/", 1)[0]
            base = clean_category(table.get(head, "other"))
    if base == "agent" and source:
        tool = clean_category(source.split(":", 1)[0].split("/", 1)[0])
        return f"agent/{tool}"[:32]
    return base


def _qq_style(style: Any) -> str:
    try:
        v = int(style)
    except (TypeError, ValueError):
        return "default"
    return {1: "primary", 2: "danger"}.get(v, "default")


def qq_actions(keyboard: dict[str, Any] | None) -> list[dict[str, Any]]:
    """把 QQ 按钮键盘转成统一动作；真正的回调仍由 QQ 交互链路执行。"""
    out: list[dict[str, Any]] = []
    rows = (((keyboard or {}).get("content") or {}).get("rows") or []) if isinstance(keyboard, dict) else []
    for row in rows:
        for btn in (row or {}).get("buttons") or []:
            if not isinstance(btn, dict) or len(out) >= MAX_ACTIONS:
                continue
            render = btn.get("render_data") or {}
            action = btn.get("action") or {}
            out.append({
                "id": _text(btn.get("id") or action.get("data") or f"qq{len(out)}", 64) or f"qq{len(out)}",
                "label": _text(render.get("label") or btn.get("id") or "按钮", 40) or "按钮",
                "style": _qq_style(render.get("style")),
                "kind": "qq_callback",
                "confirm": False,
                "payload": {
                    "type": action.get("type"),
                    "data": _text(action.get("data"), 512),
                    "permission": action.get("permission"),
                    "enter": action.get("enter"),
                },
            })
    return out


def _markdown_text(markdown: Any) -> str:
    if isinstance(markdown, str):
        return markdown
    if isinstance(markdown, dict):
        return _text(markdown.get("content"), MAX_MD_CHARS)
    return ""


def _field_list(fields: Any) -> list[dict[str, str]]:
    if isinstance(fields, dict):
        items = fields.items()
    elif isinstance(fields, list):
        items = (
            ((f or {}).get("label"), (f or {}).get("value"))
            for f in fields if isinstance(f, dict)
        )
    else:
        return []
    out = []
    for k, v in items:
        if len(out) >= MAX_FIELDS:
            break
        out.append({"label": _text(k, 40), "value": _text(v, 400)})
    return out


def _normalize_action(a: Any, index: int) -> dict[str, Any] | None:
    if not isinstance(a, dict):
        return None
    kind = _text(a.get("kind"), 16).lower()
    if kind not in ACTION_KINDS:
        kind = "open_url" if _text(a.get("url"), 8).startswith(("http://", "https://")) else "reply"
    style = _text(a.get("style"), 16).lower()
    payload = a.get("payload")
    return {
        "id": _text(a.get("id"), 64) or f"a{index}",
        "label": _text(a.get("label"), 40) or "操作",
        "style": style if style in ACTION_STYLES else "default",
        "kind": kind,
        "confirm": bool(a.get("confirm", False)),
        "payload": payload if isinstance(payload, dict) else {},
        "url": _text(a.get("url"), 1024),
    }


def normalize_card(card: Any) -> dict[str, Any]:
    """裁剪到 card v1 的合法形状；未知类型降级为 markdown + fallback_text。"""
    c = card if isinstance(card, dict) else {}
    typ = _text(c.get("type"), 16).lower()
    if typ not in CARD_TYPES:
        typ = "markdown"
    out: dict[str, Any] = {
        "v": CARD_VERSION,
        "type": typ,
        "title": _text(c.get("title"), 200),
        "md": _text(c.get("md"), MAX_MD_CHARS),
        "fields": _field_list(c.get("fields"))[:MAX_FIELDS],
        "actions": [],
        "media": [],
        "fallback_text": _text(c.get("fallback_text"), 1000),
    }
    for i, a in enumerate(c.get("actions") or []):
        if len(out["actions"]) >= MAX_ACTIONS:
            break
        na = _normalize_action(a, i)
        if na is not None:
            out["actions"].append(na)
    for m in c.get("media") or []:
        if len(out["media"]) >= MAX_MEDIA:
            break
        if isinstance(m, dict):
            out["media"].append({
                "url": _text(m.get("url"), 1024),
                "mime": _text(m.get("mime"), 64),
                "name": _text(m.get("name"), 120),
            })
    if isinstance(c.get("progress"), dict):
        p = c["progress"]
        out["progress"] = {
            "current": _int(p.get("current")),
            "total": _int(p.get("total")),
            "label": _text(p.get("label"), 80),
        }
    if isinstance(c.get("question"), dict):
        q = c["question"]
        out["question"] = {
            "text": _text(q.get("text"), 500),
            "options": [_text(o, 120) for o in (q.get("options") or [])][:20],
            "multi": bool(q.get("multi", False)),
            "custom": bool(q.get("custom", True)),
        }
    if c.get("raw") is not None:
        out["raw"] = c.get("raw")
    if c.get("truncated"):
        out["truncated"] = True

    # 超限时先砍正文，保留结构与动作
    blob = json.dumps(out, ensure_ascii=False).encode("utf-8")
    if len(blob) > MAX_CARD_BYTES:
        keep = max(0, MAX_MD_CHARS // 2)
        while len(blob) > MAX_CARD_BYTES and keep > 0:
            out["md"] = out["md"][:keep] + "\n…（已截断）"
            out["truncated"] = True
            keep //= 2
            blob = json.dumps(out, ensure_ascii=False).encode("utf-8")
    return out


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def build_card(n: Notification) -> dict[str, Any]:
    """按优先级取现成卡片 > QQ payload > 结构化字段 > 纯文本。"""
    if n.card:
        return normalize_card(n.card)

    if n.markdown or n.keyboard:
        return normalize_card({
            "v": CARD_VERSION,
            "type": "qq",
            "title": n.title,
            "md": _markdown_text(n.markdown) or n.body,
            "fields": [{"label": "来源", "value": n.source}],
            "actions": qq_actions(n.keyboard),
            "fallback_text": (n.title + "\n" + n.body).strip(),
        })

    if n.ark or n.raw_qq:
        return normalize_card({
            "v": CARD_VERSION,
            "type": "qq",
            "title": n.title,
            "md": n.body,
            "fields": [{"label": "来源", "value": n.source}],
            "fallback_text": n.title,
            "raw": n.ark or n.raw_qq,
        })

    if n.image or n.file or n.video or n.audio:
        media = []
        for item in (n.image, n.file, n.video, n.audio):
            if isinstance(item, dict):
                media.append({
                    "url": _text(item.get("url"), 1024),
                    "mime": _text(item.get("mime"), 64),
                    "name": _text(item.get("name"), 120),
                })
        return normalize_card({
            "v": CARD_VERSION,
            "type": "media",
            "title": n.title,
            "md": n.md or n.body,
            "fields": [{"label": "来源", "value": n.source}],
            "media": media,
            "fallback_text": n.title,
        })

    typ = "notice" if n.level in ("warn", "error") else "markdown"
    return normalize_card({
        "v": CARD_VERSION,
        "type": typ,
        "title": n.title,
        "md": n.md or n.body,
        "fields": [{"label": "来源", "value": n.source}, {"label": "级别", "value": n.level}]
        + _field_list(n.fields),
        "actions": n.actions or [],
        "fallback_text": (n.title + ("\n" + n.body if n.body else "")).strip(),
    })


def enrich(n: Notification, mapping: dict[str, str] | None = None) -> Notification:
    """就地补齐 category / card / md，返回同一个对象（幂等）。"""
    n.category = derive_category(n.source, n.category, mapping)
    if not n.md:
        n.md = _markdown_text(n.markdown) or n.body
    n.card = build_card(n)
    if n.priority not in (0, 1, 2):
        n.priority = 1
    return n
