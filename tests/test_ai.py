"""AI 聊天插件测试。

覆盖六层：
1. 纯函数：子命令识别、取值解析、回答分片（段落装箱 / 代码块围栏配对 / 超长硬切）
2. 存储层：会话增删改、名字唯一、当前指针、消息流水与裁剪、清空
3. 触发门控：带前缀走指令总线（AI 与别名 ai）、不带前缀与「#AI你好」走监听器、其余不触发；
   不在准入名单的用户完全静默，不触发模型、不建会话（帮助也经过白名单检查）
4. 子命令全流程：新会话 / 会话 / 切换 / 重命名 / 删除 / 清空 / 预设 / 配置 / 联网 / 模型，
   以及重建插件后会话与当前指针仍在
5. 聊天：请求体组装（系统提示含时间、历史条数、预设与会话覆盖、联网时并入 search_body）、
   回答分片经调度器投递（markdown + 被动回复参数）、失败不留半轮、同用户并发互斥
6. 边界：在飞清空/删除、并发配置、回显密钥脱敏、分片入队失败、取消请求与数据库线程

模型侧与 QQ 侧都不联网：模型用 httpx.MockTransport，调度器用 FakeDisp。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import AiCfg, _dd  # noqa: E402
from noti_gateway.dispatcher import SubmitError  # noqa: E402
from noti_gateway.targets import QQ_TEXT_MAX_CODEPOINTS, _md_to_text  # noqa: E402
from noti_gateway.plugins import PluginCtx  # noqa: E402
from noti_gateway.plugins import ai as ai_mod  # noqa: E402
from noti_gateway.plugins.ai import (  # noqa: E402
    MAX_CHUNK,
    _parse_value,
    parse_subcommand,
    setup,
    split_answer,
)
from noti_gateway.plugins.ai.store import KEEP_MESSAGES, AiStore, NameTaken  # noqa: E402

OWNER = "A1" * 16
STRANGER = "B2" * 16
API = "https://llm.example/v1/chat/completions"
SEARCH_BODY = {"tools": [{"type": "web_search", "web_search": {"enable": True}}]}

FAILURES: list[str] = []


def check(cond: bool, name: str, detail=None) -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")
    if not cond:
        FAILURES.append(name)
        if detail is not None:
            print(f"       实际：{str(detail)[:300]}")


def ok_answer(text: str = "这是回答") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}]})


# --------------------------------------------------------------------------
# [1] 纯函数
# --------------------------------------------------------------------------
def pure_checks() -> None:
    print("\n[1] 子命令识别 / 取值解析 / 分片")
    cases = {
        "": ("help", ""), "你好": ("chat", "你好"), "帮助": ("help", ""),
        "会话": ("list", ""), "新会话 写作": ("new", "写作"), "清空": ("clear", ""),
        "预设": ("preset", ""), "预设 翻译": ("preset", "翻译"), "配置 温度 0.3": ("config", "温度 0.3"),
        "翻译 I love you": ("chat", "翻译 I love you"),
    }
    for text, want in cases.items():
        check(parse_subcommand(text) == want, f"识别 {text!r} -> {want[0]}")
    check(parse_subcommand("清空一下思路帮我看看") == ("chat", "清空一下思路帮我看看"),
          "「清空…」带后文当聊天，不会误清上下文")

    good = [("temperature", "0.5", 0.5), ("temperature", "2", 2.0), ("top_p", "1", 1.0),
            ("search", "开", True), ("search", "OFF", False), ("history_turns", "20", 20),
            ("max_tokens", "4096", 4096), ("model", "gpt-x", "gpt-x"), ("system", "你是猫娘", "你是猫娘")]
    for key, raw, want in good:
        check(_parse_value(key, raw) == want, f"取值 {key}={raw}")
    for key, raw in [("temperature", "3"), ("top_p", "0"), ("top_p", "1.5"), ("search", "也许"),
                     ("history_turns", "0"), ("history_turns", "60"), ("max_tokens", "1.5"),
                     ("temperature", "abc"), ("model", "a b"), ("model", "")]:
        try:
            _parse_value(key, raw)
            check(False, f"非法取值应报错 {key}={raw!r}")
        except ValueError:
            check(True, f"非法取值报错 {key}={raw!r}")

    check(split_answer("短回答") == ["短回答"], "短回答不分片")
    paras = [f"第{i}段" + "字" * 600 for i in range(5)]
    chunks = split_answer("\n\n".join(paras))
    check(all(len(c) <= MAX_CHUNK for c in chunks) and len(chunks) == 2,
          "多段落装箱：每片不超上限且尽量装满", [len(c) for c in chunks])
    check("\n\n".join(chunks) == "\n\n".join(paras), "分片拼接后内容不丢")

    big = "字" * 5000
    chunks = split_answer(big)
    check([len(c) for c in chunks] == [1900, 1900, 1200] and "".join(chunks) == big, "无段落超长硬切")

    fenced = "第一段\n\n```python\n" + "x = 1\n" * 400 + "```\n\n尾段"
    chunks = split_answer(fenced)
    check(len(chunks) > 1, "长代码块被分成多片", [len(c) for c in chunks])
    check(all(c.count("```") % 2 == 0 for c in chunks), "每片代码块围栏成对（不会渲染成半截代码）")
    check(chunks[1].startswith("```python\n"), "续片开头补回同语言的开围栏", chunks[1][:20])
    check(re.sub(r"```.*?\n|```", "", "\n".join(chunks), flags=re.S).replace("\n\n\n", "\n\n").count("x = 1") == 400,
          "补围栏不改变代码内容")

    indented = "   ```txt\n" + ("   " + "a" * 100 + "\n") * 30 + "   ```"
    chunks = split_answer(indented)
    check(len(chunks) > 1 and all(c.count("```") % 2 == 0 for c in chunks)
          and chunks[1].startswith("```txt\n"), "缩进的围栏同样被识别，续片补回同语言围栏")

    hard_code = "```python\n" + "x" * 9000 + "\n```"
    chunks = split_answer(hard_code)
    check(all(len(c) <= MAX_CHUNK for c in chunks), "超长代码行：补围栏后仍不超过分片上限",
          [len(c) for c in chunks])
    check(all(c.count("```") % 2 == 0 for c in chunks) and sum(c.count("x") for c in chunks) == 9000,
          "超长代码行：续片围栏配对且代码内容不丢")
    check(all(len(_md_to_text(c)) <= QQ_TEXT_MAX_CODEPOINTS for c in chunks),
          "超长代码行：纯文本降级后仍在 2000 码点内")
    unusual_fence = "```" + "l" * 4000 + "\ncontent\n```"
    chunks = split_answer(unusual_fence)
    check(all(len(c) <= MAX_CHUNK and c.count("```") % 2 == 0 for c in chunks),
          "超长围栏信息不被复制到每片，不会撑破长度上限", [len(c) for c in chunks])


# --------------------------------------------------------------------------
# [2] 存储层
# --------------------------------------------------------------------------
def store_checks(tmp: Path) -> None:
    print("\n[2] 存储层")
    db = str(tmp / "store.db")
    st = AiStore(db)
    s1 = st.ensure_current(OWNER)
    check(s1["name"] == "默认" and st.current(OWNER)["id"] == s1["id"], "首次使用自动建「默认」会话并设为当前")
    s2 = st.create(OWNER, "写作", preset="代码")
    st.set_current(OWNER, s2["id"])
    check(st.current(OWNER)["name"] == "写作", "切换当前会话")
    check([s["name"] for s in st.list_sessions(OWNER)] == ["默认", "写作"], "会话按创建顺序列出")
    check(st.list_sessions(STRANGER) == [], "会话按用户隔离")

    try:
        st.create(OWNER, "写作")
        check(False, "重名会话应被拒")
    except NameTaken:
        check(True, "重名会话被拒（同名索引）")
    try:
        st.rename(s1["id"], "写作")
        check(False, "改名成已有名字应被拒")
    except NameTaken:
        check(True, "改名成已有名字被拒")

    for i in range(3):
        st.append_pair(s2["id"], f"问{i}", f"答{i}")
    hist = st.history(s2["id"], 10)
    check([m["content"] for m in hist] == ["问0", "答0", "问1", "答1", "问2", "答2"], "消息按问答顺序入库")
    check([m["content"] for m in st.history(s2["id"], 2)] == ["问2", "答2"], "history 取最近 N 条且保持正序")
    check(st.history(s2["id"], 0) == [], "history 0 条为空")
    check(st.list_sessions(OWNER)[1]["msg_count"] == 6, "会话列表带消息条数")

    for i in range(KEEP_MESSAGES // 2 + 10):
        st.append_pair(s1["id"], "q", "a")
    check(len(st.history(s1["id"], 10_000)) == KEEP_MESSAGES, "超过保留上限时裁掉最早的消息")

    check(st.clear(s2["id"]) == 6 and st.history(s2["id"], 10) == [], "清空消息返回删除条数")
    check(st.get(s2["id"])["preset"] == "代码", "清空消息不丢预设")
    st.set_overrides(s2["id"], {"temperature": 0.1})
    st.set_preset(s2["id"], "翻译")
    again = st.get(s2["id"])
    check(again["overrides"] == {"temperature": 0.1} and again["preset"] == "翻译", "覆盖项以 JSON 存取")

    st.delete(s2["id"])
    check([s["name"] for s in st.list_sessions(OWNER)] == ["默认"], "删除会话")
    try:
        st.append_pair(s2["id"], "已删除会话的旧问题", "迟到回答")
        check(False, "已删除会话不能被迟到回答回写")
    except ValueError:
        check(st.history(s2["id"], 10) == [], "已删除会话拒绝迟到写入，不留下孤儿消息")
    st.set_current(OWNER, 99999)  # 指针悬空（会话被外部删掉）
    check(st.current(OWNER) is None, "悬空指针返回 None")
    back = st.ensure_current(OWNER)
    check(back["id"] == s1["id"], "指针悬空时回落到已有的「默认」会话")
    st.close()

    reopened = AiStore(db)
    check([s["name"] for s in reopened.list_sessions(OWNER)] == ["默认"] and
          reopened.current(OWNER)["id"] == s1["id"], "重开连接后数据仍在")
    reopened.close()


# --------------------------------------------------------------------------
# 夹具：真实 PluginCtx + 假调度器 + 假模型接口
# --------------------------------------------------------------------------
class FakeDisp:
    def __init__(self) -> None:
        self.sent: list = []

    async def submit(self, n, wait=False, dedup=True):
        self.sent.append(n)
        return {"queued": True, "event_id": n.event_id, "targets": ["qq:me"]}


def build(tmp: Path, handler=None, **cfg_over) -> tuple[PluginCtx, ai_mod.AiPlugin, FakeDisp, list]:
    calls: list[dict] = []

    async def default_handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return ok_answer()

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler or default_handler))
    cfg = _dd({"enabled": True, "api_base": "https://llm.example/v1", "api_key": "sk-test",
               "model": "m1", "allow_openids": [OWNER], "hint_seconds": 999, **cfg_over}, AiCfg)
    disp = FakeDisp()
    ctx = PluginCtx(app=None, cfg=None, db_path=str(tmp / "ai.db"), disp=disp, hub=None, client=client)
    ctx.cfg = SimpleNamespace(ai=cfg)
    setup(ctx)
    plg = ctx.event_listeners[0].__self__
    return ctx, plg, disp, calls


def texts(disp: FakeDisp) -> list[str]:
    """提取原回答供交互断言；卡片标题与元数据另有独立断言。"""
    result = []
    for n in disp.sent:
        text = n.body or (n.markdown or {}).get("content", "")
        if not n.body and text.startswith("# 🐳 AI "):
            text = text.split("\n\n", 2)[2].rsplit("\n\n会话：", 1)[0]
            if text.startswith("问题："):
                text = text.split("\n\n", 1)[1]
        result.append(text)
    return result


async def say(ctx: PluginCtx, plg: ai_mod.AiPlugin, text: str, who: str = OWNER, msg_id: str = "M1") -> None:
    disp = ctx.disp
    disp.sent.clear()
    await ctx.dispatch_event("C2C_MESSAGE_CREATE",
                             {"content": text, "author": {"user_openid": who}, "id": msg_id})
    await plg.wait()


# --------------------------------------------------------------------------
# [3] 触发门控
# --------------------------------------------------------------------------
async def trigger_checks(tmp: Path) -> None:
    print("\n[3] 触发门控")
    ctx, plg, disp, calls = build(tmp)
    for label, text in (("#AI 你好（总线）", "#AI 你好"), ("#ai 你好（别名）", "#ai 你好"),
                        ("AI 你好（无前缀）", "AI 你好"), ("ai今天几号", "ai今天几号"),
                        ("#AI你好（不留空格）", "#AI你好"), ("/ai讲个笑话（不留空格）", "/ai讲个笑话")):
        await say(ctx, plg, text)
        check(len(calls) == 1 and len(texts(disp)) == 1 and texts(disp)[0] == "这是回答",
              f"{label}：触发一次问答", texts(disp))
        calls.clear()
    check([c for c in ctx._commands if c.name == "AI"][0].aliases == ("ai",), "ai 注册为 AI 的别名")
    for dup in ("AI", "ai"):
        try:
            ctx.add_command(dup, plg.cmd)
            check(False, f"与已有名字/别名撞车的注册应被拒：{dup}")
        except ValueError:
            check(True, f"与已有名字/别名撞车的注册应被拒：{dup}")
    overview = ctx.help_text()
    check(overview.count("#AI ") == 1 and "#ai" not in overview, "#帮助 总览只列一次 AI", overview)

    for text in ("airplane 是飞机", "今天AI很火", "AI2 不是指令", "提醒 30分钟后 喝水"):
        await say(ctx, plg, text)
        check(calls == [] and disp.sent == [], f"不触发：{text!r}")
    await say(ctx, plg, "随便聊聊")
    check(calls == [] and disp.sent == [], "不带 AI 开头的普通消息不触发")

    for text in ("AI 你好", "AI 配置", "AI 新会话 x", "AI 会话"):
        await say(ctx, plg, text, who=STRANGER)
        check(calls == [] and disp.sent == [], f"非准入用户完全静默：{text!r}")
    # 帮助也必须进入 AI 处理器检查白名单，不允许框架 usage 快捷路径绕过准入。
    for text in ("#AI", "#ai", "#AI 帮助", "#ai help", "#AI 你好", "#AI 新会话 x"):
        await say(ctx, plg, text, who=STRANGER)
        check(calls == [] and disp.sent == [],
              f"非准入用户带前缀也完全静默：{text!r}", texts(disp))
    check(await plg._db(plg.store.list_sessions, STRANGER) == [], "非准入用户不会被建会话")

    await say(ctx, plg, "#AI")
    check(len(disp.sent) == 1 and "AI 聊天" in disp.sent[0].body and "新会话" in disp.sent[0].body,
          "#AI 空参数：回用法详情")
    await say(ctx, plg, "AI")
    check(len(disp.sent) == 1 and "新会话" in disp.sent[0].body, "无前缀 AI：回用法详情")
    await say(ctx, plg, "#AI 帮助")
    check(len(disp.sent) == 1 and "新会话" in disp.sent[0].body, "#AI 帮助：回用法详情")
    check(calls == [], "以上都不调用模型")
    await plg.stop()


# --------------------------------------------------------------------------
# [4] 子命令全流程
# --------------------------------------------------------------------------
async def subcommand_checks(tmp: Path) -> None:
    print("\n[4] 子命令全流程")
    db_dir = Path(tempfile.mkdtemp(prefix="ai-sub-"))
    ctx, plg, disp, calls = build(db_dir)

    await say(ctx, plg, "AI 会话")
    check(texts(disp) == ["📚 会话（1 个，* 为当前）：\n* 1. 默认 · 预设 无 · 0 条"], "首次查会话：自动建默认会话",
          texts(disp))
    await say(ctx, plg, "AI 新会话 写作")
    check(texts(disp) == ["✅ 已新建并切换到会话 「写作」预设 无 · 0 条消息"], "新建并切换", texts(disp))
    await say(ctx, plg, "AI 新会话")
    check("会话3" in texts(disp)[0], "不给名字时自动起名", texts(disp))
    await say(ctx, plg, "AI 新会话 写作")
    check(texts(disp)[0].startswith("❌") and "占用" in texts(disp)[0], "重名报错", texts(disp))
    await say(ctx, plg, "AI 新会话 123")
    check("纯数字" in texts(disp)[0], "纯数字名字报错", texts(disp))
    await say(ctx, plg, "AI 新会话 " + "长" * 21)
    check("1-20" in texts(disp)[0], "名字超长报错", texts(disp))

    await say(ctx, plg, "AI 预设")
    for name in ("通用", "翻译", "代码", "总结"):
        check(name in texts(disp)[0], f"预设列表含内置「{name}」")
    preset_rows = texts(disp)[0].splitlines()[1:-1]
    check(preset_rows[0].startswith("  通用") and not any(r.startswith("*") for r in preset_rows),
          "未设预设时列表里没有当前标记", preset_rows)
    await say(ctx, plg, "AI 预设 代码")
    check("已切换到预设「代码」" in texts(disp)[0], "切换预设", texts(disp))
    await say(ctx, plg, "AI 预设")
    check(texts(disp)[0].splitlines()[3].startswith("* 代码"), "切换后列表标出当前预设", texts(disp))
    await say(ctx, plg, "AI 预设 不存在")
    check(texts(disp)[0].startswith("❌ 没有预设"), "未知预设报错", texts(disp))

    await say(ctx, plg, "AI 配置")
    cfg_text = texts(disp)[0]
    check("预设：代码" in cfg_text and "模型：m1" in cfg_text and "温度：0.2" in cfg_text
          and "联网搜索：关" in cfg_text and "上下文：12 条" in cfg_text, "查看配置反映预设与全局默认", cfg_text)
    await say(ctx, plg, "AI 配置 温度 1.5")
    check("「温度」已设为：1.5" in texts(disp)[0], "改温度", texts(disp))
    await say(ctx, plg, "AI 配置 联网 开")
    check("「联网」已设为：开" in texts(disp)[0], "开联网", texts(disp))
    await say(ctx, plg, "AI 模型 m2")
    check("「模型」已设为：m2" in texts(disp)[0], "改模型", texts(disp))
    await say(ctx, plg, "AI 配置")
    check("温度：1.5" in texts(disp)[0] and "联网搜索：开" in texts(disp)[0] and "模型：m2" in texts(disp)[0],
          "会话覆盖优先于预设与全局", texts(disp))
    await say(ctx, plg, "AI 模型")
    check("当前模型：m2" in texts(disp)[0], "查模型", texts(disp))
    await say(ctx, plg, "AI 联网")
    check("联网搜索：开" in texts(disp)[0], "查联网状态", texts(disp))
    await say(ctx, plg, "AI 配置 温度 默认")
    await say(ctx, plg, "AI 配置")
    check("温度：0.2" in texts(disp)[0], "值写「默认」恢复成预设值", texts(disp))
    for cmd, frag in (("AI 配置 温度 9", "0-2"), ("AI 配置 随便 1", "不支持的配置项"),
                      ("AI 配置 温度", "缺少数值"), ("AI 联网 也许", "开 / 关"),
                      ("AI 切换 不存在", "没找到会话"), ("AI 切换", "用法"), ("AI 删除", "用法"),
                      ("AI 删除 99", "没找到会话")):
        await say(ctx, plg, cmd)
        check(texts(disp)[0].startswith("❌") and frag in texts(disp)[0], f"参数错误有提示：{cmd}", texts(disp))
    await say(ctx, plg, "AI 配置 重置")
    await say(ctx, plg, "AI 配置")
    check("模型：m1" in texts(disp)[0] and "联网搜索：关" in texts(disp)[0], "重置覆盖后回到预设", texts(disp))

    await say(ctx, plg, "AI 问个问题")
    await say(ctx, plg, "AI 再问一个")
    await say(ctx, plg, "AI 会话")
    check("* 3. 会话3 · 预设 代码 · 4 条" in texts(disp)[0], "列表标出当前会话与消息数", texts(disp))
    await say(ctx, plg, "AI 会话 默认")
    check(texts(disp)[0] == "📚 会话（1 个，* 为当前）：\n  1. 默认 · 预设 无 · 0 条", "会话列表可按名字筛选", texts(disp))

    await say(ctx, plg, "AI 重命名 起名")
    check("「会话3」已改名为「起名」" in texts(disp)[0], "给当前会话改名", texts(disp))
    await say(ctx, plg, "AI 重命名 默认 大本营")
    check("「默认」已改名为「大本营」" in texts(disp)[0], "改指定会话的名字", texts(disp))
    await say(ctx, plg, "AI 重命名 写作")
    check("占用" in texts(disp)[0], "改成已有名字被拒", texts(disp))

    await say(ctx, plg, "AI 切换 2")
    check("已切换到会话 「写作」" in texts(disp)[0], "按序号切换", texts(disp))
    await say(ctx, plg, "AI 切换 起名")
    check("已切换到会话 「起名」" in texts(disp)[0], "按名字切换", texts(disp))
    await say(ctx, plg, "AI 清空")
    check("已清空会话「起名」的 4 条消息（预设与配置保留）" in texts(disp)[0], "清空当前会话", texts(disp))
    await say(ctx, plg, "AI 会话")
    check("* 3. 起名 · 预设 代码 · 0 条" in texts(disp)[0], "清空后条数归零、预设仍在", texts(disp))

    await say(ctx, plg, "AI 删除 起名")  # 删的是当前会话
    check("已删除会话「起名」" in texts(disp)[0] and "当前会话切到" in texts(disp)[0], "删除当前会话后自动切走", texts(disp))
    await say(ctx, plg, "AI 删除 写作")
    await say(ctx, plg, "AI 删除 1")
    check("至少保留一个会话" in texts(disp)[0], "最后一个会话不能删", texts(disp))
    check([c["messages"][-1]["content"] for c in calls] == ["问个问题", "再问一个"],
          "除两次有意提问外，子命令全程不调用模型", [c["messages"][-1]["content"] for c in calls])

    # 重建插件（模拟重启）：会话、预设、覆盖、当前指针都还在
    await say(ctx, plg, "AI 新会话 恢复")
    await say(ctx, plg, "AI 配置 温度 0.9")
    await plg.stop()
    ctx2, plg2, disp2, _ = build(db_dir)
    await say(ctx2, plg2, "AI 配置")
    check("会话「恢复」当前配置" in texts(disp2)[0] and "温度：0.9" in texts(disp2)[0],
          "重建插件后会话、覆盖与当前指针仍在", texts(disp2))
    await plg2.stop()

    # 自定义预设：覆盖内置 + 新增
    tmp3 = Path(tempfile.mkdtemp(prefix="ai-pre-"))
    ctx3, plg3, disp3, _ = build(tmp3, presets={"翻译": {"desc": "只译日", "system": "译成日文"},
                                                "猫娘": {"system": "喵"}})
    await say(ctx3, plg3, "AI 预设")
    check("只译日" in texts(disp3)[0] and "猫娘" in texts(disp3)[0] and "通用" in texts(disp3)[0],
          "自定义预设覆盖同名内置并追加新预设", texts(disp3))
    await plg3.stop()


# --------------------------------------------------------------------------
# [5] 聊天
# --------------------------------------------------------------------------
async def chat_checks(tmp: Path) -> None:
    print("\n[5] 聊天：请求体 / 分片投递 / 失败 / 并发")
    ctx, plg, disp, calls = build(tmp, search_body=SEARCH_BODY)
    await say(ctx, plg, "AI 你好", msg_id="MSG-IN-1")
    body = calls[0]
    check(calls[0].get("model") == "m1" and calls[0].get("temperature") == 0.7
          and calls[0].get("stream") is False and "tools" not in body, "请求体：模型 / 温度 / 非流式，未联网不带 tools", body)
    msgs = body["messages"]
    check(msgs[0]["role"] == "system" and msgs[0]["content"].startswith("你是一个简洁、准确、友好的中文助手。")
          and "当前时间：" in msgs[0]["content"] and "东八区" in msgs[0]["content"], "系统提示 = 默认设定 + 当前时间", msgs[0])
    check(msgs[-1] == {"role": "user", "content": "你好"} and len(msgs) == 2, "首问：系统提示 + 用户问题", msgs)
    n = disp.sent[0]
    md = (n.markdown or {}).get("content", "")
    check(md.startswith("# 🐳 AI ✅ ") and "\n\n# 默认\n\n问题：你好\n\n这是回答\n\n会话：" in md
          and "回复 1/1" in md and n.title == "" and n.body == "",
          "回答以鲸鱼卡投递，问题、完整回答与分段信息均保留", n)
    check(n.meta.get("passive", {}).get("msg_id") == "MSG-IN-1", "回答带被动回复参数（不占主动消息配额）", n.meta)
    check(n.meta.get("via") == "ai-chat" and n.source == "bot", "来源标记 ai-chat", n.meta)
    sess = await plg._current(OWNER)
    check([m["content"] for m in await plg._db(plg.store.history, sess["id"], 10)] == ["你好", "这是回答"],
          "问答成对入库")

    await say(ctx, plg, "AI 第二问")
    msgs = calls[-1]["messages"]
    check([m["role"] for m in msgs] == ["system", "user", "assistant", "user"], "第二问带上文", [m["role"] for m in msgs])
    await say(ctx, plg, "AI 第三问")
    msgs = calls[-1]["messages"]
    check(len(msgs) == 6 and msgs[1]["content"] == "你好", "多轮后携带全部近况（未超 history_turns）", len(msgs))

    await say(ctx, plg, "AI 配置 上下文 2")
    await say(ctx, plg, "AI 第四问")
    msgs = calls[-1]["messages"]
    check(len(msgs) == 4 and msgs[1]["content"] == "第三问" and msgs[2]["content"] == "这是回答",
          "history_turns=2：只带最近 2 条 + 新问题", [m["content"] for m in msgs])

    await say(ctx, plg, "AI 预设 翻译")
    await say(ctx, plg, "AI hello")
    body = calls[-1]
    check(body["temperature"] == 0.3 and "译成地道的中文" in body["messages"][0]["content"],
          "预设生效：系统提示与温度来自预设", body["messages"][0]["content"][:40])
    await say(ctx, plg, "AI 配置 温度 1.1")
    await say(ctx, plg, "AI hello")
    check(calls[-1]["temperature"] == 1.1, "会话覆盖优先于预设")
    await say(ctx, plg, "AI 联网 开")
    await say(ctx, plg, "AI 搜一下")
    check(calls[-1].get("tools") == SEARCH_BODY["tools"], "联网开启：search_body 并入请求体", calls[-1].get("tools"))
    await say(ctx, plg, "AI 联网 关")
    await say(ctx, plg, "AI 搜一下")
    check("tools" not in calls[-1], "联网关闭：不带 search_body")
    check(calls[0].get("max_tokens") is None and "max_tokens" not in calls[0], "未配置的可选项不出现在请求体")

    # 请求头与地址
    seen = {}

    async def capture(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"] = str(request.url), request.headers.get("authorization")
        return ok_answer()
    tmp_h = Path(tempfile.mkdtemp(prefix="ai-hdr-"))
    ctx_h, plg_h, _, _ = build(tmp_h, handler=capture, api_base="https://llm.example/v1/", api_key="  sk-space  ")
    await say(ctx_h, plg_h, "AI hi")
    check(seen["url"] == API and seen["auth"] == "Bearer sk-space", "地址拼接 /chat/completions，密钥去空白后做 Bearer", seen)
    await plg_h.stop()
    ctx_h, plg_h, _, _ = build(tmp_h, handler=capture, api_key="")
    await say(ctx_h, plg_h, "AI hi")
    check(seen["auth"] is None, "无密钥时不带 Authorization（本地推理服务）", seen)
    await plg_h.stop()
    ctx_h, plg_h, _, _ = build(tmp_h, handler=capture, api_base="https://llm.example/v1/chat/completions")
    await say(ctx_h, plg_h, "AI hi")
    check(seen["url"] == API, "api_base 直接给到 chat/completions 时不重复拼接", seen)
    await plg_h.stop()

    # 分片投递
    long_answer = "\n\n".join(f"要点{i}" + "字" * 700 for i in range(6))  # 约 4200 字
    tmp_l = Path(tempfile.mkdtemp(prefix="ai-long-"))

    async def long_handler(request: httpx.Request) -> httpx.Response:
        return ok_answer(long_answer)
    ctx_l, plg_l, disp_l, _ = build(tmp_l, handler=long_handler)
    await say(ctx_l, plg_l, "AI 长回答", msg_id="MSG-LONG")
    parts = [n for n in disp_l.sent]
    check(len(parts) == 3, "长回答按段落分成多片", len(parts))
    check(all((n.markdown or {}).get("content") and len(n.markdown["content"]) < 2000 for n in parts),
          "每片都低于纯文本上限（降级后也不截断）", [len((n.markdown or {}).get("content", "")) for n in parts])
    check([n.meta.get("part") for n in parts] == ["1/3", "2/3", "3/3"], "分片带序号标记")
    check(all(n.meta.get("passive", {}).get("msg_id") == "MSG-LONG" for n in parts), "每片都带被动回复参数")
    sess = await plg_l._current(OWNER)
    hist = await plg_l._db(plg_l.store.history, sess["id"], 10)
    check(len(hist) == 2 and hist[1]["content"] == long_answer, "入库的是完整回答（不分片）")
    await plg_l.stop()

    # 失败：不留半轮、释放占用
    fails = [httpx.Response(500, json={"error": {"message": "server exploded"}}),
             httpx.Response(401, json={"message": "bad key"}),
             httpx.Response(429, text="rate limited"),
             httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
             httpx.Response(200, json={"choices": []}),
             httpx.Response(200, text="<html>not json</html>")]
    want = ["AI 接口返回 500：server exploded", "AI 接口返回 401：bad key", "AI 接口返回 429：rate limited",
            "AI 返回了空内容", "AI 没有返回内容", "AI 接口返回了无法解析的内容"]
    tmp_f = Path(tempfile.mkdtemp(prefix="ai-fail-"))
    queue: list = list(fails)

    async def fail_handler(request: httpx.Request) -> httpx.Response:
        return queue.pop(0)
    ctx_f, plg_f, disp_f, calls_f = build(tmp_f, handler=fail_handler)
    for i, frag in enumerate(want):
        await say(ctx_f, plg_f, f"AI 第{i}问")
        check(len(disp_f.sent) == 1 and disp_f.sent[0].body.startswith("❌ ") and frag in disp_f.sent[0].body
              and "sk-test" not in disp_f.sent[0].body
              and (disp_f.sent[0].markdown or {}).get("content", "").startswith("# 🐳 AI ❌ ")
              and "sk-test" not in (disp_f.sent[0].markdown or {}).get("content", ""),
              f"失败提示可读且不含密钥：{frag}", texts(disp_f))
    sess = await plg_f._current(OWNER)
    check(await plg_f._db(plg_f.store.history, sess["id"], 10) == [], "全部失败：上下文里不留没有回答的提问")
    check(not plg_f._busy and plg_f.counters["failed"] == len(want), "失败后释放占用，计数正确", plg_f.counters)
    await plg_f.stop()

    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")
    ctx_t, plg_t, disp_t, _ = build(tmp_f, handler=timeout_handler, timeout=7)
    await say(ctx_t, plg_t, "AI 会超时吗")
    check(texts(disp_t) == ["❌ AI 响应超时（7 秒），请稍后重试"], "超时提示", texts(disp_t))
    await plg_t.stop()

    async def net_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")
    ctx_n, plg_n, disp_n, _ = build(tmp_f, handler=net_handler)
    await say(ctx_n, plg_n, "AI 会断网吗")
    check(texts(disp_n) == ["❌ 连接 AI 接口失败：ConnectError"], "网络错误提示（不带底层细节）", texts(disp_n))
    await plg_n.stop()

    # 并发互斥 + 思考提示
    hits: list[float] = []

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        hits.append(time.time())
        await asyncio.sleep(0.4)
        return ok_answer("慢回答")
    tmp_s = Path(tempfile.mkdtemp(prefix="ai-slow-"))
    ctx_s, plg_s, disp_s, _ = build(tmp_s, handler=slow_handler, hint_seconds=0.05)
    disp_s.sent.clear()
    await ctx_s.dispatch_event("C2C_MESSAGE_CREATE",
                               {"content": "AI 慢问题", "author": {"user_openid": OWNER}, "id": "S1"})
    t0 = time.time()
    await ctx_s.dispatch_event("C2C_MESSAGE_CREATE",
                               {"content": "AI 插队", "author": {"user_openid": OWNER}, "id": "S2"})
    check(time.time() - t0 < 0.2, "提问立刻返回，不阻塞事件分发（模型还在后台跑）")
    await plg_s.wait()
    seq = texts(disp_s)
    check(seq.count("⏳ 上一条还在回答中，等它回完再问") == 1, "同一用户上一条没回完：提示稍候", seq)
    check(len(hits) == 1, "被拒的那条没有调用模型")
    check(len(seq) == 3 and seq.index("⏳ 还在思考…") < seq.index("慢回答") and seq[-1] == "慢回答",
          "先发思考提示，再发回答", seq)
    check(not plg_s._busy, "回答完成后释放占用")
    info = plg_s.info()
    check(info["asked"] == 1 and info["answered"] == 1 and "ai" in ctx_s.stats_providers,
          "观测段：调用计数已登记到 /_stats", info)
    await plg_s.stop()

    # 未配置模型 / 问题过长
    ctx_u, plg_u, disp_u, calls_u = build(Path(tempfile.mkdtemp(prefix="ai-nomodel-")), model="")
    await say(ctx_u, plg_u, "AI 你好")
    check("还没配置模型" in texts(disp_u)[0] and calls_u == [], "未配置模型：给出配置提示，不调用接口", texts(disp_u))
    await say(ctx_u, plg_u, "AI 模型 临时模型")
    await say(ctx_u, plg_u, "AI 你好")
    check(calls_u and calls_u[-1]["model"] == "临时模型", "用 AI 模型 指定后即可提问")
    await say(ctx_u, plg_u, "AI " + "长" * 4001)
    check("问题太长" in texts(disp_u)[0] and len(calls_u) == 1, "问题过长被拒", texts(disp_u))
    await plg_u.stop()

    ctx_empty, plg_empty, disp_empty, calls_empty = build(
        Path(tempfile.mkdtemp(prefix="ai-noallow-")), allow_openids=[])
    await say(ctx_empty, plg_empty, "AI 你好")
    check(disp_empty.sent == [] and calls_empty == [], "准入名单为空：任何人都不能用")
    await plg_empty.stop()

    # 多段正文 / 旧式 text 字段 / 推理内容兜底
    shapes = [
        ({"choices": [{"message": {"content": [{"type": "text", "text": "分段"}, {"type": "text", "text": "正文"}]}}]}, "分段正文"),
        ({"choices": [{"text": "旧式补全"}]}, "旧式补全"),
        ({"choices": [{"message": {"content": "", "reasoning_content": "只有推理"}}]}, "只有推理"),
    ]
    for payload, want_text in shapes:
        resp = httpx.Response(200, json=payload)

        async def shape_handler(request: httpx.Request, _r=resp) -> httpx.Response:
            return _r
        ctx_x, plg_x, disp_x, _ = build(Path(tempfile.mkdtemp(prefix="ai-shape-")), handler=shape_handler)
        await say(ctx_x, plg_x, "AI hi")
        check(texts(disp_x) == [want_text], f"兼容响应形态：{want_text}", texts(disp_x))
        await plg_x.stop()

    await plg.stop()


async def boundary_checks() -> None:
    print("\n[6] 边界回归：竞争 / 密钥脱敏 / 入队失败 / 取消")

    # 慢请求的回答还会使用原 session_id；清空/删除必须等这轮结束后再执行。
    started, release = asyncio.Event(), asyncio.Event()

    async def held_answer(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return ok_answer("迟到回答")

    ctx, plg, disp, _ = build(Path(tempfile.mkdtemp(prefix="ai-race-")), handler=held_answer)
    await say(ctx, plg, "AI 会话")
    await say(ctx, plg, "AI 新会话 临时")
    sess = await plg._current(OWNER)
    event = {"content": "AI 慢问题", "author": {"user_openid": OWNER}, "id": "RACE"}
    await ctx.dispatch_event("C2C_MESSAGE_CREATE", event)
    await asyncio.wait_for(started.wait(), timeout=2)
    for command in ("AI 清空", "AI 删除 临时"):
        await ctx.dispatch_event("C2C_MESSAGE_CREATE", {**event, "content": command})
        check("等它回完再清空或删除" in texts(disp)[-1] and plg.store.get(sess["id"]) is not None,
              f"在飞期间拒绝破坏性命令：{command}", texts(disp))
    release.set()
    await plg.wait()
    check([m["content"] for m in plg.store.history(sess["id"], 10)] == ["慢问题", "迟到回答"],
          "在飞请求只保存到仍存在的原会话")
    await say(ctx, plg, "AI 清空")
    check(plg.store.history(sess["id"], 10) == [], "问答完成后可清空，旧回答不会再次回写")
    await say(ctx, plg, "AI 删除 临时")
    check(plg.store.get(sess["id"]) is None and plg.store.history(sess["id"], 10) == [],
          "问答完成后可删除，不残留会话消息")

    # QQWS 按序分发，其他本地调用仍可能并发；两个读改写不得覆盖对方的配置项。
    await asyncio.gather(plg.handle("config temperature 0.1", event, time.time()),
                         plg.handle("config top_p 0.9", event, time.time()))
    sess = await plg._current(OWNER)
    check(sess["overrides"] == {"temperature": 0.1, "top_p": 0.9},
          "同用户并发修改不同配置项不丢更新", sess["overrides"])
    await plg.stop()
    await ctx.client.aclose()

    # 供应商错误不可信；验证各回显分支，且密钥跨截断边界时也不泄漏前缀。
    secret = "sk-local-private-redaction-check"
    errors = [
        ("error.message", httpx.Response(401, json={"error": {"message": f"bad key: {secret}"}})),
        ("error 字符串", httpx.Response(401, json={"error": f"bad key: {secret}"})),
        ("message", httpx.Response(400, json={"message": f"bad key: {secret}"})),
        ("纯文本", httpx.Response(429, text=f"Authorization: Bearer {secret}")),
        ("列表响应", httpx.Response(500, json=["bad key", secret])),
        ("未知字段", httpx.Response(500, json={"debug_key": secret})),
        ("缺少 choices", httpx.Response(200, json={"debug_key": secret})),
        ("choices 错型", httpx.Response(200, json={"choices": "bad", "key": secret})),
        ("HTTP 截断边界", httpx.Response(401, json={"message": "z" * 195 + secret})),
        ("缺 choices 截断边界", httpx.Response(200, json={"debug": "z" * 140 + secret})),
    ]
    for label, response in errors:
        async def echo_error(request: httpx.Request, _response=response) -> httpx.Response:
            return _response

        ctx_e, plg_e, disp_e, _ = build(Path(tempfile.mkdtemp(prefix="ai-redact-")),
                                       handler=echo_error, api_key=f"  {secret}  ")
        await say(ctx_e, plg_e, "AI test")
        visible = "\n".join(texts(disp_e))
        check(visible.startswith("❌ ") and secret not in visible and "sk-local" not in visible,
              f"供应商回显密钥已脱敏：{label}", visible)
        check(plg_e.counters["failed"] == 1 and not plg_e._busy,
              f"错误后计数与占用正确：{label}", plg_e.counters)
        await plg_e.stop()
        await ctx_e.client.aclose()

    async def many_parts(request: httpx.Request) -> httpx.Response:
        return ok_answer("字" * 5000)

    for mode, fail_at in (("抛出 SubmitError", 2), ("中间件丢弃第二片", 2), ("首片即被丢弃", 1)):
        ctx_p, plg_p, disp_p, _ = build(Path(tempfile.mkdtemp(prefix="ai-partial-")), handler=many_parts)
        attempts = 0
        original_submit = disp_p.submit

        async def reject_part(n, wait=False, dedup=True):
            nonlocal attempts
            if n.markdown:
                attempts += 1
                if attempts == fail_at:
                    if mode == "抛出 SubmitError":
                        raise SubmitError(429, "local test rejection")
                    return {"queued": False, "dropped": True}
            return await original_submit(n, wait=wait, dedup=dedup)

        disp_p.submit = reject_part
        await say(ctx_p, plg_p, "AI 长回答")
        sess = await plg_p._current(OWNER)
        check(attempts == fail_at and len(disp_p.sent) == fail_at - 1,
              f"分片未入队后停止后续投递：{mode}", (attempts, len(disp_p.sent)))
        check(plg_p.store.history(sess["id"], 10) == [], f"不完整入队的整轮不写历史：{mode}")
        check(plg_p.counters == {"asked": 1, "answered": 0, "failed": 1} and not plg_p._busy,
              f"入队失败不计为成功且释放占用：{mode}", plg_p.counters)
        await plg_p.stop()
        await ctx_p.client.aclose()

    # 优雅退出应取消底层模型请求，并回收请求子任务而非仅释放 busy。
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def cancellable(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    ctx_c, plg_c, disp_c, _ = build(Path(tempfile.mkdtemp(prefix="ai-cancel-")), handler=cancellable)
    await ctx_c.dispatch_event("C2C_MESSAGE_CREATE", event)
    await asyncio.wait_for(started.wait(), timeout=2)
    await plg_c.stop()
    check(cancelled.is_set() and not plg_c._tasks and not plg_c._busy and not disp_c.sent,
          "停止插件取消并回收模型请求，不发送迟到回答")
    reopened = AiStore(ctx_c.db_path)
    check(reopened.totals()["messages"] == 0, "取消中的问答不落盘")
    reopened.close()
    await ctx_c.client.aclose()

    # asyncio.to_thread 被取消后线程仍继续运行；不得提前释放单连接的互斥锁。
    ctx_d, plg_d, _, _ = build(Path(tempfile.mkdtemp(prefix="ai-db-cancel-")))
    worker_started, worker_release = threading.Event(), threading.Event()
    order = []

    def blocked_write():
        worker_started.set()
        if not worker_release.wait(timeout=5):
            raise TimeoutError("local test worker release timed out")
        order.append("first")

    first = asyncio.create_task(plg_d._db(blocked_write))
    check(await asyncio.to_thread(worker_started.wait, 2), "数据库取消测试：线程已启动")
    first.cancel()
    await asyncio.sleep(0)
    second = asyncio.create_task(plg_d._db(lambda: order.append("second")))
    await asyncio.sleep(0)
    try:
        check(not first.done() and not second.done(), "数据库等待方取消后，后续操作仍等原线程结束")
    finally:
        worker_release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
    check(isinstance(results[0], asyncio.CancelledError) and order == ["first", "second"],
          "线程结束后再传播取消，单连接操作保持串行", order)
    await plg_d.stop()
    await ctx_d.client.aclose()


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="noti-ai-"))
    pure_checks()
    store_checks(tmp)
    await trigger_checks(Path(tempfile.mkdtemp(prefix="ai-trig-")))
    await subcommand_checks(tmp)
    await chat_checks(tmp)
    await boundary_checks()
    print("\n" + "=" * 54)
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}): " + "; ".join(FAILURES))
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
