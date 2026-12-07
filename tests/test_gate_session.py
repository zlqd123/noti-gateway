"""Regression: current-document authentication and non-sliding three-hour TTL."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import hmac
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_gate import _make_app, _totp_code
from noti_gateway.plugins.webchat import totp
from noti_gateway.plugins.webchat.web import _run_ws


def test_hard_expiry():
    secret = totp.generate_secret()
    issued = int(time.time())
    with patch.object(totp.time, 'time', return_value=issued):
        token, ttl = totp.issue_session(secret, 365)
        other, _ = totp.issue_session(secret, 365)
    assert token != other and ttl == 10800
    with patch.object(totp.time, 'time', return_value=issued + ttl - 0.01):
        assert totp.verify_session(secret, token, 365)
    with patch.object(totp.time, 'time', return_value=issued + ttl):
        assert not totp.verify_session(secret, token, 365)
    with patch.object(totp.time, 'time', return_value=issued - 1):
        assert not totp.verify_session(secret, token, 365)
    legacy_sig = hmac.new(('webchat-session:' + secret).encode(), str(issued).encode(), hashlib.sha256).hexdigest()
    assert not totp.verify_session(secret, f'{issued}.{legacy_sig}', 365)
    for bad in ('', None, 'x' * 200, token + '.extra'):
        assert not totp.verify_session(secret, bad, 365)


def test_cookie_rejected_and_expired_http(tmp_path):
    app, ctx, secret, _, _ = _make_app(tmp_path)
    client = TestClient(app)
    login = client.post('/gate/api/login', json={'code': _totp_code(secret)})
    data = login.json()
    assert data['ok'] and data['expires_in'] == 10800
    token = data['token']
    assert login.headers['cache-control'] == 'no-store'
    assert not any(cookie.name == 'noti_gate_session' for cookie in client.cookies.jar)
    paths = ('/gate/api/overview', '/gate/api/reminders', '/gate/api/ai/sessions', '/webchat/api/chats', '/gate/webchat/api/chats')
    client.cookies.set('noti_gate_session', token)
    for path in paths:
        assert client.get(path).status_code == 401
        assert client.get(path, headers={'X-Webchat-Token': token}).status_code == 200
    with client.websocket_connect('/gate/webchat/ws', subprotocols=['noti-gate', token]) as ws:
        assert ws.accepted_subprotocol == 'noti-gate'
        assert ws.receive_json()['type'] == 'hello'
    try:
        with client.websocket_connect('/gate/webchat/ws'):
            raise AssertionError('cookie-only WS must be rejected')
    except WebSocketDisconnect as error:
        assert error.code == 4401
    issued = int(token.split('.')[0])
    with patch.object(totp.time, 'time', return_value=issued + 10800):
        for path in paths:
            assert client.get(path, headers={'X-Webchat-Token': token}).status_code == 401
    asyncio.run(app.state.gate.close())
    app.state.ai_plugin.store.close()
    asyncio.run(ctx.client.aclose())


async def _ws_expiry():
    secret = totp.generate_secret()
    issued = int(time.time())
    with patch.object(totp.time, 'time', return_value=issued - 10799.98):
        token, _ = totp.issue_session(secret)
    class Store:
        released = False
        def subscribe(self): return asyncio.Queue()
        def unsubscribe(self, _): self.released = True
    class Socket:
        closed = None
        async def accept(self, subprotocol=None): self.protocol = subprotocol
        async def send_json(self, _): pass
        async def receive(self): await asyncio.Future()
        async def close(self, code, reason): self.closed = code
    from types import SimpleNamespace
    store, ws = Store(), Socket()
    ctx = SimpleNamespace(secret=secret, session_days=7, store=store, status=None)
    # A signed token within its final second must close even with an idle queue.
    await asyncio.wait_for(_run_ws(ws, ctx, token, 'noti-gate'), timeout=2)
    assert ws.closed == 4401 and store.released


def main():
    from tempfile import TemporaryDirectory
    test_hard_expiry()
    with TemporaryDirectory() as folder:
        test_cookie_rejected_and_expired_http(Path(folder))
    asyncio.run(_ws_expiry())
    print('PASS refresh cookie rejection, nonce, 3h boundary, HTTP and idle WebSocket expiry')

if __name__ == '__main__':
    main()
