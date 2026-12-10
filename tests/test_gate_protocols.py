"""Synthetic protocol catalog and routing coverage; no production config/network/model calls."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import AiCfg
from noti_gateway.plugins.gate import models
from noti_gateway.plugins.gate import gate as gate_mod
from test_gate import _make_app, _totp_code


def provider(pid="responses", protocol="response"):
    return {
        "id": pid,
        "name": "Synthetic Responses",
        "api_base": "https://api.example.test/v1",
        "api_key": "dummy",
        "protocol": protocol,
        "models": [{"id": "synthetic-model", "name": "Synthetic model"}],
        "search_body": {},
    }


def test_protocol_default_and_unknown_is_not_silently_chat():
    cfg = AiCfg(api_base="https://api.example.test/v1", model="chat-model",
                legacy_models=[{"id": "chat-model", "name": "Chat"}])
    assert models.spec(cfg, models.LEGACY)["protocol"] == "chat"
    cfg.providers["broken"] = provider("broken", "future-protocol")
    selected = models.selection(cfg, "broken", "synthetic-model")
    assert selected["protocol"] == "future-protocol"
    assert selected["configured"] is False
    assert models.catalog(cfg, writable=False)["items"][-1]["protocol"] == "future-protocol"
    with pytest.raises(HTTPException):
        models.protocol("future-protocol")
    with pytest.raises(HTTPException):
        models.provider_patch({"protocol": "future-protocol"})


def test_protocol_catalog_create_patch_persists_and_roundtrips(tmp_path):
    app, ctx, secret, _disp, config_path = _make_app(tmp_path)
    service = app.state.gate
    client = TestClient(app)
    # _make_app returns a synthetic TOTP secret; no production credentials are read.
    token = client.post("/gate/api/login", json={"code": _totp_code(secret)})
    assert token.status_code == 200, token.text
    client.headers["X-Webchat-Token"] = token.json()["token"]
    try:
        created = client.post("/gate/api/ai/providers", json=provider()).json()
        item = next(row for row in created["items"] if row["id"] == "responses")
        assert item["protocol"] == "response"
        assert client.patch("/gate/api/ai/providers/responses", json={"protocol": "oc-response"}).status_code == 200
        reread = client.get("/gate/api/ai/providers").json()
        assert next(row for row in reread["items"] if row["id"] == "responses")["protocol"] == "oc-response"
        raw = config_path.read_text(encoding="utf-8")
        assert "protocol: oc-response" in raw
        bad = client.patch("/gate/api/ai/providers/responses", json={"protocol": "not-supported"})
        assert bad.status_code == 400
    finally:
        asyncio.run(service.close())
        asyncio.run(ctx.client.aclose())


def test_managed_client_receives_protocol_and_stable_session_id(tmp_path):
    app, ctx, _secret, _disp, _path = _make_app(tmp_path)
    service = app.state.gate
    try:
        ctx.cfg.ai.providers["responses"] = provider()
        effective = {"provider": "responses", "model": "synthetic-model"}
        client = service._request_client(effective, session_id="42")
        assert client.protocol == "response"
        assert client.session_id == "42"
        second = service._request_client(effective, session_id="42")
        assert second is not client
        assert second.session_id == client.session_id == "42"
    finally:
        asyncio.run(service.close())
        asyncio.run(ctx.client.aclose())


def test_legacy_chat_client_keeps_default_protocol():
    cfg = AiCfg()
    assert getattr(cfg, "protocol", "chat") == "chat"
    assert models.provider_patch({"name": "Existing", "api_base": "", "models": [{"id": "m"}]}, legacy=True)["models"]
