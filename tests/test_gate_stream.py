"""Offline Gate SSE, persistence, auth, cancellation and legacy-compatibility tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from test_gate import _make_app, _totp_code
from noti_gateway.plugins.ai.provider import AiError
from noti_gateway.plugins.ai.store import AiStore
from noti_gateway.plugins.webchat import totp


class FakeStream:
    api_key = 'offline-test-key'

    def __init__(self, mode='success'):
        self.mode = mode
        self.calls = []
        self.closed = False

    async def stream(self, messages, **params):
        self.calls.append((messages, params))
        try:
            yield {'type': 'status', 'phase': 'generating', 'message': '正在生成'}
            yield {'type': 'reasoning', 'text': '分析'}
            yield {'type': 'delta', 'text': '答复'}
            if self.mode == 'hang':
                await asyncio.Future()
            if self.mode == 'error':
                raise AiError('raw endpoint https://private.invalid offline-test-key')
            if self.mode == 'eof':
                return
            yield {'type': 'tool', 'id': 'tool-1', 'name': 'search', 'status': 'observed'}
            yield {'type': 'done', 'answer': '答复 offline-test-key', 'metadata': {
                'version': 1, 'reasoning': '分析 offline-test-key', 'thinking_ms': 12,
                'elapsed_ms': 45, 'streamed': True,
                'tools': [{'id': 'tool-1', 'name': 'search', 'status': 'observed'}],
            }}
        finally:
            self.closed = True


def frames(text):
    return [json.loads(row[6:]) for row in text.splitlines() if row.startswith('data: ')]


def configured(tmp_path):
    app, ctx, secret, disp, _ = _make_app(tmp_path)
    service = app.state.gate
    ctx.cfg.ai.enabled = True
    ctx.cfg.ai.api_base = 'https://offline.invalid/v1'
    ctx.cfg.ai.model = 'offline-model'
    ctx.cfg.ai.search_body = {'_deepseek_web': {'mode': 'server', 'search': True, 'read_url': True}}
    service.client = FakeStream()
    client = TestClient(app)
    token = client.post('/gate/api/login', json={'code': _totp_code(secret)}).json()['token']
    client.headers['X-Webchat-Token'] = token
    sid = client.post('/gate/api/ai/sessions', json={'name': 'stream'}).json()['item']['id']
    return app, ctx, service, client, token, sid, disp


def close_app(app, ctx):
    asyncio.run(app.state.gate.close())
    app.state.ai_plugin.store.close()
    asyncio.run(ctx.client.aclose())


def test_stream_contract_and_legacy_history(tmp_path):
    app, ctx, service, client, token, sid, disp = configured(tmp_path)
    try:
        preset = {'extra_body': {'_deepseek_web': {'mode': 'server'},
                                 'tools': [{'type': 'deepseek_web_search'}], 'web_search_options': {}}}
        service.presets['web'] = preset
        service.ai_store.set_preset(sid, 'web')
        url = f'/gate/api/ai/sessions/{sid}/stream'
        response = client.post(url, json={'text': ' 问题 ', 'thinking': True, 'search': False})
        assert response.status_code == 200 and 'text/event-stream' in response.headers['content-type']
        assert response.headers['cache-control'] == 'no-store'
        assert response.headers['x-accel-buffering'] == 'no'
        events = frames(response.text)
        assert [e['seq'] for e in events] == list(range(len(events)))
        assert len({e['request_id'] for e in events}) == 1
        assert events[0]['type'] == 'start' and events[0]['thinking'] is True
        assert events[-1]['type'] == 'done' and events[-1]['item']['message_count'] == 2
        assert 'offline-test-key' not in response.text
        messages, params = service.client.calls[-1]
        assert messages[-1] == {'role': 'user', 'content': '问题'}
        assert params['extra_body'] == {'thinking': {'type': 'enabled'}}
        assert preset['extra_body']['_deepseek_web'] == {'mode': 'server'}
        detail = client.get(f'/gate/api/ai/sessions/{sid}').json()['history']
        assert detail[1]['metadata']['thinking_ms'] == 12
        assert 'offline-test-key' not in json.dumps(detail)
        assert all(set(row) == {'role', 'content'} for row in service.ai_store.history(sid, 500))
        assert sid not in service.ai_busy and service.client.closed and not disp.submits
        service.ai_store.set_preset(sid, '')
        response = client.post(url, json={'text': '联网', 'thinking': False, 'search': True})
        assert frames(response.text)[-1]['type'] == 'done'
        messages, params = service.client.calls[-1]
        assert params['extra_body']['_deepseek_web']['mode'] == 'server'
        assert params['extra_body']['thinking'] == {'type': 'disabled'}
        assert all(set(row) == {'role', 'content'} for row in messages)
        assert ctx.cfg.ai.search is False  # per-turn switches never patch global config
        assert service.ai_counters == {'requests': 2, 'answered': 2, 'failed': 0}
    finally:
        close_app(app, ctx)


def test_real_chat_client_to_gate_stream(tmp_path):
    import httpx
    from noti_gateway.plugins.ai.provider import ChatClient

    app, ctx, service, client, _, sid, disp = configured(tmp_path)
    calls = []

    def upstream(request):
        body = json.loads(request.content)
        calls.append(body)
        assert str(request.url) == 'https://offline.invalid/v1/chat/completions'
        assert body['stream'] is True and body['thinking'] == {'type': 'enabled'}
        assert all(set(message) == {'role', 'content'} for message in body['messages'])
        chunks = [
            {'choices': [{'delta': {'reasoning_content': '先分析。'}}]},
            {'choices': [{'delta': {'content': '整合答复。'}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
        ]
        payload = ''.join('data: ' + json.dumps(chunk, ensure_ascii=False) + '\r\n\r\n' for chunk in chunks)
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                              content=(payload + 'data: [DONE]\r\n\r\n').encode())

    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    service.client = ChatClient(transport_client, 'https://offline.invalid/v1', 'integration-test-key', 5)
    try:
        response = client.post(f'/gate/api/ai/sessions/{sid}/stream',
                               json={'text': '整合', 'thinking': True, 'search': False})
        events = frames(response.text)
        assert response.status_code == 200 and events[-1]['type'] == 'done'
        assert ''.join(row['text'] for row in events if row['type'] == 'reasoning') == '先分析。'
        assert ''.join(row['text'] for row in events if row['type'] == 'delta') == '整合答复。'
        metadata = events[-1]['metadata']
        assert metadata['streamed'] is True and metadata['thinking_ms'] >= 0 and metadata['tools'] == []
        detail = client.get(f'/gate/api/ai/sessions/{sid}').json()
        last = detail['history'][-1]
        assert isinstance(last.get('ts'), float)
        assert {k: v for k, v in last.items() if k != 'ts'} == {'role': 'assistant', 'content': '整合答复。', 'metadata': metadata}
        assert len(calls) == 1 and not disp.submits and not service.ai_busy
    finally:
        asyncio.run(transport_client.aclose())
        close_app(app, ctx)


def test_stream_validation_auth_and_failures(tmp_path):
    app, ctx, service, client, token, sid, disp = configured(tmp_path)
    url = f'/gate/api/ai/sessions/{sid}/stream'
    try:
        assert TestClient(app).post(url, json={'text': 'x'}).status_code == 401
        for body in ({'text': ''}, {'text': 'x', 'thinking': 1}, {'text': 'x', 'search': 'true'},
                     {'text': 'x', 'secret': 'never-echo'}, {'text': 'x' * 4001}):
            response = client.post(url, json=body)
            assert response.status_code == 400 and 'never-echo' not in response.text
        assert client.post(url, json={'text': 'x'}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
        foreign = service.ai_store.create('qq-principal', 'private')['id']
        assert client.post(f'/gate/api/ai/sessions/{foreign}/stream', json={'text': 'x'}).status_code == 404
        assert client.post('/gate/api/ai/sessions/99999/stream', json={'text': 'x'}).status_code == 404
        ctx.cfg.ai.search_body = {}
        assert client.post(url, json={'text': 'x', 'search': True}).status_code == 503
        assert sid not in service.ai_busy
        for mode in ('error', 'eof'):
            service.client = FakeStream(mode)
            response = client.post(url, json={'text': mode, 'search': False, 'thinking': False})
            events = frames(response.text)
            assert events[-1]['type'] == 'error' and not any(e['type'] == 'done' for e in events)
            assert all(value not in response.text for value in ('offline-test-key', 'private.invalid', 'raw endpoint'))
            assert service.ai_store.history(sid, 500) == []
            assert sid not in service.ai_busy and service.client.closed
        assert not disp.submits
        issued = int(token.split('.')[0])
        with patch.object(totp.time, 'time', return_value=issued + 10800):
            assert client.post(url, json={'text': 'x'}).status_code == 401
    finally:
        close_app(app, ctx)


def request_for(token, text='cancel'):
    scope = {'type': 'http', 'method': 'POST', 'path': '/offline', 'scheme': 'http',
             'query_string': b'', 'headers': [(b'host', b'testserver'), (b'x-webchat-token', token.encode())],
             'server': ('testserver', 80), 'client': ('127.0.0.1', 1234), 'asgi': {'version': '3.0', 'spec_version': '2.0'}}
    request = Request(scope)
    request._body = json.dumps({'text': text, 'thinking': True, 'search': False}).encode()
    return request


def test_stream_busy_cancellation_and_idle_expiry(tmp_path):
    app, ctx, service, client, token, sid, _ = configured(tmp_path)
    endpoint = next(r.endpoint for r in app.routes if getattr(r, 'path', '') == '/gate/api/ai/sessions/{sid}/stream')

    async def checks():
        service.client = FakeStream('hang')
        response = await endpoint(sid, request_for(token))
        assert sid in service.ai_busy
        try:
            await endpoint(sid, request_for(token))
            assert False, 'overlapping requests must fail before streaming'
        except HTTPException as exc:
            assert exc.status_code == 409
        it = response.body_iterator
        assert '"type": "start"' in await anext(it)
        assert '"type": "status"' in await anext(it)
        await it.aclose()
        assert sid not in service.ai_busy and service.client.closed
        assert service.ai_store.history(sid, 500) == []

        service.client = FakeStream('hang')
        response = await endpoint(sid, request_for(token))
        it = response.body_iterator
        await anext(it)
        await anext(it)
        issued = int(token.split('.')[0])
        with patch.object(totp.time, 'time', return_value=issued + 10800):
            expired = await anext(it)
            assert frames(expired)[0]['code'] == 'auth_expired'
            await it.aclose()
        assert sid not in service.ai_busy and service.client.closed
        assert service.ai_store.history(sid, 500) == []

        # A silent provider still loses authorization without waiting for another event.
        class SilentStream(FakeStream):
            async def stream(self, messages, **params):
                self.ready = asyncio.Event()
                self.calls.append((messages, params))
                try:
                    yield {'type': 'status', 'phase': 'connecting', 'message': '等待'}
                    self.ready.set()
                    await asyncio.Future()
                finally:
                    self.closed = True

        service.client = SilentStream()
        response = await endpoint(sid, request_for(token))
        it = response.body_iterator
        await anext(it)
        await anext(it)
        await service.client.ready.wait()
        # Begin the idle read while still authorized, then expire the existing token.
        waiting = asyncio.create_task(anext(it))
        await asyncio.sleep(0)
        issued = int(token.split('.')[0])
        with patch.object(totp.time, 'time', return_value=issued + 10800):
            assert await asyncio.wait_for(waiting, 2) == ': keepalive\n\n'
            assert frames(await anext(it))[0]['code'] == 'auth_expired'
            await it.aclose()
        assert service.client.closed and sid not in service.ai_busy
        assert service.ai_store.history(sid, 500) == []

        # Actual StreamingResponse ASGI disconnect cancels producer and frees busy.
        service.client = FakeStream('hang')
        req = request_for(token)
        response = await endpoint(sid, req)
        disconnected = asyncio.Event()
        async def send(message):
            if message['type'] == 'http.response.body' and b'"type": "delta"' in message.get('body', b''):
                disconnected.set()
        async def receive():
            await disconnected.wait()
            return {'type': 'http.disconnect'}
        await asyncio.wait_for(response(req.scope, receive, send), 3)
        assert service.client.closed and sid not in service.ai_busy
        assert service.ai_store.history(sid, 500) == []

        # ASGI 2.4 signals disconnect with send() OSError, even before first byte.
        from starlette.requests import ClientDisconnect
        for at_start in (True, False):
            service.client = FakeStream('hang')
            req = request_for(token)
            req.scope['asgi']['spec_version'] = '2.4'
            response = await endpoint(sid, req)
            async def fail_send(message):
                if (at_start and message['type'] == 'http.response.start') or (
                        not at_start and message['type'] == 'http.response.body'
                        and b'"type": "delta"' in message.get('body', b'')):
                    raise OSError('socket closed')
            try:
                await response(req.scope, receive, fail_send)
                assert False, 'failed send must disconnect'
            except ClientDisconnect:
                pass
            assert sid not in service.ai_busy and not service.ai_stream_reservations
            assert not service.client.calls if at_start else service.client.closed
            assert service.ai_store.history(sid, 500) == []

        # Finishing an old response must not clear a newer reservation.
        service.client = FakeStream('hang')
        old = await endpoint(sid, request_for(token))
        await anext(old.body_iterator)
        await old.body_iterator.aclose()
        newer = await endpoint(sid, request_for(token))
        old.release()
        assert sid in service.ai_busy
        await anext(newer.body_iterator)
        await newer.body_iterator.aclose()
        assert sid not in service.ai_busy
    try:
        asyncio.run(checks())
    finally:
        close_app(app, ctx)


def test_additive_store_migration_and_atomic_pairs(tmp_path):
    path = tmp_path / 'old.sqlite'
    with sqlite3.connect(path) as old:
        old.executescript('''CREATE TABLE ai_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL);''')
        old.execute('INSERT INTO ai_messages (session_id,role,content,ts) VALUES (1,?,?,?)', ('user', 'old', time.time()))
    store = AiStore(str(path))
    try:
        session = store.create('test', 'test')
        assert session['id'] == 1
        old_rows = store.history_detail(1, 10)
        assert [(row['role'], row['content']) for row in old_rows] == [('user', 'old')]
        assert isinstance(old_rows[0]['ts'], float)
        store.append_pair(1, 'new', 'answer', {'version': 1, 'reasoning': 'observed', 'thinking_ms': 5})
        assert store.history_detail(1, 10)[-1]['metadata']['thinking_ms'] == 5
        assert all(set(row) == {'role', 'content'} for row in store.history(1, 10))
        before = store.history(1, 10)
        try:
            store.append_pair(1, 'not saved', 'not saved', {'bad': float('nan')})
            assert False
        except ValueError:
            pass
        assert store.history(1, 10) == before
        store.delete(1)
        try:
            store.append_pair(1, 'orphan', 'orphan', {})
            assert False
        except ValueError:
            pass
        assert store.history(1, 10) == []
    finally:
        store.close()
    reopened = AiStore(str(path))
    reopened.close()
