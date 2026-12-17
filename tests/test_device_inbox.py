"""设备收件箱 /v1 全链路：注册、扇出、SSE 实时、断线补课、ack、过滤、定向、compose、注销。

自带 uvicorn 与临时 SQLite，不依赖外部服务。

用法：python tests\\test_device_inbox.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _hmac import HmacClient  # noqa: E402

PORT = 10121
SECRET_PHONE = "device-phone-secret-000000000000000000000000"
SECRET_TAB = "device-tablet-secret-00000000000000000000000"

CONFIG = f"""
server: {{ host: 127.0.0.1, port: {PORT} }}
auth: {{ keys_file: "KEYS_PATH" }}
limits: {{ per_source_per_minute: 600, per_target_per_minute: 600, per_target_per_day: 100000 }}
dedup: {{ enabled: false }}
dispatch: {{ poll_interval: 0.05, concurrency: 4, max_attempts: 3, retry_base: 0.2, retry_max: 1.0 }}
devices: {{ heartbeat: 1, replay_max: 50, max_rows_per_device: 1000 }}
targets:
  - id: device:all
    type: device
    device: "*"
    rate_per_minute: 600
  - id: device:phone
    type: device
    device: "phone"
    rate_per_minute: 600
routes:
  - source: ["*"]
    title_prefix: "定向"
    targets: [device:phone]
  - source: ["*"]
    targets: [device:all]
"""


async def next_frame(lines, timeout: float = 10.0) -> dict:
    """从 SSE 行流里读一帧；注释心跳（: keepalive）跳过。"""
    event, data, sid = None, [], None
    while True:
        line = await asyncio.wait_for(lines.__anext__(), timeout)
        if line == "":
            if event or data:
                return {"event": event or "message", "id": sid, "data": "\n".join(data)}
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id":
            sid = value


async def next_event(lines, want: str, timeout: float = 10.0) -> dict:
    while True:
        frame = await next_frame(lines, timeout)
        if frame["event"] == want:
            return frame


async def wait_up(url: str, tries: int = 80) -> bool:
    async with httpx.AsyncClient(timeout=1) as c:
        for _ in range(tries):
            try:
                await c.get(url)
                return True
            except Exception:
                await asyncio.sleep(0.25)
    return False


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="noti-device-"))
    keys = tmp / "keys.conf"
    keys.write_text(
        f"k-phone {SECRET_PHONE} kind=hmac source=phone\n"
        f"k-tab {SECRET_TAB} kind=hmac source=tab\n",
        encoding="utf-8",
    )
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(
        CONFIG.replace("KEYS_PATH", str(keys).replace("\\", "/")), encoding="utf-8"
    )
    os.environ["NOTI_DB"] = str(tmp / "device.db")

    from noti_gateway.config import load_config
    from noti_gateway.server import create_app

    app = create_app(load_config(str(cfg_path)))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    task = asyncio.create_task(server.serve())
    base = f"http://127.0.0.1:{PORT}"
    if not await wait_up(f"{base}/_health"):
        print("FAIL: 网关未启动")
        task.cancel()
        return 1

    failures: list[str] = []

    def check(cond: bool, name: str) -> None:
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            failures.append(name)

    async with HmacClient(secret=SECRET_PHONE, timeout=20) as phone, \
            HmacClient(secret=SECRET_TAB, timeout=20) as tab:

        async def register(client, body: dict) -> httpx.Response:
            return await client.post(f"{base}/v1/devices/register", json=body)

        async def inbox(client, did: str, since: int = 0) -> dict:
            r = await client.get(f"{base}/v1/inbox?since={since}", headers={"X-Device-Id": did})
            return r.json()

        async def send(client, path: str, payload: dict) -> httpx.Response:
            return await client.post(f"{base}/n/{path}", json=payload)

        print("\n[1] 注册两台设备")
        r = await register(phone, {
            "device_id": "phone", "name": "Pixel", "app_id": "io.zlqd.noti",
            "group": "phone", "capabilities": ["island", "widget"],
        })
        check(r.status_code == 200 and r.json()["device"]["device_id"] == "phone",
              f"phone 注册 ({r.status_code})")
        r = await register(tab, {
            "device_id": "tablet", "name": "Pad", "app_id": "io.zlqd.noti.dev",
            "group": "tab", "capabilities": ["widget"],
        })
        check(r.status_code == 200, f"tablet 注册 ({r.status_code})")
        r = await phone.get(f"{base}/v1/devices/me", headers={"X-Device-Id": "phone"})
        check(r.status_code == 200 and r.json()["device"]["group_name"] == "phone", "设备信息可查")

        print("\n[2] 一条消息扇出到两台设备")
        r = await send(phone, "test", {
            "title": "第一条", "body": "hello", "level": "info",
            "category": "system", "priority": 0,
        })
        check(r.status_code == 202, f"入站受理 ({r.status_code})")
        await asyncio.sleep(0.8)
        a, b = await inbox(phone, "phone"), await inbox(tab, "tablet")
        check(len(a["messages"]) == 1 and len(b["messages"]) == 1, "两台设备各收到 1 条")
        msg = a["messages"][0]
        check(msg["source"] == "phone" and msg["category"] == "system",
              f"来源/分类落库 (source={msg['source']}, category={msg['category']})")
        check(msg["message"].get("priority") == 0, "priority 落库")
        check((msg["message"].get("card") or {}).get("v") == 1, "卡片 v1 已生成")
        first_id = msg["id"]
        event_id = msg["event_id"]

        print("\n[3] ack 已读，游标推进")
        r = await phone.post(f"{base}/v1/ack", json={"cursor": first_id},
                             headers={"X-Device-Id": "phone"})
        check(r.status_code == 200 and r.json()["acked"] == 1, f"ack 1 条 ({r.json()})")
        check((await inbox(phone, "phone", first_id))["messages"] == [], "游标之后为空")
        r = await phone.get(f"{base}/_receipt/{event_id}")
        rec = r.json()
        check(len(rec.get("devices") or []) == 2, "回执列出两台设备")
        check(all(d["acked_at"] for d in rec["devices"] if d["device_id"] == "phone"),
              "phone 的 acked 时间已记录")

        print("\n[4] SSE 实时")
        frames: list[dict] = []
        async with phone.stream("GET", f"{base}/v1/stream?since={first_id}",
                                headers={"X-Device-Id": "phone"}) as resp:
            check(resp.status_code == 200, "SSE 连接建立")
            lines = resp.aiter_lines()
            hello = await next_event(lines, "hello")
            check(json.loads(hello["data"])["device_id"] == "phone", "hello 帧")
            t0 = time.time()
            r = await send(phone, "test", {"title": "实时一条", "level": "warn"})
            check(r.status_code == 202, "投递一条")
            frame = await next_event(lines, "notification")
            latency_ms = (time.time() - t0) * 1000
            payload = json.loads(frame["data"])
            frames.append({"id": int(frame["id"]), "payload": payload})
            check(payload["title"] == "实时一条" and payload["category"] == "other",
                  f"实时收到且分类落库 (实际 {payload['category']})")
            check(latency_ms < 2000, f"端到端延迟 {latency_ms:.0f}ms < 2000ms")
        live_id = frames[0]["id"]

        print("\n[5] 离线期间到达，重连补课")
        await send(phone, "test", {"title": "离线一条", "level": "info"})
        await asyncio.sleep(0.8)
        async with phone.stream("GET", f"{base}/v1/stream?since={live_id}",
                                headers={"X-Device-Id": "phone"}) as resp:
            lines = resp.aiter_lines()
            await next_event(lines, "hello")
            frame = await next_event(lines, "notification")
            check(json.loads(frame["data"])["title"] == "离线一条", "补课收到离线消息")
            replay_id = int(frame["id"])
        check(replay_id > live_id, f"游标前进 {live_id} -> {replay_id}")

        print("\n[6] 每设备过滤：min_level")
        r = await phone.patch(f"{base}/v1/devices/me", json={"filters": {"min_level": "warn"}},
                              headers={"X-Device-Id": "phone"})
        check(r.status_code == 200, "过滤规则保存")
        before_tab = len((await inbox(tab, "tablet"))["messages"])
        await send(phone, "test", {"title": "info 被过滤", "level": "info"})
        await asyncio.sleep(0.8)
        check(len((await inbox(phone, "phone", replay_id))["messages"]) == 0, "phone 未收到 info")
        check(len((await inbox(tab, "tablet"))["messages"]) == before_tab + 1, "tablet 仍收到")
        await send(phone, "test", {"title": "warn 放行", "level": "warn"})
        await asyncio.sleep(0.8)
        check(len((await inbox(phone, "phone", replay_id))["messages"]) == 1, "phone 收到 warn")

        print("\n[7] 定向 target：只发 phone")
        before_tab = len((await inbox(tab, "tablet"))["messages"])
        await send(phone, "test", {"title": "定向消息"})
        await asyncio.sleep(0.8)
        check(len((await inbox(tab, "tablet"))["messages"]) == before_tab, "tablet 未收到定向消息")

        print("\n[8] /v1/compose 从设备发一条，扇出到全部")
        await phone.patch(f"{base}/v1/devices/me", json={"filters": {}},
                          headers={"X-Device-Id": "phone"})
        before_phone = len((await inbox(phone, "phone", replay_id))["messages"])
        r = await phone.post(f"{base}/v1/compose", json={
            "title": "从 App 发出", "body": "compose", "route": "default",
            "category": "agent",
        }, headers={"X-Device-Id": "phone"})
        check(r.status_code == 202, f"compose 受理 ({r.status_code})")
        await asyncio.sleep(0.8)
        check(len((await inbox(phone, "phone", replay_id))["messages"]) == before_phone + 1,
              "phone 收到 compose")

        print("\n[9] 注销设备")
        r = await tab.post(f"{base}/v1/devices/revoke", json={}, headers={"X-Device-Id": "tablet"})
        check(r.status_code == 200 and r.json()["ok"], "tablet 注销")
        r = await tab.get(f"{base}/v1/inbox", headers={"X-Device-Id": "tablet"})
        check(r.status_code == 410, f"注销后拒绝访问 ({r.status_code})")

        print("\n[10] 按 HMAC 密钥配置过滤（keys.filters.json 实时生效）")
        from noti_gateway import keyadmin
        keyadmin.write_filters(str(keys), {"phone": {"min_level": "error"}})
        before = len((await inbox(phone, "phone", replay_id))["messages"])
        await send(phone, "test", {"title": "key 过滤 info", "level": "info"})
        await asyncio.sleep(0.8)
        after_info = len((await inbox(phone, "phone", replay_id))["messages"])
        await send(phone, "test", {"title": "key 过滤 error", "level": "error"})
        await asyncio.sleep(0.8)
        after_error = len((await inbox(phone, "phone", replay_id))["messages"])
        check(after_info == before, f"info 被密钥过滤 ({after_info} == {before})")
        check(after_error == before + 1, f"error 放行 ({after_error} == {before + 1})")
        keyadmin.write_filters(str(keys), {})

        print("\n[11] 未注册设备也能用（只验证 HMAC）")
        r = await phone.get(f"{base}/v1/inbox?since=0", headers={"X-Device-Id": "fresh-device"})
        check(r.status_code == 200, f"未注册设备自动登记 ({r.status_code})")
        r = await phone.get(f"{base}/v1/auth/whoami", headers={"X-Device-Id": "fresh-device"})
        data = r.json()
        check(
            r.status_code == 200 and data["key"]["scopes"] == ["push", "receive"]
            and data["device"] == "fresh-device",
            f"whoami 返回权限 ({r.status_code}, {data.get('key')})",
        )

    server.should_exit = True
    await asyncio.gather(task, return_exceptions=True)
    if failures:
        print(f"\nFAILED: {len(failures)} 项")
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
