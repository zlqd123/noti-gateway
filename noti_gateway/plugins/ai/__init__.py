"""AI 聊天插件（ai）：QQ 单聊里以 AI / ai 开头提问；多会话 + 预设 + 联网搜索，无 agent。

触发（两种写法，同一个处理器）::

    #AI <问题>      走框架指令总线（前缀 # / @ ＠ 等价；ai 是 AI 的别名）
    AI <问题>       不带前缀，以 AI / ai 开头即可（事件监听器兜住）
    #AI<问题>       前缀后不留空格也认（总线按空白分词认不出，同样由监听器兜住）

子命令（#AI 帮助 看全文）::

    AI 新会话 [名字] ｜ AI 会话 ｜ AI 切换 <名字|序号>
    AI 重命名 <新名字> ｜ AI 删除 <名字|序号> ｜ AI 清空
    AI 预设 [名字] ｜ AI 配置 [<项> <值>] ｜ AI 联网 [开|关] ｜ AI 模型 [<名称>]

设计要点：
- **供应商无关**：任何 OpenAI 兼容的 /chat/completions 都能接（provider.ChatClient）。
  联网搜索是把 ai.search_body 并入请求体、由模型侧检索——不做工具调用，没有 agent 循环。
- **配置三层叠加**：全局默认 → 会话预设（内置 + ai.presets）→ 会话覆盖（AI 配置 …）。
- **准入**：ai.allow_openids 之外的用户一律静默（模型调用有成本）。
- **不阻塞收消息**：模型调用在后台任务里跑，qqws 的事件分发不被卡住；同一用户
  同时只跑一条，上一条没回完再来一条会提示稍候。
- **回答走 QQ markdown**：不套目标模板（模板是「标题 + 正文」形态，不适合回答）；
  平台不开放 markdown 时由 targets 自动降级为纯文本。超长回答按段落分片，
  代码块续片补齐围栏，补齐后的长度也在纯文本上限内。
- **历史与计数**：全部回答分片被持久化投递队列接收后才保存问答、计入 answered；
  这表示队列接收成功，不表示 QQ 平台已经送达。
"""

from __future__ import annotations

import asyncio
import copy
import contextlib
import logging
import re
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from .. import PluginMeta
from .._cron import TZ_CN
from ...config import AiCfg
from ...dispatcher import SubmitError
from ...models import Notification
from .provider import AiError, ChatClient
from .store import AiStore, NameTaken

log = logging.getLogger("noti.ai")

META = PluginMeta(name="ai", desc="AI 聊天：多会话 / 预设 / 联网搜索（以 AI 开头提问）",
                  version="1.0.0")

MAX_INPUT = 4000     # 单条提问上限（字符）
# 分片上限：markdown 卡片可到 3000 码点，但降级成纯文本后 QQ 只收 2000；
# 按 2000 以内切，两条路径都不会丢内容
MAX_CHUNK = 1900

# 触发词（监听器用，指令总线另管 #AI <空格>… / #ai <空格>…）：
#   ① 不带前缀、以 AI / ai 开头，后面不再跟字母数字（airplane、AI2 不算）；
#   ② 前缀后紧跟 AI / ai 且不留空格（#AI你好）——总线按首个空白分词，认不出这种写法。
# 带前缀且留了空格的（#AI 你好）只由总线处理，这里不碰，避免重复响应。
_TRIGGER_RE = re.compile(r"^(?:AI|ai)(?![A-Za-z0-9])|^[#/＠@](?:AI|ai)(?=[^\sA-Za-z0-9])")

# 子命令词表：首词 -> 内部名
_SUBCOMMANDS = {
    "帮助": "help", "help": "help", "?": "help", "？": "help",
    "新会话": "new", "新建": "new", "new": "new",
    "会话": "list", "列表": "list", "sessions": "list",
    "切换": "switch", "switch": "switch", "use": "switch",
    "重命名": "rename", "rename": "rename",
    "删除": "delete", "del": "delete", "rm": "delete",
    "清空": "clear", "clear": "clear",
    "预设": "preset", "preset": "preset",
    "配置": "config", "设置": "config", "config": "config",
    "联网": "search", "搜索": "search", "search": "search",
    "模型": "model", "model": "model",
}
# 破坏性且无参数的子命令：只有整条消息就是这个词时才生效，
# 否则当聊天内容（避免「AI 清空一下思路，帮我…」把上下文清掉）
_EXACT_ONLY = {"clear"}

# 可被会话覆盖的配置项：显示名 -> 键（英文键原样接受）
_CONFIG_KEYS = {
    "模型": "model", "model": "model",
    "温度": "temperature", "temperature": "temperature",
    "top_p": "top_p",
    "max_tokens": "max_tokens", "最大token": "max_tokens",
    "设定": "system", "system": "system",
    "联网": "search", "搜索": "search", "search": "search",
    "上下文": "history_turns", "history_turns": "history_turns",
}
_RESET_WORDS = ("默认", "default")
_ON_WORDS = ("开", "on", "true", "1", "是", "启用")
_OFF_WORDS = ("关", "off", "false", "0", "否", "停用")

# 内置预设；ai.presets 里同名的覆盖它，不同名的追加。desc 仅用于列表展示
BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "通用": {
        "desc": "简洁准确的通用助手",
        "system": "你是一个简洁、准确、友好的中文助手。回答直接给结论，必要时再展开。",
    },
    "翻译": {
        "desc": "中英互译，不解释",
        "system": "你是专业翻译。用户发来的内容一律译成地道的中文；如果原文已经是中文，"
                  "就译成英文。只输出译文，不要解释，不要加注音。",
        "temperature": 0.3,
    },
    "代码": {
        "desc": "编程问答，给可运行的代码",
        "system": "你是资深程序员。回答编程问题时先给结论，再给可直接运行的完整代码，"
                  "代码用 markdown 代码块并标明语言；指出常见坑。",
        "temperature": 0.2,
    },
    "总结": {
        "desc": "压缩成要点",
        "system": "你是总结助手。把用户发来的内容压缩成要点，不超过 5 条，"
                  "保留关键数字、名称与结论；最后用一句话概括。",
        "temperature": 0.3,
    },
}

_WEEKDAY_CN = ("一", "二", "三", "四", "五", "六", "日")

_HELP = (
    "🤖 AI 聊天（#AI 帮助 看这里；不带 # 直接以 AI / ai 开头也能用）：\n"
    "━━ 聊天 ━━\n"
    "AI 你想问的问题              在当前会话提问，带上文\n"
    "━━ 会话 ━━\n"
    "AI 新会话 [名字]              新建并切换（不同话题分开聊，互不串上下文）\n"
    "AI 会话                      查看会话（* 为当前）\n"
    "AI 切换 <名字|序号>           切换会话\n"
    "AI 重命名 <新名字>            给当前会话改名\n"
    "AI 删除 <名字|序号> ｜ AI 清空  删除会话 ｜ 清空当前会话的消息\n"
    "━━ 预设与配置 ━━\n"
    "AI 预设 [名字]                查看 / 切换预设（通用 / 翻译 / 代码 / 总结，可自定义）\n"
    "AI 配置 [<项> <值>]           查看或修改当前会话：模型 温度 top_p max_tokens 设定 联网 上下文\n"
    "AI 配置 重置 ｜ AI 联网 [开|关] ｜ AI 模型 [<名称>]\n"
    "（预设与配置只作用于当前会话；值写「默认」恢复）"
)


# --------------------------------------------------------------------------
# 纯函数：子命令识别 / 取值解析 / 回答分片
# --------------------------------------------------------------------------
def parse_subcommand(text: str) -> tuple[str, str]:
    """首词是子命令就返回 (内部名, 其余文本)，否则 ("chat", 整条)。空文本回 help。"""
    text = (text or "").strip()
    if not text:
        return "help", ""
    parts = text.split(maxsplit=1)
    kind = _SUBCOMMANDS.get(parts[0])
    rest = parts[1].strip() if len(parts) > 1 else ""
    if kind is None or (kind in _EXACT_ONLY and rest):
        return "chat", text
    return kind, rest


def _check_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > 20 or any(ch.isspace() for ch in name):
        raise ValueError("会话名需为 1-20 个字符，且不能含空格")
    if name.isdigit():
        raise ValueError("会话名不能是纯数字（会和序号混淆）")
    return name


def _parse_value(key: str, value: str) -> Any:
    """AI 配置 的取值解析；非法抛 ValueError（消息直接回给用户）。"""
    value = value.strip()
    if not value:
        raise ValueError("缺少数值：AI 配置 <项> <值>")
    if key == "system":
        if len(value) > 2000:
            raise ValueError("设定过长（上限 2000 字）")
        return value
    if key == "model":
        if any(ch.isspace() for ch in value):
            raise ValueError("模型名不能含空格")
        return value
    if key == "search":
        v = value.lower()
        if v in _ON_WORDS:
            return True
        if v in _OFF_WORDS:
            return False
        raise ValueError("联网搜索取值：开 / 关")
    try:
        num = float(value)
    except ValueError:
        raise ValueError(f"「{value}」不是数字") from None
    if key == "temperature":
        if 0 <= num <= 2:
            return round(num, 2)
        raise ValueError("温度取值范围 0-2")
    if key == "top_p":
        if 0 < num <= 1:
            return round(num, 3)
        raise ValueError("top_p 取值范围 0-1")
    if key in ("max_tokens", "history_turns"):
        if not float(num).is_integer() or num < 1:
            raise ValueError("这个配置项需要正整数")
        if key == "history_turns" and num > 50:
            raise ValueError("上下文条数最多 50")
        return int(num)
    raise ValueError(f"不支持的配置项：{key}")


def _split_block(block: str, limit: int) -> list[str]:
    """超长段落先按行装箱，单行仍超长再硬切。"""
    out: list[str] = []
    cur = ""
    for line in block.split("\n"):
        while len(line) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur or not out:
        out.append(cur)
    return out


def _fence_language(line: str) -> str:
    """续片只复用简短语言标识；超长围栏信息不复制，原文仍保留。"""
    lang = line.lstrip()[3:].strip()
    return lang if len(lang) <= 32 else ""


def _close_fences(chunks: list[str]) -> list[str]:
    """分片落在代码块中间时：片尾补闭围栏，下一片开头补回同语言的开围栏。"""
    out: list[str] = []
    in_code = False
    lang = ""
    for chunk in chunks:
        prefix = f"```{lang}\n" if in_code else ""  # 上一片在代码块里断开
        for line in chunk.split("\n"):
            s = line.lstrip()
            if s.startswith("```"):
                if in_code:
                    in_code = False
                else:
                    in_code = True
                    lang = _fence_language(s)
        out.append(prefix + chunk + ("\n```" if in_code else ""))
    return out


def split_answer(text: str, limit: int = MAX_CHUNK) -> list[str]:
    """按段落装箱；给代码块的续片围栏预留空间，最终每片不超过 limit 字符。"""
    if limit < 1:
        raise ValueError("分片上限必须为正整数")
    fence_lines = [line for line in (text or "").split("\n") if line.lstrip().startswith("```")]
    if fence_lines:
        # 续片开围栏 3 + 语言 + 换行，片尾换行 + 闭围栏 3；两者可能同时出现。
        room = 8 + max(len(_fence_language(line)) for line in fence_lines)
        if limit <= room:
            raise ValueError("分片上限不足以容纳代码块围栏")
        content_limit = limit - room
    else:
        content_limit = limit
    chunks: list[str] = []
    for para in re.split(r"\n\s*\n", text or ""):
        if not para.strip():
            continue
        for piece in (_split_block(para, content_limit) if len(para) > content_limit else [para]):
            if chunks and len(chunks[-1]) + 2 + len(piece) <= content_limit:
                chunks[-1] += "\n\n" + piece
            else:
                chunks.append(piece)
    return _close_fences(chunks)


def system_prompt(base: str) -> str:
    """系统提示 + 当前时间（「今天几号」这类问题不用联网也能答）。"""
    now = datetime.now(TZ_CN)
    return f"{base}\n\n当前时间：{now:%Y-%m-%d %H:%M}（星期{_WEEKDAY_CN[now.weekday()]}，东八区）。"


def _fmt(v: Any) -> str:
    if v is None:
        return "默认"
    return "开" if v is True else "关" if v is False else str(v)


# --------------------------------------------------------------------------
# 插件
# --------------------------------------------------------------------------
class AiPlugin:
    def __init__(self, ctx: Any, cfg: AiCfg) -> None:
        self.ctx = ctx
        self.cfg = cfg
        self.store = AiStore(ctx.db_path)
        self.client = ChatClient(ctx.client, cfg.api_base, cfg.api_key, cfg.timeout, protocol=cfg.protocol)
        self.presets: dict[str, dict[str, Any]] = {**BUILTIN_PRESETS, **(cfg.presets or {})}
        self._allowed = set(cfg.allow_openids or [])
        self._busy: set[str] = set()           # 正在等模型回答的 openid
        self._tasks: set[asyncio.Task] = set()  # 在飞的后台问答
        self._db_lock = asyncio.Lock()          # 单连接跨线程，串行化所有库操作
        self._user_locks: dict[str, asyncio.Lock] = {}  # 同一人的命令读改写不可交错
        self.runtime_lock = asyncio.Lock()       # Gate 配置切换与当前供应商调用互斥
        self._commands_registered = False
        self.counters = {"asked": 0, "answered": 0, "failed": 0}

    def activate(self) -> None:
        """启用 QQ 命令与观测；调用方必须先显式保存 ai.enabled=true。"""
        if not self._commands_registered:
            self.ctx.command("AI", handler=self.cmd, desc="AI 聊天：多会话 / 预设 / 联网搜索",
                             hint="<问题|子命令>", usage="", aliases=("ai",))
            self._commands_registered = True
        self.ctx.stats_providers["ai"] = self.info

    def deactivate(self) -> None:
        """关闭 QQ 回复并移除命令与stats；全局cfg.enabled guard立即阻止在途新请求。"""
        self.ctx.stats_providers.pop("ai", None)
        if self._commands_registered:
            self.ctx._commands = [
                spec for spec in self.ctx._commands
                if not (spec.name == "AI" and getattr(spec.handler, "__self__", None) is self)
            ]
            self._commands_registered = False

    # ---------------- 基础设施 ----------------

    async def _db(self, fn: Callable[..., Any], *args: Any) -> Any:
        async with self._db_lock:
            work = asyncio.create_task(asyncio.to_thread(fn, *args))
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                # 取消协程不会终止 SQLite 线程；等线程结束后才能解锁/关闭连接。
                await work
                raise

    async def wait(self) -> None:
        """等所有在飞问答结束（测试与优雅退出用）。"""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await self.wait()
        await self._db(self.store.close)

    def info(self) -> dict:
        return {
            "model": self.cfg.model or "(未配置)",
            "presets": list(self.presets),
            "allowed_users": len(self._allowed),
            "in_flight": len(self._busy),
            **self.counters,
        }

    def _effective(self, sess: dict) -> tuple[dict, dict]:
        """全局默认 -> 会话预设 -> 会话覆盖，逐层叠加。

        返回 (生效配置, 并入请求体的额外字段)。联网搜索开启时再并入 ai.search_body。
        """
        cfg = self.cfg
        eff: dict[str, Any] = {
            "system": cfg.system, "model": cfg.model, "temperature": cfg.temperature,
            "top_p": cfg.top_p, "max_tokens": cfg.max_tokens, "search": bool(cfg.search),
            "history_turns": cfg.history_turns,
        }
        extra: dict = {}
        for layer in (self.presets.get(sess.get("preset") or "") or {}, sess.get("overrides") or {}):
            for k, v in layer.items():
                if k in eff:
                    eff[k] = v
            if isinstance(layer.get("extra_body"), dict):
                extra.update(layer["extra_body"])
        if eff["search"] and cfg.search_body:
            extra.update(cfg.search_body)
        return eff, extra

    # ---------------- 发送 ----------------

    async def _submit(self, n: Notification, msg_id: str | None, recv_ts: float) -> bool:
        """确认持久化队列接收（非 QQ 送达）；被动窗口内的回复不占主动配额。"""
        if msg_id:
            n.meta["passive"] = {"msg_id": str(msg_id), "recv_ts": recv_ts}
        try:
            result = await self.ctx.disp.submit(n, wait=False, dedup=False)
            return result.get("queued") is True
        except SubmitError as e:
            log.warning("ai 回复投递失败: %s", e)
        except Exception:  # noqa: BLE001
            log.exception("ai 回复投递异常")
        return False

    async def _send_text(self, text: str, event: dict, recv_ts: float) -> bool:
        """指令、思考与错误提示使用统一鲸鱼卡，纯文本仍可用于降级。"""
        from .._cards import ai_text_card

        n = Notification(source="bot", level="info", title="AI", body=text,
                         markdown={"content": ai_text_card(text)}, meta={"via": "ai-chat"})
        return await self._submit(n, event.get("id"), recv_ts)

    async def _send_answer(self, chunks: list[str], event: dict, recv_ts: float,
                           *, question: str = "", session_name: str = "通用") -> bool:
        """完整卡片也低于纯文本上限；分片失败时不保存问答。"""
        from .._cards import AI_CARD_BODY_LIMIT, card_line, two_heading_card

        prompt = f"问题：{card_line(question)}\n\n" if question else ""
        # 问题移入普通正文后仍占用原卡片预算，分片保留完整回答与代码。
        body_limit = AI_CARD_BODY_LIMIT - len(prompt)
        parts = [part for chunk in chunks for part in split_answer(chunk, body_limit)]
        if not parts:
            return False
        for i, chunk in enumerate(parts):
            footer = f"会话：{card_line(session_name or '通用', 40)} · 回复 {i + 1}/{len(parts)}"
            content = two_heading_card("🐳", "AI", "✅", session_name or "通用",
                                       prompt + chunk + "\n\n" + footer, limit=3000)
            if len(content) > MAX_CHUNK:
                raise ValueError("AI 卡片超出完整消息长度预算")
            n = Notification(source="bot", level="info", title="", body="",
                             markdown={"content": content},
                             meta={"via": "ai-chat", "part": f"{i + 1}/{len(parts)}"})
            if not await self._submit(n, event.get("id"), recv_ts):
                return False  # 任一片未被队列接收，不发送后续片，也不保存完整回答
            if i + 1 < len(parts):
                await asyncio.sleep(0.3)  # 分片之间稍作间隔，保证入队顺序
        return True

    # ---------------- 入口 ----------------

    async def on_event(self, type_: str, event: dict) -> None:
        """事件监听：兜住不带前缀、以 AI / ai 开头的消息（带前缀的由指令总线处理）。"""
        if type_ != "C2C_MESSAGE_CREATE" or not isinstance(event, dict):
            return
        text = str(event.get("content") or "").strip()
        m = _TRIGGER_RE.match(text)
        if not m:
            return
        openid = str((event.get("author") or {}).get("user_openid") or "")
        # 启用且准入时 AI 接管该消息（回答可能稍后由后台任务发出，先认领再处理）
        if self.cfg.enabled and openid in self._allowed:
            self.ctx.claim_event(event, "ai")
        recv_ts = time.time()
        reply = await self.handle(text[m.end():], event, recv_ts)
        if reply:
            await self._send_text(reply, event, recv_ts)

    async def cmd(self, args: str, event: dict) -> str | None:
        """指令总线入口（#AI … / #ai …）。"""
        return await self.handle(args, event, time.time())

    async def handle(self, args: str, event: dict, recv_ts: float) -> str | None:
        if not self.cfg.enabled:
            return None
        openid = str((event.get("author") or {}).get("user_openid") or "")
        if openid not in self._allowed:
            return None  # 不在准入名单：不回应，也不透露插件存在
        kind, rest = parse_subcommand(args)
        async with self._user_locks.setdefault(openid, asyncio.Lock()):
            # 与开始问答使用同一把命令锁；拒绝在飞期间的破坏性操作，避免回答回写复活。
            if kind in ("clear", "delete") and openid in self._busy:
                return "⏳ 上一条还在回答中，等它回完再清空或删除会话"
            if kind == "chat":
                return await self._start_chat(openid, rest, event, recv_ts)
            fn: Callable[..., Awaitable[str]] = getattr(self, f"_cmd_{kind}")
            try:
                return await fn(openid, rest)
            except (ValueError, NameTaken) as e:  # 子命令参数不合法：把原因告诉用户
                return f"❌ {e}"

    # ---------------- 子命令 ----------------

    async def _current(self, openid: str) -> dict:
        return await self._db(self.store.ensure_current, openid)

    def _sess_line(self, sess: dict) -> str:
        return (f"「{sess['name']}」预设 {sess.get('preset') or '无'} · "
                f"{sess.get('msg_count', 0)} 条消息")

    async def _cmd_help(self, openid: str, args: str) -> str:
        return _HELP

    async def _auto_name(self, openid: str) -> str:
        sessions = await self._db(self.store.list_sessions, openid)
        used = {s["name"] for s in sessions}
        n = len(sessions) + 1
        while f"会话{n}" in used:
            n += 1
        return f"会话{n}"

    async def _cmd_new(self, openid: str, args: str) -> str:
        name = _check_name(args) if args else await self._auto_name(openid)
        sess = await self._db(self.store.create, openid, name)
        await self._db(self.store.set_current, openid, sess["id"])  # type: ignore[index]
        return f"✅ 已新建并切换到会话 {self._sess_line(sess)}"

    async def _cmd_list(self, openid: str, args: str) -> str:
        await self._current(openid)  # 首次使用：与其他子命令一致，先备好默认会话
        sessions = await self._db(self.store.list_sessions, openid)
        cur = await self._db(self.store.current, openid)
        kw = args.strip()
        rows = [(i, s) for i, s in enumerate(sessions, 1) if not kw or kw in s["name"]]
        if not rows:
            return f"📭 没有{f'名字含「{kw}」的' if kw else ''}会话"
        lines = [f"📚 会话（{len(rows)} 个，* 为当前）："]
        for i, s in rows:
            mark = "*" if cur is not None and s["id"] == cur["id"] else " "
            lines.append(f"{mark} {i}. {s['name']} · 预设 {s.get('preset') or '无'} · {s['msg_count']} 条")
        return "\n".join(lines)

    async def _resolve(self, openid: str, target: str) -> dict:
        """按名字（精确）或列表序号找会话。"""
        sessions = await self._db(self.store.list_sessions, openid)
        for s in sessions:
            if s["name"] == target:
                return s
        if target.isdigit():
            i = int(target)
            if 1 <= i <= len(sessions):
                return sessions[i - 1]
        raise ValueError(f"没找到会话「{target}」（AI 会话 可查看名字与序号）")

    async def _cmd_switch(self, openid: str, args: str) -> str:
        if not args:
            raise ValueError("用法：AI 切换 <名字|序号>")
        sess = await self._resolve(openid, args.split()[0])
        await self._db(self.store.set_current, openid, sess["id"])
        return f"🔁 已切换到会话 {self._sess_line(sess)}"

    async def _cmd_rename(self, openid: str, args: str) -> str:
        parts = args.split()
        if len(parts) == 1:  # 只给新名字：改当前会话
            sess = await self._current(openid)
            new_name = parts[0]
        elif len(parts) == 2:  # 旧 新
            sess = await self._resolve(openid, parts[0])
            new_name = parts[1]
        else:
            raise ValueError("用法：AI 重命名 <新名字>（或 AI 重命名 <旧名字> <新名字>）")
        new_name = _check_name(new_name)
        if new_name != sess["name"]:
            await self._db(self.store.rename, sess["id"], new_name)
        return f"✏️ 会话「{sess['name']}」已改名为「{new_name}」"

    async def _cmd_delete(self, openid: str, args: str) -> str:
        if not args:
            raise ValueError("用法：AI 删除 <名字|序号>")
        sessions = await self._db(self.store.list_sessions, openid)
        if len(sessions) <= 1:
            raise ValueError("至少保留一个会话；想重新开始用 AI 清空")
        sess = await self._resolve(openid, args.split()[0])
        await self._db(self.store.delete, sess["id"])
        cur = await self._db(self.store.current, openid)
        tail = ""
        if cur is None:  # 删掉的是当前会话：切到最近使用的那个
            rest = sorted(await self._db(self.store.list_sessions, openid),
                          key=lambda s: s["updated_at"], reverse=True)
            if rest:
                await self._db(self.store.set_current, openid, rest[0]["id"])
                tail = f"，当前会话切到「{rest[0]['name']}」"
        return f"🗑 已删除会话「{sess['name']}」及其 {sess['msg_count']} 条消息{tail}"

    async def _cmd_clear(self, openid: str, args: str) -> str:
        sess = await self._current(openid)
        n = await self._db(self.store.clear, sess["id"])
        return f"🧹 已清空会话「{sess['name']}」的 {n} 条消息（预设与配置保留）"

    def _preset_desc(self, name: str) -> str:
        p = self.presets.get(name) or {}
        return str(p.get("desc") or "自定义预设")

    async def _cmd_preset(self, openid: str, args: str) -> str:
        sess = await self._current(openid)
        kw = args.strip()
        if kw.lower() in ("重置", "reset", "无"):
            await self._db(self.store.set_preset, sess["id"], "")
            return f"✅ 会话「{sess['name']}」已不使用预设（回到全局默认设定）"
        if not kw:
            lines = [f"🎯 预设（* 为会话「{sess['name']}」当前使用）："]
            for name in self.presets:
                mark = "*" if name == sess.get("preset") else " "
                lines.append(f"{mark} {name}　{_fmt_width(name)}{self._preset_desc(name)}")
            lines.append("切换：AI 预设 <名字>（保留聊天记录，只换设定）")
            return "\n".join(lines)
        match = next((n for n in self.presets if n == kw), None) or \
            next((n for n in self.presets if n.lower() == kw.lower()), None)
        if match is None:
            raise ValueError(f"没有预设「{kw}」（AI 预设 可查看全部）")
        await self._db(self.store.set_preset, sess["id"], match)
        return f"✅ 会话「{sess['name']}」已切换到预设「{match}」：{self._preset_desc(match)}"

    async def _cmd_config(self, openid: str, args: str) -> str:
        sess = await self._current(openid)
        parts = args.split(maxsplit=1)
        if not parts:
            return self._config_text(sess)
        first = parts[0]
        if first.lower() in ("重置", "reset"):
            await self._db(self.store.set_overrides, sess["id"], {})
            return f"✅ 会话「{sess['name']}」的配置覆盖已重置"
        key = _CONFIG_KEYS.get(first)
        if key is None:
            raise ValueError(f"不支持的配置项「{first}」：可改 模型 温度 top_p max_tokens 设定 联网 上下文")
        value = parts[1].strip() if len(parts) > 1 else ""
        overrides = dict(sess.get("overrides") or {})
        label = next((k for k, v in _CONFIG_KEYS.items() if v == key and not k.isascii()), key)
        if value.lower() in _RESET_WORDS:
            overrides.pop(key, None)
            await self._db(self.store.set_overrides, sess["id"], overrides)
            return f"✅ 会话「{sess['name']}」的「{label}」已恢复默认"
        overrides[key] = _parse_value(key, value)
        await self._db(self.store.set_overrides, sess["id"], overrides)
        shown = "开" if overrides[key] is True else "关" if overrides[key] is False else \
            (f"{str(overrides[key])[:60]}…" if len(str(overrides[key])) > 60 else str(overrides[key]))
        return f"✅ 会话「{sess['name']}」的「{label}」已设为：{shown}"

    def _config_text(self, sess: dict) -> str:
        eff, _ = self._effective(sess)
        system = str(eff["system"])
        return (
            f"⚙️ 会话「{sess['name']}」当前配置：\n"
            f"预设：{sess.get('preset') or '无（用全局默认设定）'}\n"
            f"模型：{eff['model'] or '（未配置）'}\n"
            f"温度：{_fmt(eff['temperature'])} ｜ top_p：{_fmt(eff['top_p'])} ｜ "
            f"max_tokens：{_fmt(eff['max_tokens'])}\n"
            f"联网搜索：{_fmt(eff['search'])} ｜ 上下文：{_fmt(eff['history_turns'])} 条\n"
            f"设定：{system[:80]}{'…' if len(system) > 80 else ''}\n"
            "修改：AI 配置 <模型|温度|top_p|max_tokens|设定|联网|上下文> <值>（值写「默认」恢复）"
        )

    async def _cmd_search(self, openid: str, args: str) -> str:
        sess = await self._current(openid)
        v = args.strip().lower()
        if not v:
            eff, _ = self._effective(sess)
            return (f"🌐 会话「{sess['name']}」的联网搜索：{_fmt(eff['search'])}\n"
                    "开关：AI 联网 开 ｜ AI 联网 关")
        return await self._cmd_config(openid, f"联网 {args.strip()}")

    async def _cmd_model(self, openid: str, args: str) -> str:
        sess = await self._current(openid)
        if not args.strip():
            eff, _ = self._effective(sess)
            return f"🧠 会话「{sess['name']}」当前模型：{eff['model'] or '（未配置）'}\n切换：AI 模型 <名称>"
        return await self._cmd_config(openid, f"模型 {args.strip()}")

    # ---------------- 聊天 ----------------

    async def _start_chat(self, openid: str, text: str, event: dict, recv_ts: float) -> str | None:
        if len(text) > MAX_INPUT:
            return f"❌ 问题太长（上限 {MAX_INPUT} 字）"
        sess = await self._current(openid)
        eff, extra = self._effective(sess)
        if not eff["model"]:
            return "❌ 还没配置模型：请在 config.yaml 填 ai.model，或发「AI 模型 <名称>」"
        if openid in self._busy:
            return "⏳ 上一条还在回答中，等它回完再问"
        self._busy.add(openid)
        task = asyncio.create_task(self._chat(openid, sess, eff, extra, text, event, recv_ts),
                                   name=f"ai-chat-{openid[:8]}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        self.counters["asked"] += 1
        return None  # 回答在后台生成，到点再发

    async def _chat(self, openid: str, sess: dict, eff: dict, extra: dict, text: str,
                    event: dict, recv_ts: float) -> None:
        """后台问答。任务里的异常没人接（由 wait() 以 return_exceptions 收尾），
        所以必须在这里兜住：记日志、告诉用户、释放占用。"""
        try:
            if await self._ask(sess, eff, extra, text, event, recv_ts):
                self.counters["answered"] += 1
            else:
                self.counters["failed"] += 1
        except asyncio.CancelledError:
            raise
        except AiError as e:
            self.counters["failed"] += 1
            await self._send_text(f"❌ {e}", event, recv_ts)
        except Exception:  # noqa: BLE001
            self.counters["failed"] += 1
            log.exception("ai 问答异常 openid=%s", openid[:8])
            with contextlib.suppress(Exception):
                await self._send_text("❌ AI 出了点问题，请稍后重试", event, recv_ts)
        finally:
            self._busy.discard(openid)

    async def _ask(self, sess: dict, eff: dict, extra: dict, text: str,
                   event: dict, recv_ts: float) -> bool:
        """回答全部分片入队并保存问答后返回 True；队列接收不表示平台送达。"""
        messages: list[dict] = [{"role": "system", "content": system_prompt(eff["system"])}]
        messages += await self._db(self.store.history, sess["id"], int(eff["history_turns"]))
        messages.append({"role": "user", "content": text})
        async with self.runtime_lock:
            # Only the per-request copy carries this conversation's stable identity.
            provider = copy.copy(self.client) if isinstance(self.client, ChatClient) else self.client
            if isinstance(provider, ChatClient):
                provider.session_id = str(sess["id"])
            call = asyncio.create_task(provider.complete(
                messages, model=eff["model"], temperature=eff["temperature"], top_p=eff["top_p"],
                max_tokens=eff["max_tokens"], extra_body=extra))
            try:
                # 模型慢时先给个动静；配置patch等待该client调用安全结束。
                done, _pending = await asyncio.wait({call}, timeout=max(0.0, self.cfg.hint_seconds))
                if not done:
                    await self._send_text("⏳ 还在思考…", event, recv_ts)
                answer = await call
            finally:
                if not call.done():
                    call.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await call
        from .._cards import AI_CARD_BODY_LIMIT

        queued = await self._send_answer(split_answer(answer, AI_CARD_BODY_LIMIT), event, recv_ts,
                                         question=text, session_name=str(sess.get("name") or "通用"))
        if not queued:
            return False  # 不把未完整入队的回答混入下一轮上下文
        await self._db(self.store.append_pair, sess["id"], text, answer)
        return True


def _fmt_width(name: str) -> str:
    """预设名对齐：中文按两列宽补空格，让描述列对齐。"""
    width = max(1, 10 - sum(2 if ord(ch) > 0x2E7F else 1 for ch in name))
    return " " * width


def setup(ctx: Any) -> None:
    """预注册带 enabled guard 的 AI 监听；只有显式启用才注册QQ命令与stats。"""
    cfg: AiCfg = ctx.cfg.ai
    plg = AiPlugin(ctx, cfg)
    ctx.event_listeners.append(plg.on_event)
    ctx.on_shutdown.append(plg.stop)
    if getattr(ctx, "app", None) is not None:
        ctx.app.state.ai_plugin = plg
    if cfg.enabled:
        plg.activate()
    else:
        log.info("ai 插件处于禁用guard状态（等待显式启用）")
        return
    if not plg._allowed:
        log.warning("ai.allow_openids 为空：目前没有人可以使用 AI 聊天")
    if not cfg.api_base or not cfg.model:
        log.warning("ai.api_base / ai.model 未配置：提问会得到配置提示")
    log.info("ai 插件已启用 model=%s presets=%s", cfg.model or "(未配置)", list(plg.presets))
