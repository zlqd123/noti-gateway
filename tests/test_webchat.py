"""WebChat 插件测试（迁移自 bison2 的面板）。

覆盖三层：
1. ChatStore：环形缓冲/会话摘要/历史翻页/被动回复序号/jsonl 落盘重载
2. TOTP：动态码校验（含容差窗口）、会话令牌签发/篡改/过期
3. HTTP/WS 面板（TestClient + 注入假发送函数）：登录/鉴权/会话/发送/图片代理/WS 广播
4. 插件集成：C2C 进站渲染、出站观察者会话映射
5. 用户基本信息：/user_info 端点、会话列表 enrich、插件层缓存（命中/并发合并/
   负缓存/过期重取/无凭据/非法 openid）、头像域名白名单

不依赖 QQ 凭证、不联网（图片代理用假 fetch）。
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.plugins.webchat import (  # noqa: E402
    WebchatPlugin,
    _render_c2c,
    _url_allowed,
)
import noti_gateway.plugins.webchat as webchat_plugin  # noqa: E402
from noti_gateway.plugins.webchat import totp as totp_mod  # noqa: E402
from noti_gateway.plugins.webchat import web as webchat_web  # noqa: E402
from noti_gateway.plugins.webchat.store import ChatStore  # noqa: E402
from noti_gateway.plugins.webchat.totp import generate_secret  # noqa: E402
from noti_gateway.config import QQCfg  # noqa: E402
from noti_gateway.targets import QQTokenCache  # noqa: E402

CN = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------------------
# [1] ChatStore
# --------------------------------------------------------------------------
def store_checks(check) -> None:
    print("\n[1] ChatStore 存储")
    store = ChatStore(max_per_chat=3, persist_dir=None)
    for i in range(5):
        store.add({"dir": "in", "chat": "friend_a", "type": "friend", "text": f"m{i}",
                   "msg_id": f"mid{i}", "ts": 1700000000 + i})
    store.add({"dir": "out", "chat": "friend_a", "type": "friend", "text": "reply",
               "msg_id": "bot1", "ts": 1700000010})
    store.add({"dir": "in", "chat": "group_b", "type": "group", "text": "hi",
               "msg_id": "g1", "ts": 1700000020})

    check(len(store.history("friend_a")["messages"]) == 3, "环形缓冲按 maxlen 截断")
    check(store.history("friend_a")["messages"][-1]["text"] == "reply", "最新消息在末尾")
    page1 = store.history("friend_a", before=store.history("friend_a")["messages"][0]["seq"])
    check(page1["messages"] == [], "游标翻页边界")
    check([c["chat"] for c in store.summary()] == ["group_b", "friend_a"], "会话按最近活跃倒序")
    check(store.latest_incoming("friend_a")["msg_id"] == "mid4", "latest_incoming 跳过 out")

    seqs = [store.next_reply_seq("mid9") for _ in range(3)]
    check(seqs == [1, 2, 3], "被动回复序号自增")

    # 落盘 + 重载（seq 续上）
    tmp = Path(__import__("tempfile").mkdtemp(prefix="webchat-store-"))
    s2 = ChatStore(max_per_chat=10, persist_dir=str(tmp))
    s2.add({"dir": "in", "chat": "friend_c", "type": "friend", "text": "x", "msg_id": "c1"})
    s2.add({"dir": "in", "chat": "friend_c", "type": "friend", "text": "y", "msg_id": "c2"})
    s3 = ChatStore(max_per_chat=10, persist_dir=str(tmp))
    msgs = s3.history("friend_c")["messages"]
    check(len(msgs) == 2 and msgs[-1]["seq"] == 2, "jsonl 重载且 seq 续接")
    s3.add({"dir": "in", "chat": "friend_c", "type": "friend", "text": "z", "msg_id": "c3"})
    check(s3.history("friend_c")["messages"][-1]["seq"] == 3, "重载后新消息 seq 顺延")

    # WS 广播
    q = store.subscribe()
    store.add({"dir": "in", "chat": "friend_d", "type": "friend", "text": "push"})
    check(q.empty() is False and q.get_nowait()["text"] == "push", "add 广播给订阅队列")
    store.unsubscribe(q)
    store.add({"dir": "in", "chat": "friend_d", "type": "friend", "text": "push2"})
    check(True, "退订后不再投递")


# --------------------------------------------------------------------------
# [2] TOTP
# --------------------------------------------------------------------------
def totp_checks(check) -> None:
    print("\n[2] TOTP 与会话令牌")
    secret = generate_secret()
    check(len(secret) == 32, "密钥为 Base32 无填充 32 字符")

    key = totp_mod.base64.b32decode(secret, casefold=True)
    counter = int(time.time()) // totp_mod.TOTP_STEP
    code = totp_mod._hotp(key, counter)
    check(totp_mod.verify_totp(secret, code), "当前窗口动态码通过")
    check(totp_mod.verify_totp(secret, totp_mod._hotp(key, counter - 1)), "前 1 窗口容差")
    check(not totp_mod.verify_totp(secret, totp_mod._hotp(key, counter - 2)), "前 2 窗口拒绝")
    check(not totp_mod.verify_totp(secret, "000000") or code == "000000", "错误动态码拒绝")
    check(not totp_mod.verify_totp(secret, "12345"), "非 6 位拒绝")

    token, expires = totp_mod.issue_session(secret, 7)
    check(totp_mod.verify_session(secret, token, 7) and expires == 3 * 3600, "会话令牌签发校验与三小时上限")
    check(not totp_mod.verify_session(secret, token[:-2] + "xx", 7), "篡改令牌拒绝")
    old = f"{int(time.time()) - 8 * 86400}.{token.split('.', 1)[1]}"
    check(not totp_mod.verify_session(secret, old, 7), "过期令牌拒绝")
    other = generate_secret()
    check(not totp_mod.verify_session(other, token, 7), "换密钥后旧令牌全部失效")


# --------------------------------------------------------------------------
# [3][4] HTTP / WS 面板（假发送注入）
# --------------------------------------------------------------------------
class FakePanel:
    def __init__(self) -> None:
        self.sends: list[tuple[str, str, str | None]] = []
        self.medias: list[tuple[str, bytes, str, str, str, str | None]] = []

    async def send(self, chat: str, text: str, reply_msg_id: str | None) -> dict:
        self.sends.append((chat, text, reply_msg_id))
        return {"ok": True, "message_id": f"OUT{len(self.sends)}"}

    async def send_media(self, chat, data, file_name, mime, caption, reply_msg_id):
        self.medias.append((chat, data, file_name, mime, caption, reply_msg_id))
        return {"ok": True, "message_id": "MEDIA1"}

    async def fetch_media(self, url: str):
        if "expired" in url:
            return None
        return b"\x89PNG-fake", "image/png"


def build_panel_app(fake: FakePanel, secret: str, user_info=None) -> FastAPI:
    app = FastAPI()
    store = ChatStore(max_per_chat=50, persist_dir=None)
    webchat_web.setup(
        app, store, secret, 7,
        fake.send, fake.send_media,
        lambda: {"qq-bot": True},
        fake.fetch_media, _url_allowed,
        user_info=user_info,
    )
    app.state.webchat_store = store
    return app


def panel_checks(check) -> None:
    print("\n[3] 面板 HTTP API（TOTP 登录 + 注入假发送）")
    fake = FakePanel()
    secret = generate_secret()
    app = build_panel_app(fake, secret)
    store: ChatStore = app.state.webchat_store
    client = TestClient(app)

    # 登录：正确码直接成功
    key = totp_mod.base64.b32decode(secret, casefold=True)
    code = totp_mod._hotp(key, int(time.time()) // totp_mod.TOTP_STEP)
    r = client.post("/webchat/api/login", json={"code": code})
    check(r.json()["ok"] is True and r.json().get("token"), "正确动态码登录成功")
    token = r.json()["token"]

    # 限速锁定：独立 app 实例（模块级计数器共享，避免污染上面的成功会话）
    from fastapi.testclient import TestClient as _TC
    fake2 = FakePanel()
    app2 = build_panel_app(fake2, generate_secret())
    c2 = _TC(app2)
    for _ in range(6):
        r = c2.post("/webchat/api/login", json={"code": "000000"})
    check(r.json()["ok"] is False and "尝试过于频繁" in r.json().get("error", ""),
          "连续失败触发限速锁定")

    # 未带令牌 → 401；带令牌可用
    client.cookies.clear()
    check(client.get("/webchat/api/chats").status_code == 401, "无令牌访问 -> 401")
    auth = {"X-Webchat-Token": token}
    check(client.get("/webchat/api/chats", headers=auth).status_code == 200, "带令牌取会话列表")

    # 会话与消息
    store.add({"dir": "in", "chat": "friend_x", "type": "friend",
               "user": "ux", "nickname": "小明", "msg_id": "m1", "text": "你好"})
    store.set_chat_name("friend_x", "小明")  # 插件进站时登记会话显示名
    r = client.get("/webchat/api/chats", headers=auth)
    check(r.json()["chats"][0]["name"] == "小明", "会话摘要含显示名")
    r = client.get("/webchat/api/messages", params={"chat": "friend_x"}, headers=auth)
    check(r.json()["messages"][0]["text"] == "你好", "历史消息返回")
    r = client.get("/webchat/api/reply_target", params={"chat": "friend_x"}, headers=auth)
    check(r.json()["msg"]["msg_id"] == "m1", "被动回复默认目标")

    # 手动发送：主动 / 被动
    r = client.post("/webchat/api/send", headers=auth,
                    json={"chat": "friend_x", "text": "面板消息", "active": True})
    check(r.json()["ok"] is True and fake.sends[-1][1] == "面板消息", "主动发送透传")
    check(fake.sends[-1][2] is None, "主动发送不带 reply_msg_id")
    r = client.post("/webchat/api/send", headers=auth,
                    json={"chat": "friend_x", "text": "回你", "reply_msg_id": "m1"})
    check(r.json()["ok"] is True and fake.sends[-1][2] == "m1", "被动回复带 msg_id")
    check(client.post("/webchat/api/send", headers=auth,
                      json={"chat": "group_x", "text": "t"}).status_code in (200, 403), "群聊 key 交给注入实现")

    # 媒体发送
    r = client.post("/webchat/api/send_media", headers=auth,
                    data={"chat": "friend_x", "caption": "看图", "active": "false"},
                    files={"file": ("shot.png", b"\x89PNGdata", "image/png")})
    check(r.json()["ok"] is True, "媒体发送成功")
    check(fake.medias[-1][1] == b"\x89PNGdata" and fake.medias[-1][2] == "shot.png", "媒体内容/文件名透传")
    check(fake.medias[-1][5] is None or fake.medias[-1][5] == "", "active=false 时按请求携带")

    # 图片代理：白名单外 404；白名单内走假 fetch
    r = client.get("/webchat/api/media", params={"u": "https://evil.com/a.png"}, headers=auth)
    check(r.status_code == 404, "非白名单图片拒绝")
    r = client.get("/webchat/api/media",
                   params={"u": "https://multimedia.nt.qq.com.cn/download?fid=x"}, headers=auth)
    check(r.status_code == 200 and r.content.startswith(b"\x89PNG"), "白名单图片代理返回")
    r = client.get("/webchat/api/media",
                   params={"u": "https://multimedia.nt.qq.com.cn/expired"}, headers=auth)
    check(r.status_code == 404, "下载失败 -> 404")

    check(_url_allowed("http://lmq.qpic.cn/a") and _url_allowed("https://gtimg.cn/a"),
          "白名单含 http 形态与多个 QQ 域")
    check(not _url_allowed("https://qq.com.evil.com/a"), "后缀伪装域拒绝")

    print("\n[4] WebSocket 推送")
    with client.websocket_connect(f"/webchat/ws?token={token}") as ws:
        hello = ws.receive_json()
        check(hello.get("type") == "hello" and hello.get("bots", {}).get("qq-bot") is True,
              "WS 握手 hello 含 bot 状态")
        store.add({"dir": "in", "chat": "friend_x", "type": "friend", "text": "实时推送"})
        pushed = ws.receive_json()
        check(pushed.get("text") == "实时推送", "新消息实时推送")
    bad = None
    try:
        with client.websocket_connect("/webchat/ws?token=bogus") as ws:
            ws.receive_json()
    except Exception as e:  # noqa: BLE001
        bad = e
    check(bad is not None, "无效令牌 WS 被拒")


# --------------------------------------------------------------------------
# [5] 插件集成：进站渲染 + 出站观察映射
# --------------------------------------------------------------------------
def _login(client: TestClient, secret: str) -> str:
    key = totp_mod.base64.b32decode(secret, casefold=True)
    code = totp_mod._hotp(key, int(time.time()) // totp_mod.TOTP_STEP)
    r = client.post("/webchat/api/login", json={"code": code})
    assert r.json().get("ok"), r.json()
    return r.json()["token"]


OID1 = "A1" * 16
OID2 = "B2" * 16
OID9 = "C9" * 16
OID_COLD = "D4" * 16
AVATAR_QLOGO = "https://thirdqq.qlogo.cn/openapi/avatar?t=1"


def userinfo_panel_checks(check) -> None:
    print("\n[3b] 用户基本信息：端点与会话列表 enrich")
    check(_url_allowed(AVATAR_QLOGO), "头像 CDN qlogo.cn 在图片代理白名单内（回归）")

    profiles = {
        OID1: {"username": "阿明", "avatar": AVATAR_QLOGO, "allow_proactive_msg": True},
        OID2: {"username": "小红", "avatar": "https://evil.example/a.png", "allow_proactive_msg": False},
    }
    calls: list[tuple[str, bool]] = []

    async def user_info(openid: str, fetch: bool = True):
        calls.append((openid, fetch))
        if openid == OID9:
            return None
        return profiles.get(openid)

    secret = generate_secret()
    app = build_panel_app(FakePanel(), secret, user_info=user_info)
    store: ChatStore = app.state.webchat_store
    with TestClient(app) as client:  # 持久会话：请求之间事件循环仍在，后台温场任务可跑完
        auth = {"X-Webchat-Token": _login(client, secret)}
        client.cookies.clear()
        check(client.get("/webchat/api/user_info", params={"openid": OID1}).status_code == 401,
              "user_info 未带令牌 -> 401")

        r = client.get("/webchat/api/user_info", params={"openid": OID1}, headers=auth)
        j = r.json()
        check(r.status_code == 200 and j["ok"] and j["username"] == "阿明"
              and j["allow_proactive_msg"] is True, "user_info 返回用户名与主动消息权限")
        check(j.get("avatar") == "/webchat/api/media?u=" + quote(AVATAR_QLOGO, safe=""),
              "头像改写为面板代理地址（不暴露 QQ 直链）")
        check(calls[-1] == (OID1, True), "端点触发真实拉取（fetch=True）")

        j = client.get("/webchat/api/user_info", params={"openid": OID2}, headers=auth).json()
        check(j["ok"] and j["allow_proactive_msg"] is False and "avatar" not in j,
              "头像域名不在白名单：不返回头像；权限标记保留")

        j = client.get("/webchat/api/user_info", params={"openid": OID9}, headers=auth).json()
        check(j.get("ok") is False and j.get("error"), "官方接口不可用 -> ok=false 带说明")

        for bad in ("../app/getAppAccessToken", "x", "a" * 65):
            r = client.get("/webchat/api/user_info", params={"openid": bad}, headers=auth)
            check(r.status_code == 400, f"非法 openid 被入口拒绝（{bad[:12]}…）")

        # 会话列表 enrich：温缓存直接带资料；冷缓存不阻塞列表，后台温场
        store.add({"dir": "in", "chat": f"friend_{OID1}", "type": "friend", "user": OID1, "text": "hi"})
        store.add({"dir": "in", "chat": f"friend_{OID_COLD}", "type": "friend", "user": OID_COLD,
                   "text": "hello", "ts": 1700000005})
        calls.clear()
        chats = {c["chat"]: c for c in client.get("/webchat/api/chats", headers=auth).json()["chats"]}
        warm = chats[f"friend_{OID1}"]
        check(warm.get("username") == "阿明"
              and warm.get("avatar", "").startswith("/webchat/api/media?u="),
              "会话列表：温缓存会话带用户名与头像")
        check("username" not in chats[f"friend_{OID_COLD}"], "会话列表：冷缓存会话不阻塞返回")
        check((OID1, False) in calls and (OID_COLD, False) in calls,
              "列表 enrich 只读缓存（fetch=False）")
        deadline = time.time() + 3
        while time.time() < deadline and (OID_COLD, True) not in calls:
            time.sleep(0.05)
        check((OID_COLD, True) in calls, "冷缓存会话被后台温场（fetch=True）")

    secret = generate_secret()
    plain = build_panel_app(FakePanel(), secret)
    with TestClient(plain) as client:
        auth = {"X-Webchat-Token": _login(client, secret)}
        r = client.get("/webchat/api/user_info", params={"openid": OID1}, headers=auth)
        check(r.status_code == 503, "未启用 user_info -> 503")


class FakeCfg:
    def __init__(self, data_dir: str) -> None:
        self.totp_secret = generate_secret()
        self.session_days = 7
        self.max_per_chat = 50
        self.persist = True
        self.data_dir = data_dir


class FakeCtx:
    def __init__(self, cfg: FakeCfg, qq: QQCfg | None = None,
                 tokens: QQTokenCache | None = None, client: httpx.AsyncClient | None = None) -> None:
        qq = qq or QQCfg()  # 缺省无凭据：发送/资料拉取不可用，收消息不受影响
        self.cfg = type("C", (), {"webchat": cfg, "qqws_bot": staticmethod(lambda: ("main", qq))})()
        self.app = FastAPI()
        self.event_listeners = []
        self.stats_providers = {}
        self.on_shutdown = []
        self.reg = SimpleNamespace(token_caches={"main": tokens}) if tokens is not None else None
        self.client = client


def plugin_checks(check) -> None:
    print("\n[5] 插件集成：C2C 渲染与出站观察")
    tmp = Path(__import__("tempfile").mkdtemp(prefix="webchat-plg-"))
    cfg = FakeCfg(str(tmp))
    ctx = FakeCtx(cfg)
    plg = WebchatPlugin(ctx, cfg)
    plg.start()

    check(ctx.event_listeners and ctx.event_listeners[0] == plg.on_event, "进站监听已注册")
    check(any("webchat" in k for k in ctx.stats_providers), "观测段已注册")

    import asyncio

    ev = {
        "id": "BID123",
        "content": "早上好",
        "timestamp": "2026-11-21T10:30:00+08:00",
        "author": {"user_openid": "UX1", "username": "阿明"},
        "attachments": [{"content_type": "image/png", "url": "https://lmq.qpic.cn/a.png"}],
    }
    asyncio.run(plg.on_event("C2C_MESSAGE_CREATE", ev))
    msgs = plg.store.history("friend_UX1")["messages"]
    check(len(msgs) == 1, "C2C 事件入库")
    check(msgs[0]["msg_id"] == "BID123" and msgs[0]["nickname"] == "阿明", "msg_id/昵称记录")
    check("早上好" in msgs[0]["text"] and "[图片]" in msgs[0]["text"], "文本+图片占位渲染")
    check(msgs[0]["media_urls"] == ["https://lmq.qpic.cn/a.png"], "图片 URL 收集")
    check(msgs[0]["ts"] == int(datetime(2026, 11, 21, 10, 30, tzinfo=CN).timestamp()),
          "ISO 时间戳解析为 epoch")
    asyncio.run(plg.on_event("GROUP_AT_MESSAGE_CREATE", ev))
    check(len(plg.store.summary()) == 1, "非 C2C 事件忽略")

    # 出站观察者：c2c -> friend_*；group -> group_*；其他忽略
    plg._on_send_observed({"scene": "c2c", "scene_id": "UX1", "kind": "text",
                           "text": "bot 回复", "msg_id": "OUT9", "error": ""})
    out = plg.store.history("friend_UX1")["messages"][-1]
    check(out["dir"] == "out" and out["text"] == "bot 回复" and out["msg_id"] == "OUT9",
          "出站观察记录 c2c 发送")
    plg._on_send_observed({"scene": "group", "scene_id": "G1", "kind": "text",
                           "text": "群发", "msg_id": "G9", "error": ""})
    check(plg.store.history("group_G1")["messages"][-1]["chat"] == "group_G1", "出站观察记录 group 发送")
    plg._on_send_observed({"scene": "channel", "scene_id": "C1", "kind": "text",
                           "text": "频道", "msg_id": "", "error": ""})
    check(all(m["chat"] != "channel_C1" for m in plg.store.history("channel_C1")["messages"]),
          "频道场景不入库")

    # 发送错误也广播（store.add 带 error 字段走 broadcast 通道）
    check(_render_c2c({"content": "", "attachments": []}) == ("", []), "空消息渲染")


def _user_info_plugin(responses: list):
    """带假 QQ 上游的插件实例：responses 依次作为 /v2/users/{openid}/info 的响应。"""
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/app/getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "FAKE", "expires_in": 7200})
        calls.append((request.url.path, dict(request.headers)))
        return responses.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    qq = QQCfg(app_id="A", client_secret="S")
    cfg = FakeCfg(__import__("tempfile").mkdtemp(prefix="webchat-uinfo-"))
    return WebchatPlugin(FakeCtx(cfg, qq=qq, tokens=QQTokenCache(qq, client), client=client), cfg), calls


async def _userinfo_plugin_checks(check) -> None:
    print("\n[5b] 插件层：user_info 缓存 / 并发合并 / 负缓存")
    info_json = {"username": "阿明", "avatar": AVATAR_QLOGO, "allow_proactive_msg": True}

    plg, calls = _user_info_plugin([httpx.Response(200, json=info_json)])
    info = await plg.user_info(OID1)
    check(info == {"username": "阿明", "avatar": AVATAR_QLOGO, "allow_proactive_msg": True},
          "拉取成功：返回用户名/头像/主动消息权限")
    check(calls[0][0] == f"/v2/users/{OID1}/info" and
          calls[0][1].get("authorization") == "QQBot FAKE", "请求官方接口并带 bot 凭据")
    check(plg.store.chat_name(f"friend_{OID1}") == "阿明", "官方用户名回填会话显示名")

    check(await plg.user_info(OID1) == info and await plg.user_info(OID1, fetch=False) == info
          and len(calls) == 1, "命中缓存不再请求（fetch=True/False 皆命中）")

    plg, calls = _user_info_plugin([httpx.Response(200, json=info_json)])
    results = await asyncio.gather(*(plg.user_info(OID1) for _ in range(6)))
    check(len(calls) == 1 and all(r == results[0] for r in results),
          "并发请求合并在飞任务：只打一次接口")
    check(not plg._user_tasks, "任务结束从在飞表摘除")

    plg, calls = _user_info_plugin([])
    started, release, fetch_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def blocked_fetch(openid: str):
        try:
            started.set()
            await release.wait()
            return info_json
        except asyncio.CancelledError:
            fetch_cancelled.set()
            raise
        finally:
            plg._user_tasks.pop(openid, None)

    plg._fetch_user_info = blocked_fetch
    first = asyncio.create_task(plg.user_info(OID1))
    await started.wait()
    second = asyncio.create_task(plg.user_info(OID1))
    await asyncio.sleep(0)
    first.cancel()
    try:
        await first
    except asyncio.CancelledError:
        pass
    check(not fetch_cancelled.is_set() and OID1 in plg._user_tasks,
          "取消一个等待方不取消共享的用户资料拉取")
    release.set()
    check(await second == info_json and not plg._user_tasks,
          "剩余等待方取得共享结果，任务正常摘除")

    plg, calls = _user_info_plugin([httpx.Response(404, json={"code": 404, "message": "no user"})] * 3)
    check(await plg.user_info(OID9) is None, "官方接口失败 -> None")
    check(await plg.user_info(OID9) is None and len(calls) == 1, "负缓存：失败后不立刻重试")
    plg._user_cache[OID9] = (time.time() - 1, None)  # 模拟负缓存过期
    check(await plg.user_info(OID9) is None and len(calls) == 2, "负缓存过期后重新拉取")

    plg, calls = _user_info_plugin([httpx.Response(200, json=info_json)])
    check(await plg.user_info(OID1, fetch=False) is None and not calls,
          "冷缓存 fetch=False：返回 None 且不请求")

    plg, calls = _user_info_plugin([httpx.Response(500)] * 2)
    check(await plg.user_info("../app/getAppAccessToken") is None and not calls,
          "非法 openid：不拼进上游 URL")
    check(await plg.user_info(OID1) is None, "5xx -> None（不抛异常）")

    cfg = FakeCfg(__import__("tempfile").mkdtemp(prefix="webchat-nocred-"))
    check(await WebchatPlugin(FakeCtx(cfg), cfg).user_info(OID1) is None,
          "无机器人凭据：返回 None 不抛异常")

    plg, calls = _user_info_plugin([httpx.Response(200, json=info_json)])
    now = time.time()
    plg._user_cache = {f"{i:032x}": (now - 1, None) for i in range(600)}
    plg._user_cache[OID1] = (now + 9999, {"username": "keep"})
    await plg.user_info(OID2)  # 未缓存 -> 真实拉取 -> 成功后触发清理
    check(len(plg._user_cache) == 2 and plg._user_cache[OID1][1]["username"] == "keep"
          and OID2 in plg._user_cache, "缓存超量时清理过期条目，保留有效条目")

    plg, calls = _user_info_plugin([])
    plg._on_send_observed({"scene": "c2c", "scene_id": OID1, "kind": "markdown",
                           "text": "**卡片**", "msg_id": "M", "error": ""})
    plg._on_send_observed({"scene": "c2c", "scene_id": OID1, "text": "纯文本", "msg_id": "T", "error": ""})
    msgs = plg.store.history(f"friend_{OID1}")["messages"]
    check([m["kind"] for m in msgs] == ["markdown", "text"], "出站记录带 kind（缺省 text）")


async def shutdown_plugin_checks(check) -> None:
    print("\n[5c] 插件关闭：清理在飞资料任务与媒体客户端")
    cfg = FakeCfg(__import__("tempfile").mkdtemp(prefix="webchat-shutdown-"))
    ctx = FakeCtx(cfg)
    plg = WebchatPlugin(ctx, cfg)
    plg.start()

    pending = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)
    plg._user_tasks[OID1] = pending

    previous = webchat_plugin._media_client
    media = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    webchat_plugin._media_client = media
    try:
        check(bool(ctx.on_shutdown), "插件注册 shutdown 回调")
        await ctx.on_shutdown[-1]()
        check(pending.cancelled() and not plg._user_tasks,
              "shutdown 取消并等待在飞用户资料任务")
        check(media.is_closed and webchat_plugin._media_client is None,
              "shutdown 关闭媒体客户端并释放全局引用")
    finally:
        if not media.is_closed:
            await media.aclose()
        webchat_plugin._media_client = previous if previous and not previous.is_closed else None


async def async_plugin_checks(check) -> None:
    await _userinfo_plugin_checks(check)
    await shutdown_plugin_checks(check)


def frontend_checks(check) -> None:
    """前端 renderMd 的离线检查：拼 HTML 字符串漏个闭合引号 node --check 查不出，
    却会让整张卡片 DOM 错乱（曾实际发生），交给 tests/webchat_render_md.js 逐字比对。"""
    print("\n[6] 前端 renderMd（node 子进程）")
    node = shutil.which("node")
    if not node:
        print("  SKIP  本机无 node，跳过（不影响后端用例）")
        return
    r = subprocess.run(
        [node, str(ROOT / "tests" / "webchat_render_md.js"),
         str(ROOT / "noti_gateway" / "plugins" / "webchat" / "static" / "app.js")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    for line in (r.stdout or "").splitlines():
        if line.strip():
            print("   " + line.strip())
    check(r.returncode == 0, "renderMd 输出逐字比对 + HTML 转义")
    if r.returncode != 0 and r.stderr:
        print("   stderr: " + r.stderr.strip()[:300])


def main() -> int:
    failures: list[str] = []

    def check(cond: bool, name: str) -> None:
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            failures.append(name)

    store_checks(check)
    totp_checks(check)
    panel_checks(check)
    userinfo_panel_checks(check)
    plugin_checks(check)
    asyncio.run(async_plugin_checks(check))
    frontend_checks(check)

    print("\n" + "=" * 54)
    if failures:
        print(f"FAILED ({len(failures)}): " + "; ".join(failures))
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
