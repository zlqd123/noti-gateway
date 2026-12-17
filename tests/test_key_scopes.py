"""密钥用途分离：push 密钥不能订阅收件箱，receive 密钥不能发送；无 scope 的旧密钥两者皆可。

自带 uvicorn 与临时 SQLite。

用法：python tests\\test_key_scopes.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _hmac import HmacClient  # noqa: E402

PORT = 10122
PUSH = "push-secret-0000000000000000000000000000"
RECV = "receive-secret-00000000000000000000000000"
BOTH = "both-secret-11111111111111111111111111111"

CONFIG = f"""
server: {{ host: 127.0.0.1, port: {PORT} }}
auth: {{ keys_file: "KEYS_PATH" }}
limits: {{ per_source_per_minute: 600, per_target_per_minute: 600, per_target_per_day: 100000 }}
dedup: {{ enabled: false }}
dispatch: {{ poll_interval: 0.05, concurrency: 4, max_attempts: 2, retry_base: 0.2, retry_max: 1.0 }}
devices: {{ heartbeat: 1 }}
targets:
  - id: device:all
    type: device
    device: "*"
routes:
  - source: ["*"]
    targets: [device:all]
"""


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
    tmp = Path(tempfile.mkdtemp(prefix="noti-scopes-"))
    keys = tmp / "keys.conf"
    keys.write_text(
        f"pushkey {PUSH} kind=hmac source=push scope=push\n"
        f"recvkey {RECV} kind=hmac source=recv scope=receive\n"
        f"bothkey {BOTH} kind=hmac source=both\n",
        encoding="utf-8",
    )
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(CONFIG.replace("KEYS_PATH", str(keys).replace("\\", "/")), encoding="utf-8")
    os.environ["NOTI_DB"] = str(tmp / "scopes.db")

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

    async with HmacClient(secret=PUSH, key_id="pushkey", timeout=15) as push, \
            HmacClient(secret=RECV, key_id="recvkey", timeout=15) as recv, \
            HmacClient(secret=BOTH, key_id="bothkey", timeout=15) as both:

        print("\n[1] 注册设备（receive 密钥）")
        r = await recv.post(f"{base}/v1/devices/register", json={
            "device_id": "scopedev", "name": "Scope", "group": "phone",
        }, headers={"X-Device-Id": "scopedev"})
        check(r.status_code == 200, f"注册成功 ({r.status_code})")

        print("\n[2] 发送接口只认 push")
        r = await push.post(f"{base}/n/x", json={"title": "push 可发"})
        check(r.status_code == 202, f"push 密钥发送 202 ({r.status_code})")
        r = await recv.post(f"{base}/n/x", json={"title": "receive 不可发"})
        check(r.status_code == 403, f"receive 密钥发送被拒 403 ({r.status_code})")

        print("\n[3] 接收接口只认 receive")
        messages = []
        for _ in range(40):  # 投递是异步的：轮询到设备收件箱出现为止
            r = await recv.get(f"{base}/v1/inbox?since=0", headers={"X-Device-Id": "scopedev"})
            if r.status_code == 200 and r.json()["messages"]:
                messages = r.json()["messages"]
                break
            await asyncio.sleep(0.1)
        check(r.status_code == 200 and len(messages) == 1,
              f"receive 密钥可订阅 ({r.status_code}, {len(messages)} 条)")
        r = await push.get(f"{base}/v1/inbox?since=0", headers={"X-Device-Id": "scopedev"})
        check(r.status_code == 403, f"push 密钥订阅被拒 403 ({r.status_code})")

        print("\n[4] 无 scope 的旧密钥保持兼容")
        r = await both.post(f"{base}/n/x", json={"title": "both 可发"})
        check(r.status_code == 202, f"both 发送 202 ({r.status_code})")
        r = await both.get(f"{base}/v1/inbox?since=0", headers={"X-Device-Id": "scopedev"})
        check(r.status_code == 200, f"both 订阅 200 ({r.status_code})")

        print("\n[5] 健康检查免鉴权")
        r = await both.get(f"{base}/_health")
        check(r.status_code == 200, "无签名 200")

        print("\n[6] whoami：任何有效密钥都能查自己的能力")
        r = await push.get(f"{base}/v1/auth/whoami")
        data = r.json()
        check(r.status_code == 200 and data["key"]["scopes"] == ["push"],
              f"push 密钥 whoami ({r.status_code}, {data.get('key')})")
        r = await recv.get(f"{base}/v1/auth/whoami")
        check(r.status_code == 200 and r.json()["key"]["scopes"] == ["receive"], "receive 密钥 whoami")
        r = await push.get(f"{base}/v1/inbox", headers={"X-Device-Id": "scopedev"})
        check(r.status_code == 403, f"push 仍然不能订阅 ({r.status_code})")

    server.should_exit = True
    await asyncio.gather(task, return_exceptions=True)
    if failures:
        print(f"\nFAILED: {len(failures)} 项")
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
