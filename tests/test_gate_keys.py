"""Gate 密钥管理 API：TOTP 登录 → 固定密码解锁 → 读取/生成/停用/删除。

自带 uvicorn、临时 SQLite 与临时密钥表。

用法：python tests\\test_gate_keys.py
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import struct
import sys
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PORT = 10123
TOTP_SECRET = "JBSWY3DPEHPK3PXP"
FIXED_PASSWORD = "test-password-123"


def totp(secret: str = TOTP_SECRET) -> str:
    key = base64.b32decode(secret, casefold=True)
    counter = int(time.time() // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (
        ((digest[offset] & 0x7F) << 24)
        | (digest[offset + 1] << 16)
        | (digest[offset + 2] << 8)
        | digest[offset + 3]
    ) % 1_000_000
    return str(code).zfill(6)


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
    from noti_gateway.keyadmin import hash_password

    tmp = Path(tempfile.mkdtemp(prefix="noti-gatekeys-"))
    keys = tmp / "keys.conf"
    keys.write_text(
        "seedkey " + "a" * 64 + " kind=hmac source=seed scope=push # name=种子\n",
        encoding="utf-8",
    )
    config = f"""
server: {{ host: 127.0.0.1, port: {PORT} }}
auth: {{ keys_file: "{str(keys).replace(chr(92), '/')}" }}
limits: {{ per_source_per_minute: 600, per_target_per_minute: 600, per_target_per_day: 100000 }}
dedup: {{ enabled: false }}
dispatch: {{ poll_interval: 0.05, concurrency: 2, max_attempts: 2, retry_base: 0.2, retry_max: 1.0 }}
targets:
  - id: hook:x
    type: webhook
    url: "http://127.0.0.1:9/never"
bots:
- id: main
  remark: 测试机器人
  app_id: "123456"
  client_secret: "bot-secret"
  targets:
  - id: qq:me
    remark: 手机
    user_openid: "openid-x"
    msg_type: 0
routes:
  - source: ["*"]
    targets: [hook:x]
plugins: [webchat]
webchat: {{ enabled: true, totp_secret: "{TOTP_SECRET}", data_dir: "{str(tmp / 'webchat').replace(chr(92), '/')}" }}
keyadmin: {{ enabled: true, password_hash: "{hash_password(FIXED_PASSWORD)}", unlock_minutes: 30 }}
"""
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(config, encoding="utf-8")
    os.environ["NOTI_DB"] = str(tmp / "gatekeys.db")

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

    async with httpx.AsyncClient(timeout=20) as c:
        print("\n[1] TOTP 登录")
        r = await c.post(f"{base}/gate/api/login", json={"code": totp()})
        check(r.status_code == 200 and r.json().get("ok"), f"登录成功 ({r.status_code})")
        session = r.json()["token"]
        h = {"X-Webchat-Token": session}

        print("\n[2] 固定密码解锁")
        r = await c.get(f"{base}/gate/api/keys", headers=h)
        check(r.status_code == 401, f"未解锁被拒 ({r.status_code})")
        r = await c.post(f"{base}/gate/api/keys/unlock", json={"password": "wrong"}, headers=h)
        check(r.status_code == 401, f"错误密码被拒 ({r.status_code})")
        r = await c.post(f"{base}/gate/api/keys/unlock", json={"password": FIXED_PASSWORD}, headers=h)
        check(r.status_code == 200 and r.json().get("token"), f"解锁成功 ({r.status_code})")
        kh = {**h, "X-Keys-Token": r.json()["token"]}

        print("\n[3] 读取现有密钥")
        r = await c.get(f"{base}/gate/api/keys", headers=kh)
        data = r.json()
        check(r.status_code == 200 and [k["id"] for k in data["keys"]] == ["seedkey"],
              f"列出 seedkey ({r.status_code})")
        check(data["keys"][0]["name"] == "种子", "名称来自行尾注释")
        check("a" * 8 not in str(data["keys"][0]), "密钥不回显")

        print("\n[4] 生成新密钥")
        r = await c.post(f"{base}/gate/api/keys", headers=kh, json={
            "name": "手机接收", "scopes": ["receive"], "passphrase": "abc123",
        })
        created = r.json()
        check(r.status_code == 200 and len(created.get("secret", "")) == 64, f"生成 ({r.status_code})")
        kid = created["key"]["id"]
        check(created["key"]["scopes"] == ["receive"], "用途为 receive")
        r = await c.post(f"{base}/gate/api/keys", headers=kh, json={
            "name": "短口令", "scopes": ["push"], "passphrase": "123",
        })
        check(r.status_code == 400, f"短口令被拒 ({r.status_code})")
        r = await c.post(f"{base}/gate/api/keys", headers=kh, json={
            "name": "非法用途", "scopes": ["admin"], "passphrase": "abc123",
        })
        check(r.status_code == 400, f"非法用途被拒 ({r.status_code})")

        print("\n[5] 修改与删除")
        r = await c.patch(f"{base}/gate/api/keys/{kid}", headers=kh, json={"enabled": False})
        check(r.status_code == 200 and r.json()["key"]["enabled"] is False, f"停用 ({r.status_code})")
        r = await c.delete(f"{base}/gate/api/keys/{kid}", headers=kh)
        check(r.status_code == 200, f"删除 ({r.status_code})")
        r = await c.get(f"{base}/gate/api/keys", headers=kh)
        check([k["id"] for k in r.json()["keys"]] == ["seedkey"], "列表已恢复")

        print("\n[6] 按密钥配置通知过滤")
        r = await c.patch(f"{base}/gate/api/keys/seedkey/filters", headers=kh, json={
            "min_level": "warn", "categories": ["agent"], "muted_sources": ["watch"], "enabled": True,
        })
        check(r.status_code == 200 and r.json()["filters"]["min_level"] == "warn",
              f"保存过滤 ({r.status_code})")
        check(r.json()["source"] == "seed", "过滤按 source 归属")
        r = await c.get(f"{base}/gate/api/keys", headers=kh)
        row = next(k for k in r.json()["keys"] if k["id"] == "seedkey")
        check(row["filters"]["categories"] == ["agent"], "列表回显过滤")
        r = await c.patch(f"{base}/gate/api/keys/seedkey/filters", headers=kh, json={})
        check(r.status_code == 200 and r.json()["filters"] == {}, "清空过滤")

        print("\n[7] QQ 机器人（双端）")
        r = await c.get(f"{base}/gate/api/qq", headers=kh)
        bots = r.json()["bots"]
        check(r.status_code == 200 and bots and bots[0]["id"] == "main", f"列出机器人 ({r.status_code})")
        check(bots[0]["targets"][0]["id"] == "qq:me", "列出目标")
        check("bot-secret" not in str(bots), "凭据不回显")
        r = await c.patch(f"{base}/gate/api/qq/targets/qq:me", headers=kh, json={"msg_type": 2})
        check(r.status_code == 200 and r.json()["restart_required"] is True,
              f"修改目标配置 ({r.status_code})")
        import yaml as _yaml
        saved = _yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8"))
        check(saved["bots"][0]["targets"][0]["msg_type"] == 2, "config.yaml 已写入新值")
        r = await c.patch(f"{base}/gate/api/qq/targets/qq:me/filters", headers=kh, json={"min_level": "warn"})
        check(r.status_code == 200 and r.json()["filters"]["min_level"] == "warn",
              f"保存 QQ 目标过滤 ({r.status_code})")
        r = await c.get(f"{base}/gate/api/qq", headers=kh)
        check(r.json()["bots"][0]["targets"][0]["filters"]["min_level"] == "warn", "过滤回显")

    server.should_exit = True
    await asyncio.gather(task, return_exceptions=True)
    if failures:
        print(f"\nFAILED: {len(failures)} 项")
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
