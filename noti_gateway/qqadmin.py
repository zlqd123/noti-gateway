"""QQ 机器人与目标的配置读写。

QQ 机器人既是发送端（出站 QQ 消息）也是接收端（qqws 入站长连接），所以在端点
模型里它是「双端」；它的凭据与目标不在 keys.conf 里，而在 config.yaml 的 ``bots``。

编辑原则：
- 只改标量字段（remark / app_id / client_secret / openid / msg_type / enabled …），
  绝不触碰 template 等多行值；
- 写前先 ``yaml.safe_load`` 校验整份配置，校验失败就放弃并保留备份；
- 写入是「临时文件 + 原子替换」，读者不会看到半份配置；
- 配置在网关启动时加载，所以接口会返回 ``restart_required``。
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import yaml

from .config import Config

BOT_FIELDS = {"remark", "app_id", "client_secret", "api_base"}
TARGET_FIELDS = {
    "remark", "user_openid", "group_openid", "channel_id",
    "msg_type", "enabled", "rate_per_minute",
}


def mask(value: str) -> str:
    if not value:
        return ""
    return value[:4] + "…" + value[-4:] if len(value) > 8 else "…"


def public_bots(cfg: Config) -> list[dict]:
    """凭据只回显掩码；group_openid 等目标标识同样掩码。"""
    return [
        {
            "id": bot.id,
            "remark": bot.remark,
            "app_id": mask(bot.app_id),
            "api_base": bot.api_base,
            "has_secret": bool(bot.client_secret),
            "targets": [
                {
                    "id": t.id,
                    "bot": bot.id,
                    "remark": t.remark,
                    "msg_type": t.msg_type,
                    "user_openid": mask(t.user_openid),
                    "group_openid": mask(t.group_openid),
                    "channel_id": mask(t.channel_id),
                    "enabled": t.enabled,
                    "rate_per_minute": t.rate_per_minute,
                }
                for t in bot.targets
            ],
        }
        for bot in cfg.bots
    ]


def _scalar(value) -> str:
    text = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True).strip()
    if text.endswith("..."):
        text = text[:-3].strip()
    return text or "''"


def _bots_span(lines: list[str]) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.rstrip("\n") == "bots:"), None)
    if start is None:
        return None
    end = len(lines)
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line[0].isspace() and not line.startswith("- "):
            end = i
            break
    return start, end


def _entry_span(lines: list[str], start: int, end: int, pattern) -> tuple[int, int] | None:
    for i in range(start, end):
        m = pattern.match(lines[i])
        if not m:
            continue
        for k in range(i + 1, end):
            if pattern.match(lines[k]):
                return i, k
        return i, end
    return None


def _set_field(lines: list[str], start: int, end: int, indent: int, key: str, value) -> None:
    prefix = " " * indent + key + ":"
    for i in range(start, end):
        if lines[i].startswith(prefix):
            lines[i] = f"{' ' * indent}{key}: {_scalar(value)}\n"
            return
    lines.insert(start + 1, f"{' ' * indent}{key}: {_scalar(value)}\n")


def update_fields(path: str, kind: str, entry_id: str, fields: dict) -> dict:
    """kind = bot | target；返回实际写入的字段。"""
    allowed = BOT_FIELDS if kind == "bot" else TARGET_FIELDS
    wanted = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not wanted:
        raise ValueError("没有可更新的字段")

    p = Path(path)
    original = p.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    span = _bots_span(lines)
    if span is None:
        raise ValueError("config.yaml 里没有 bots 段")
    indent = 2 if kind == "bot" else 4

    for key, value in wanted.items():
        found = _find_bot(lines, span, entry_id) if kind == "bot" else _find_target(lines, span, entry_id)
        _set_field(lines, found[0], found[1], indent, key, value)

    updated = "".join(lines)
    parsed = yaml.safe_load(updated)  # 校验：语法必须完整
    if not isinstance(parsed, dict) or not parsed.get("bots"):
        raise ValueError("校验失败：bots 段异常")
    if kind == "bot":
        ok = any(b.get("id") == entry_id for b in parsed["bots"])
    else:
        ok = any(t.get("id") == entry_id for b in parsed["bots"] for t in (b.get("targets") or []))
    if not ok:
        raise ValueError("校验失败：条目丢失")

    backup = p.with_name(p.name + ".bak-qqadmin-" + time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(p, backup)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(updated, encoding="utf-8", newline="\n")
    os.replace(tmp, p)
    return {"updated": wanted, "backup": str(backup), "restart_required": True}


def _find_bot(lines, span, entry_id):
    import re
    pattern = re.compile(r"^- id:\s*(\S+)\s*$")
    for i in range(span[0] + 1, span[1]):
        m = pattern.match(lines[i])
        if m and m.group(1) == entry_id:
            end = next((k for k in range(i + 1, span[1]) if pattern.match(lines[k])), span[1])
            return i, end
    raise ValueError("机器人不存在")


def _find_target(lines, span, entry_id):
    import re
    pattern = re.compile(r"^\s{2}- id:\s*(\S+)\s*$")
    for i in range(span[0] + 1, span[1]):
        m = pattern.match(lines[i])
        if m and m.group(1) == entry_id:
            end = next(
                (k for k in range(i + 1, span[1]) if pattern.match(lines[k]) or re.match(r"^- id:", lines[k])),
                span[1],
            )
            return i, end
    raise ValueError("目标不存在")


def _commit(path: str, updated: str, check) -> dict:
    """校验整份 YAML、备份、原子写入；check(parsed) 负责业务校验。"""
    parsed = yaml.safe_load(updated)
    if not isinstance(parsed, dict):
        raise ValueError("校验失败：YAML 结构异常")
    check(parsed)
    p = Path(path)
    backup = p.with_name(p.name + ".bak-qqadmin-" + time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(p, backup)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(updated, encoding="utf-8", newline="\n")
    os.replace(tmp, p)
    return {"backup": str(backup), "restart_required": True}


def add_bot(path: str, bot_id: str, fields: dict) -> dict:
    import re
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", bot_id or ""):
        raise ValueError("机器人 id 只能包含字母、数字、- 和 _")
    lines = Path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    span = _bots_span(lines)
    if span is None:
        raise ValueError("config.yaml 里没有 bots 段")
    if any(re.match(rf"^- id:\s*{re.escape(bot_id)}\s*$", line) for line in lines[span[0]:span[1]]):
        raise ValueError("机器人 id 已存在")
    block = [f"- id: {bot_id}\n"]
    for key in ("remark", "app_id", "client_secret", "api_base"):
        if fields.get(key):
            block.append(f"  {key}: {_scalar(fields[key])}\n")
    lines[span[1]:span[1]] = block
    return _commit(
        path, "".join(lines),
        lambda parsed: (_ for _ in ()).throw(ValueError("机器人未写入"))
        if not any(b.get("id") == bot_id for b in parsed.get("bots") or []) else None,
    )


def delete_bot(path: str, bot_id: str) -> dict:
    lines = Path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    span = _bots_span(lines)
    if span is None:
        raise ValueError("config.yaml 里没有 bots 段")
    start, end = _find_bot(lines, span, bot_id)
    del lines[start:end]
    return _commit(
        path, "".join(lines),
        lambda parsed: (_ for _ in ()).throw(ValueError("删除失败"))
        if any(b.get("id") == bot_id for b in parsed.get("bots") or []) else None,
    )


def add_target(path: str, bot_id: str, target_id: str, fields: dict) -> dict:
    import re
    if not re.match(r"^[A-Za-z0-9_.:-]{1,64}$", target_id or ""):
        raise ValueError("目标 id 格式不正确")
    lines = Path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    span = _bots_span(lines)
    if span is None:
        raise ValueError("config.yaml 里没有 bots 段")
    start, end = _find_bot(lines, span, bot_id)
    known = set()
    for i in range(start, end):
        m = re.match(r"^\s{2}- id:\s*(\S+)\s*$", lines[i])
        if m:
            known.add(m.group(1))
    if target_id in known:
        raise ValueError("目标 id 已存在")
    tline = next((i for i in range(start, end) if lines[i].strip() == "targets:" or lines[i].strip().startswith("targets:")), None)
    if tline is None:
        lines.insert(end, "  targets:\n")
        tline = end
    elif lines[tline].strip() != "targets:":
        lines[tline] = "  targets:\n"  # targets: [] -> 改成块
    block = [f"  - id: {target_id}\n"]
    for key in ("remark", "user_openid", "group_openid", "channel_id", "msg_type"):
        if fields.get(key) not in (None, ""):
            block.append(f"    {key}: {_scalar(fields[key])}\n")
    lines[tline + 1:tline + 1] = block
    return _commit(
        path, "".join(lines),
        lambda parsed: _check_target(parsed, bot_id, target_id, present=True),
    )


def delete_target(path: str, target_id: str) -> dict:
    lines = Path(path).read_text(encoding="utf-8").splitlines(keepends=True)
    span = _bots_span(lines)
    if span is None:
        raise ValueError("config.yaml 里没有 bots 段")
    start, end = _find_target(lines, span, target_id)
    del lines[start:end]
    return _commit(
        path, "".join(lines),
        lambda parsed: _check_target_any(parsed, target_id, present=False),
    )


def _check_target(parsed: dict, bot_id: str, target_id: str, present: bool) -> None:
    found = [t.get("id") for b in parsed.get("bots") or [] if b.get("id") == bot_id
             for t in (b.get("targets") or [])]
    if present and target_id not in found:
        raise ValueError("目标未写入")
    if not present and target_id in found:
        raise ValueError("目标未删除")


def _check_target_any(parsed: dict, target_id: str, present: bool) -> None:
    found = [t.get("id") for b in parsed.get("bots") or [] for t in (b.get("targets") or [])]
    if present and target_id not in found:
        raise ValueError("目标未写入")
    if not present and target_id in found:
        raise ValueError("目标未删除")

