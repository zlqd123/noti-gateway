"""Gate API integration tests: ASGI auth, reminders, AI, config safety, no external calls."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from noti_gateway.config import AiCfg, AgentsCfg, RemindersCfg, WebchatCfg
from noti_gateway.plugins import PluginCtx
from noti_gateway.plugins.gate import setup as setup_gate
from noti_gateway.plugins.webchat import totp
from noti_gateway.plugins.webchat.store import ChatStore
from noti_gateway.plugins.webchat.web import setup as setup_webchat


class FakeDispatcher:
    def __init__(self):
        self.submits = []

    def stats(self):
        return {"pending": 0}

    async def submit(self, *args, **kwargs):
        self.submits.append((args, kwargs))
        return {"queued": True}


class FakeStore:
    async def stats(self):
        return {"pending": 0, "dead": 0}


def _totp_code(secret: str) -> str:
    key = base64.b32decode(secret, casefold=True)
    return totp._hotp(key, int(time.time()) // totp.TOTP_STEP)


def _make_app(tmp_path: Path):
    secret = totp.generate_secret()
    database = tmp_path / "gate.sqlite"
    config_path = tmp_path / "config.yaml"
    persisted = {
        "unrelated": {"keep": [1, "yes"]},
        "ai": {
            "enabled": False,
            "api_base": "",
            "api_key": "old-top-secret",
            "model": "",
            "allow_openids": ["owner-openid"],
            "search_body": {"provider": {"api_key": "nested-search-secret"}, "max_tokens": 321},
            "presets": {"custom": {"max_tokens": 77, "temperature": 0.4,
                                     "extra_body": {"api_key": "nested-preset-secret"}}},
        },
    }
    config_path.write_text(yaml.safe_dump(persisted, allow_unicode=True, sort_keys=False), encoding="utf-8")
    cfg = SimpleNamespace(
        ai=AiCfg(enabled=False, api_base="", api_key="old-top-secret", model="", max_tokens=256,
                 allow_openids=["owner-openid"],
                 search_body={"provider": {"api_key": "nested-search-secret"}, "max_tokens": 321},
                 presets=persisted["ai"]["presets"]),
        reminders=RemindersCfg(enabled=True),
        webchat=WebchatCfg(enabled=True),
        agents=AgentsCfg(enabled=False),
    )
    cfg.config_path = str(config_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "fake answer"}}]})
    ))
    app = FastAPI()
    app.state.config_path = str(config_path)
    disp = FakeDispatcher()
    ctx = PluginCtx(app=app, cfg=cfg, db_path=str(database), hub=None, client=client,
                    disp=disp, store=FakeStore())

    async def no_send(*args, **kwargs):
        raise AssertionError("WebChat send must not be invoked by Gate tests")

    setup_webchat(app, ChatStore(persist=False) if False else ChatStore(), secret, 7,
                  no_send, no_send, lambda: {"qq-bot": False},
                  lambda _url: asyncio.sleep(0, result=None), lambda _url: False)
    ctx.stats_providers["agents"] = lambda: {
        "sources": ["dsh"], "quiet_hours": "23:00-07:00",
        "stats": {"dsh": {"seen": 3, "sent": 2, "quiet_dropped": 1, "private": "omit"}},
        "private": "omit",
    }
    setup_gate(ctx)
    return app, ctx, secret, disp, config_path


def test_gate_auth_reminders_ai_and_atomic_config(tmp_path):
    app, ctx, secret, disp, config_path = _make_app(tmp_path)
    service = app.state.gate
    anon = TestClient(app)
    assert anon.get("/gate/api/session").status_code == 401
    assert anon.get("/gate/api/overview").status_code == 401

    client = TestClient(app)
    login = client.post("/gate/api/login", json={"code": _totp_code(secret)})
    assert login.status_code == 200 and login.json()["ok"]
    assert login.json()["expires_in"] == 3 * 3600
    assert "max-age=0" in login.headers["set-cookie"].lower()
    assert login.headers["cache-control"] == "no-store"
    token = login.json()["token"]
    # A legacy cookie cannot authenticate a refreshed/new document.
    client.cookies.set("noti_gate_session", token)
    assert client.get("/gate/api/session").status_code == 401
    client.headers["X-Webchat-Token"] = token
    assert client.get("/gate/api/session").json() == {"ok": True}
    assert client.get("/gate/").status_code == 200
    for page_path in ("/gate/reminders", "/gate/ai"):
        assert client.get(page_path).status_code == 200
        assert client.head(page_path).status_code == 200

    # An explicit current-document token works for both WebChat route aliases.
    assert client.get("/webchat/api/chats").status_code == 200
    assert client.get("/gate/webchat/api/chats").status_code == 200
    assert client.get("/gate/webchat/").status_code == 200
    assert client.get("/gate/api/overview", headers={"Origin": "https://evil.invalid"}).status_code == 403

    overview = client.get("/gate/api/overview").json()
    assert overview["features"]["ai"] is False
    assert overview["ai"]["enabled"] is False
    assert overview["agents"]["sources"] == ["dsh"]
    assert overview["agents"]["stats"]["dsh"] == {"seen": 3, "sent": 2, "quiet_dropped": 1}

    # Existing parser and scheduler store are reused directly; no /schedule HTTP proxy or QQ send.
    created = client.post("/gate/api/reminders", json={"when": "30分钟后", "title": "test", "body": "body"})
    assert created.status_code == 200, created.text
    rid = created.json()["item"]["id"]
    listed = client.get("/gate/api/reminders?state=active").json()
    assert listed["timezone"] == "Asia/Shanghai" and any(x["id"] == rid for x in listed["items"])
    assert client.delete(f"/gate/api/reminders/{rid}").json() == {"ok": True, "id": rid}
    assert disp.submits == []

    # GET never returns the top-level key or nested credentials, and leaves max_tokens numeric.
    config = client.get("/gate/api/ai/config").json()
    serialized = json.dumps(config, ensure_ascii=False)
    for secret_value in ("old-top-secret", "nested-search-secret", "nested-preset-secret"):
        assert secret_value not in serialized
    assert config["api_key_set"] is True and "api_key" not in config
    assert config["search_body"]["provider"]["api_key"] == "[已隐藏]"
    assert config["search_body"]["max_tokens"] == 321
    assert config["presets"]["custom"]["max_tokens"] == 77
    assert config["presets"]["custom"]["extra_body"]["api_key"] == "[已隐藏]"

    # Invalid fields never echo the request value or alter the file.
    before = config_path.read_text(encoding="utf-8")
    bad = client.patch("/gate/api/ai/config", json={"api_key": "must-not-leak", "allow_openids": ["must-not-leak"]})
    assert bad.status_code == 400 and "must-not-leak" not in bad.text
    assert config_path.read_text(encoding="utf-8") == before
    bad_preset = client.patch("/gate/api/ai/config", json={"presets": {"bad": {"temperature": "not-number"}}})
    assert bad_preset.status_code == 400

    # Round-trip masked nested credentials preserves original values, and temperature:null is supported.
    patch = {"api_base": "https://llm.invalid/v1", "model": "mock-model", "enabled": True,
             "api_key": "new-top-secret", "temperature": None, "search": True,
             "search_body": config["search_body"], "presets": config["presets"]}
    saved = client.patch("/gate/api/ai/config", json=patch)
    assert saved.status_code == 200, saved.text
    assert saved.json()["api_key_set"] is True
    assert saved.json()["temperature"] is None
    assert saved.json()["search"] is True
    effective, _ = service._effective({"preset": "", "overrides": {}})
    assert effective["search"] is True
    effective, _ = service._effective({"preset": "", "overrides": {"search": False}})
    assert effective["search"] is False
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["unrelated"] == {"keep": [1, "yes"]}
    assert raw["ai"]["allow_openids"] == ["owner-openid"]
    assert raw["ai"]["api_key"] == "new-top-secret"
    assert raw["ai"]["search_body"]["provider"]["api_key"] == "nested-search-secret"
    assert raw["ai"]["presets"]["custom"]["extra_body"]["api_key"] == "nested-preset-secret"
    assert saved.json()["qq_integration_available"] is True and saved.json()["qq_enabled"] is True

    # Gate principal is distinct from any QQ user; IDs are checked for owner and busy locks.
    foreign = service.ai_store.create("A1" * 16, "qq-session")
    assert client.get(f"/gate/api/ai/sessions/{foreign['id']}").status_code == 404
    new = client.post("/gate/api/ai/sessions", json={"name": "Browser"})
    assert new.status_code == 200
    sid = new.json()["item"]["id"]
    service.ai_busy.add(sid)
    assert client.delete(f"/gate/api/ai/sessions/{sid}").status_code == 409
    service.ai_busy.discard(sid)

    # FakeTransport is the only provider; browser answer is persisted and never submitted to QQ.
    sent = client.post(f"/gate/api/ai/sessions/{sid}/messages", json={"text": "test question"})
    assert sent.status_code == 200 and sent.json()["answer"] == "fake answer", sent.text
    detail = client.get(f"/gate/api/ai/sessions/{sid}").json()
    assert [m["role"] for m in detail["history"]] == ["user", "assistant"]
    assert detail["item"]["message_count"] == 2
    assert disp.submits == []

    # Logout clears client-side authority and keeps anonymous requests protected.
    changed = client.patch(f"/gate/api/ai/sessions/{sid}", json={"overrides": {"temperature": 0.5, "system": None}})
    assert changed.status_code == 200
    # New webpage sessions snapshot their connection/model; later patches merge
    # unrelated overrides and remove only fields explicitly set to null.
    assert changed.json()["item"]["overrides"] == {
        "provider": "legacy", "model": "mock-model", "temperature": 0.5,
    }
    assert client.post(f"/gate/api/ai/sessions/{sid}/clear").json() == {"ok": True}
    assert client.post("/gate/api/logout", headers={"Origin": "http://testserver"}).json() == {"ok": True}
    client.headers.pop("X-Webchat-Token")
    assert client.get("/gate/api/session").status_code == 401

    # Release test-only SQLite and HTTP resources.
    asyncio.run(service.close())
    ctx.app.state.ai_plugin.store.close()
    asyncio.run(ctx.client.aclose())


def main() -> None:
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as temp_dir:
        test_gate_auth_reminders_ai_and_atomic_config(Path(temp_dir))
    print("PASS test_gate_auth_reminders_ai_and_atomic_config")


if __name__ == "__main__":
    main()
