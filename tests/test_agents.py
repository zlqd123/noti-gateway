"""agents 插件（通知中间件）测试：静默/模板回归 + MD 卡片 + targets 的 markdown 降级兜底。

覆盖三层：
1. AgentProcessor：MD 卡片组装（标题/正文/字段/页脚/级别图标/3000 码点截断）、
   不套卡片的情形（开关关闭 / 来源不符 / 自带 markdown、ark、raw_qq、富媒体）、
   模板先于卡片生效、静默时段仍生效（全天窗口，确定性）
2. targets._send_special：平台拒绝 markdown 时自动降级纯文本（HTTP 400 与
   HTTP 200 + body.code 两种失败形态）、降级恒为 msg_type=0、仅 markdown 的通知
   用卡片正文当文本并按 2000 码点截断、ark/模板消息/无关 400/可重试错误不降级
3. 出站观察者：卡片成功记 markdown，降级后恰好记一条 text

QQ 侧用 httpx.MockTransport，不联网、不需要凭证。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import (  # noqa: E402
    AgentsCfg, AuthCfg, Config, DedupCfg, DispatchCfg, LimitsCfg, QQCfg,
    RouteCfg, ServerCfg, TargetCfg,
)
from noti_gateway.models import Notification  # noqa: E402
from noti_gateway.plugins.agents import (  # noqa: E402
    MD_CARD_MAX_CODEPOINTS,
    AgentProcessor,
    _md_card,
)
from noti_gateway import targets as T  # noqa: E402

FAILURES: list[str] = []


def check(cond: bool, name: str) -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")
    if not cond:
        FAILURES.append(name)


# --------------------------------------------------------------------------
# [1] 中间件：MD 卡片
# --------------------------------------------------------------------------
def proc(cfg: AgentsCfg) -> AgentProcessor:
    return AgentProcessor(cfg, hub=None)


BASE = AgentsCfg(sources=["zcode", "opencode"], md_card=True)


async def middleware_checks() -> None:
    print("\n[1] MD 卡片组装")
    n = await proc(BASE).process(
        Notification(source="zcode", level="info", title="构建完成", body="耗时 3m",
                     fields={"分支": "main", "提交": "abc1234"}))
    md = (n.markdown or {}).get("content", "")
    check(md.startswith("# 🆉 ZCode ✅ ") and "\n\n# 构建完成\n\n" in md,
          "正式平台与任务标题 + info 图标")
    check("\n\n耗时 3m\n" in md, "正文原样")
    check("分支：main" in md and "提交：abc1234" in md and "> " not in md, "字段为普通文本行")
    check("*zcode · " not in md, "正式卡片不追加来源页脚")
    check(n.title == "构建完成" and n.body == "耗时 3m", "套卡片不改写标题/正文（降级仍可用）")

    for level, icon in (("warn", "❓"), ("error", "❌")):
        n = await proc(BASE).process(Notification(source="zcode", level=level, title="x"))
        check((n.markdown or {}).get("content", "").startswith(f"# 🆉 ZCode {icon} "), f"{level} 级图标 {icon}")

    card = _md_card(Notification(source="ci", title="t", body="B" * 5000))
    check(len(card) == MD_CARD_MAX_CODEPOINTS and card.endswith("…"), "超 3000 码点截断并加省略号")

    long_field = _md_card(Notification(source="ci", title="t", fields={"日志": "x" * 300}))
    check("> 日志：" + "x" * 120 + "…" in long_field and "x" * 121 not in long_field, "字段值截断到 120 字")

    print("\n[2] 不套卡片的情形")
    n = await proc(AgentsCfg(sources=["zcode"])).process(  # md_card 缺省 False
        Notification(source="zcode", title="t"))
    check(n.markdown is None, "md_card 缺省关闭：不套卡片")

    other = Notification(source="ci", title="无关来源")
    check(await proc(BASE).process(other) is other and other.markdown is None, "来源不在 sources：原样通过")

    n = await proc(AgentsCfg(sources=["zcode", "opencode"], md_card=True,
                             md_card_sources=["zcode"])).process(
        Notification(source="opencode", title="t"))
    check(n.markdown is None, "md_card_sources 收窄：其余来源不套")

    own = {"markdown": {"content": "自带"}}
    n = await proc(BASE).process(Notification(source="zcode", title="t", **own))
    check(n.markdown == own["markdown"], "自带 markdown：不被覆盖")
    n = await proc(BASE).process(Notification(source="zcode", title="t", ark={"a": 1}))
    check(n.markdown is None, "自带 ark：不套卡片")
    n = await proc(BASE).process(Notification(source="zcode", title="t", raw_qq={"msg_type": 2}))
    check(n.markdown is None, "自带 raw_qq：不套卡片")
    n = await proc(BASE).process(Notification(source="zcode", title="t", image={"url": "https://x/y.png"}))
    check(n.markdown is None, "带富媒体：不套卡片（媒体与文本分条发送）")

    print("\n[3] 模板先于卡片 + 静默时段仍生效")
    cfg = AgentsCfg(sources=["zcode"], md_card=True,
                    templates={"zcode": "🛠 {{ title }}\n{{ body }}"})
    n = await proc(cfg).process(Notification(source="zcode", level="warn", title="构建完成", body="耗时 3m"))
    check((n.markdown or {}).get("content", "").startswith("# 🆉 ZCode ❓ ")
          and "\n\n# 构建完成\n\n耗时 3m" in (n.markdown or {}).get("content", ""),
          "卡片规范化模板装饰，保留模板改写内容")

    all_day = AgentProcessor(AgentsCfg(sources=["zcode"], md_card=True,
                                       quiet_hours="00:00-23:59", quiet_levels=["info"]), hub=None)
    with patch.object(all_day, "_in_quiet", return_value=True):
        dropped = await all_day.process(Notification(source="zcode", level="info", title="夜间通知"))
    check(dropped is None, "静默时段 info 级仍被丢弃（不会先套卡片）")


# --------------------------------------------------------------------------
# [4] targets：markdown 降级兜底
# --------------------------------------------------------------------------
TOKEN_PATH = "/app/getAppAccessToken"


def make_target(responses: list, msg_type: int = 0, template: str | None = None):
    """构造走 MockTransport 的 QQBotTarget。responses 依次作为发消息接口的响应。"""
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return httpx.Response(200, json={"access_token": "FAKE", "expires_in": 7200})
        sent.append(json.loads(request.content))
        return responses.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    qq = QQCfg(app_id="A", client_secret="S")
    tcfg = TargetCfg(id="qq:me", type="qq", user_openid="u1", msg_type=msg_type, template=template)
    return T.QQBotTarget(tcfg, qq, T.QQTokenCache(qq, client), client), sent


def msg_calls(sent: list[dict]) -> list[dict]:
    return sent  # sent 只记录发消息接口（token 请求不记）


def http(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


class _Obs:
    def __init__(self) -> None:
        self.recs: list[dict] = []

    def __call__(self, rec: dict) -> None:
        self.recs.append(rec)


async def fallback_checks() -> None:
    print("\n[4] 卡片正常发送（不降级）")
    tgt, sent = make_target([http(200, {"id": "M1"})])
    obs = _Obs()
    T._send_observers.append(obs)
    try:
        n = Notification(source="zcode", title="构建完成", body="耗时 3m",
                         markdown={"content": "**✅ 构建完成**"})
        r = await tgt.send(n)
        check(r.ok and "msg_id=M1" in r.detail, "卡片发送成功")
        check([c.get("msg_type") for c in sent] == [2], "只发一条 msg_type=2")
        check(len(obs.recs) == 1 and obs.recs[0]["kind"] == "markdown"
              and obs.recs[0]["text"] == "**✅ 构建完成**" and obs.recs[0]["msg_id"] == "M1",
              "观察者记为 markdown 卡片（webchat 面板可展示）")

        obs.recs.clear()
        tgt, sent = make_target([http(200, {"id": "RAW1"})])
        raw = {"msg_type": 0, "content": "原始文本"}
        r = await tgt.send(Notification(source="zcode", title="合成占位标题", raw_qq=raw))
        check(r.ok and sent == [raw], "raw_qq 原载荷不被改写")
        check(len(obs.recs) == 1 and obs.recs[0]["kind"] == "raw_qq"
              and obs.recs[0]["text"] == "原始文本", "raw_qq 观察者正确记录类型和正文")

        print("\n[5] 平台拒绝 markdown -> 自动降级纯文本")
        for label, resp in (
            ("HTTP 400", http(400, {"code": 400, "message": "msg_type 2 markdown not supported"})),
            ("HTTP 200 + body.code", http(200, {"code": 400, "message": "不支持 markdown 模板"})),
        ):
            obs.recs.clear()
            tgt, sent = make_target([resp, http(200, {"id": "T1"})])
            n = Notification(source="zcode", level="info", title="构建完成", body="耗时 3m",
                             markdown={"content": "**✅ 构建完成**"})
            r = await tgt.send(n)
            check(r.ok and "msg_id=T1" in r.detail, f"{label}：降级后文本发送成功")
            check(len(sent) == 2 and sent[0]["msg_type"] == 2 and sent[1]["msg_type"] == 0,
                  f"{label}：先卡片后文本，共两条请求")
            check("构建完成" in sent[1]["content"] and "耗时 3m" in sent[1]["content"]
                  and "**" not in sent[1]["content"], f"{label}：文本为原通知（无 markdown 标记）")
            check(len(obs.recs) == 1 and obs.recs[0]["kind"] == "text",
                  f"{label}：观察者恰好记一条 text（不重复记失败的卡片）")

        print("\n[6] 降级恒为 msg_type=0 / 遵循目标模板")
        tgt, sent = make_target([http(400, {"message": "markdown 不支持"}), http(200, {"id": "T2"})],
                                msg_type=2)
        await tgt.send(Notification(source="zcode", title="标题", body="正文", markdown={"content": "x"}))
        check(sent[1]["msg_type"] == 0 and "markdown" not in sent[1],
              "目标配成 msg_type=2：降级仍是纯文本，不会重发 markdown")

        tgt, sent = make_target([http(400, {"message": "markdown 不支持"}), http(200, {"id": "T3"})],
                                template="[通知] {{ title }}｜{{ body }}")
        await tgt.send(Notification(source="zcode", title="标题", body="正文", markdown={"content": "x"}))
        check(sent[1]["content"] == "[通知] 标题｜正文", "降级文本走目标模板")

        print("\n[7] 仅 markdown 的通知：卡片正文当文本")
        tgt, sent = make_target([http(400, {"message": "markdown 不支持"}), http(200, {"id": "T4"})])
        await tgt.send(Notification(source="dsh", markdown={"content": "## 标题\n- **一**\n> 引用 `code`"}))
        check(sent[1]["content"] == "标题\n• 一\n引用 code", "去标题/列表/引用/加粗/代码标记后发送")

        big = "字" * (T.QQ_TEXT_MAX_CODEPOINTS + 500)
        tgt, sent = make_target([http(400, {"message": "markdown 不支持"}), http(200, {"id": "T5"})])
        await tgt.send(Notification(source="dsh", markdown={"content": big}))
        content = sent[1]["content"]
        check(len(content) == T.QQ_TEXT_MAX_CODEPOINTS and content.endswith("…"),
              "超 QQ 文本上限（2000 码点）截断")

        tgt, sent = make_target([http(400, {"message": "markdown 不支持"}), http(200, {"id": "T6"})],
                                template="{{ title }}\n{{ body }}")
        await tgt.send(Notification(source="zcode", title="长通知", body=big,
                                    markdown={"content": "卡片"}))
        check(len(sent[1]["content"]) == T.QQ_TEXT_MAX_CODEPOINTS
              and sent[1]["content"].startswith("长通知\n") and sent[1]["content"].endswith("…"),
              "带标题正文的通知降级也遵守2000码点限制")

        print("\n[8] 不应降级的情形")
        cases = (
            ("ark 透传被拒", dict(ark={"a": 1}), http(400, {"message": "ark markdown 字段非法"})),
            ("raw_qq Markdown 被拒", dict(title="RAW_PLACEHOLDER", raw_qq={
                "msg_type": 2, "markdown": {"content": "**原始卡片**"}}),
             http(400, {"message": "markdown not supported"})),
            ("raw_qq 业务错误", dict(title="RAW_PLACEHOLDER", raw_qq={
                "msg_type": 2, "markdown": {"content": "**原始卡片**"}}),
             http(200, {"code": 400, "message": "markdown not supported"})),
            ("raw_qq 优先于独立 Markdown", dict(title="RAW_PLACEHOLDER", raw_qq={
                "msg_type": 0, "content": "原始正文"}, markdown={"content": "备用卡片"}),
             http(400, {"message": "markdown not supported"})),
            ("模板消息被拒（无正文可降）", dict(markdown={"template_id": "TID", "params": []}),
             http(400, {"message": "模板不存在"})),
            ("无关的 400（主动消息无权限）", dict(title="t", markdown={"content": "x"}),
             http(400, {"code": 22009, "message": "主动消息无权限"})),
            ("可重试的 429", dict(title="t", markdown={"content": "x"}), http(429, {})),
            ("可重试的 5xx", dict(title="t", markdown={"content": "x"}), http(502, {})),
        )
        for label, extra, resp in cases:
            tgt, sent = make_target([resp, http(200, {"id": "NEVER"})])
            r = await tgt.send(Notification(source="zcode", **extra))
            check(not r.ok and len(sent) == 1, f"{label}：不降级、不重发")
        tgt, sent = make_target([http(429, {})])
        r = await tgt.send(Notification(source="zcode", title="t", markdown={"content": "x"}))
        check(r.retryable, "429 标记为可重试（交给调度器退避重试）")

        print("\n[9] 判据与去标记辅助函数")
        check(T._looks_like_md_perm(400, "Markdown not allowed") and
              T._looks_like_md_perm(400, "不支持 keyboard"), "判据：400 + markdown/keyboard")
        check(not T._looks_like_md_perm(200, "markdown") and
              not T._looks_like_md_perm(400, "主动消息无权限"), "判据：非 400 或无关报错不命中")
    finally:
        T._send_observers.remove(obs)


async def startup_wiring_checks() -> None:
    """Exercise real create_app -> HTTP ingest -> durable queue -> mocked QQ API."""
    from noti_gateway import server as S

    print("\n[10] 真实启动注册、HTTP 入队与卡片投递")
    cfg = Config(
        server=ServerCfg(), auth=AuthCfg(), limits=LimitsCfg(),
        dedup=DedupCfg(), dispatch=DispatchCfg(), qq=QQCfg(),
        plugins=["agents"],
        agents=AgentsCfg(enabled=True, sources=["dsh"], md_card=True,
                         quiet_hours="23:00-07:30"),
        targets=[TargetCfg(id="qq:me", type="qq", user_openid="u1")],
        routes=[RouteCfg(targets=["qq:me"])],
    )
    target, sent = make_target([http(200, {"id": "WIRED_CARD"})])
    with tempfile.TemporaryDirectory(prefix="agents-startup-") as directory:
        with patch.object(S, "DB_PATH", str(Path(directory) / "queue.db")), \
                patch.dict(os.environ, {"NOTI_LOG_DIR": ""}):
            app = S.create_app(cfg)
        app.state.registry.targets["qq:me"] = target
        dispatcher = app.state.dispatcher
        plugins = app.state.plugins
        store = app.state.store
        try:
            check(dispatcher.middleware is plugins.notification_middleware,
                  "Dispatcher 保留初始空列表引用，后注册插件可见")
            check(len(dispatcher.middleware) == 1, "实际应用注册到一个 agents 中间件")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as client:
                with patch.object(S, "check_request", return_value="dsh"), \
                        patch.object(AgentProcessor, "_in_quiet", return_value=False):
                    response = await client.post("/n/dsh", json={
                        "title": "任务完成", "body": "启动链路回归", "level": "info"})
                check(response.status_code == 202 and response.json().get("queued"),
                      "DSH HTTP 请求正常持久化入队")
                tasks = await store.claim(1)
                check(len(tasks) == 1 and bool(tasks[0].payload.get("markdown")),
                      "真实入队载荷已含 Markdown 卡片")
                await dispatcher._handle_task(tasks[0])
                check([item.get("msg_type") for item in sent] == [2],
                      "真实队列投递到 QQ 接口为 msg_type=2")
                info = plugins.stats_providers["agents"]()
                check(info["stats"].get("dsh", {}).get("seen") == 1,
                      "实际应用的 agents 统计随通知更新")

                with patch.object(S, "check_request", return_value="dsh"), \
                        patch.object(AgentProcessor, "_in_quiet", return_value=True):
                    response = await client.post("/n/dsh", json={
                        "title": "夜间普通通知", "level": "info"})
                check(response.json().get("dropped") is True,
                      "启动链路中的静默规则实际过滤 info 通知")

                with patch.object(S, "check_request", return_value="ci"):
                    response = await client.post("/n/ci", json={"title": "其他来源"})
                tasks = await store.claim(5)
                check(response.status_code == 202 and len(tasks) == 1
                      and not tasks[0].payload.get("markdown"),
                      "未列入 agents.sources 的通知仍按原文本入队")
        finally:
            await plugins.run_shutdown()
            await target.tokens.client.aclose()
            await app.state.client.aclose()
            store.close()


async def main() -> int:
    await middleware_checks()
    await fallback_checks()
    await startup_wiring_checks()
    print("\n" + "=" * 54)
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}): " + "; ".join(FAILURES))
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
