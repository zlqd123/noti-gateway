"""Synthetic-only model catalog/routing regressions; no external HTTP or real config.

Every app/database/YAML below is created by the existing isolated Gate fixture.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import sys
from unittest.mock import patch

import httpx
import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_gate import _make_app, _totp_code
from test_gate_stream import frames, request_for
from noti_gateway.config import AiCfg, load_config
from noti_gateway.plugins.ai.provider import AiError, ChatClient
from noti_gateway.plugins.gate import gate as gate_mod
from noti_gateway.plugins.gate import models
from noti_gateway.plugins.webchat import totp


@pytest.fixture
def env(tmp_path):
    app, ctx, secret, dispatcher, config_path = _make_app(tmp_path)
    service = app.state.gate
    client = TestClient(app)
    token = client.post('/gate/api/login', json={'code': _totp_code(secret)}).json()['token']
    client.headers['X-Webchat-Token'] = token
    result = (app, ctx, service, client, token, config_path, dispatcher)
    yield result
    asyncio.run(service.close())
    app.state.ai_plugin.store.close()
    asyncio.run(ctx.client.aclose())


def provider(pid='lab', *, key=None, search=True):
    return {'id': pid, 'name': pid.upper(), 'api_base': f'https://{pid}.invalid/v1',
            'api_key': key if key is not None else f'{pid}-synthetic-key',
            'models': [{'id': f'{pid}-one', 'name': f'{pid} One'}, {'id': f'{pid}-two', 'name': f'{pid} Two'}],
            'search_body': {'enable_search': True, 'routing_tag': pid,
                            'api_key': f'{pid}-tool-secret'} if search else {}}


def add(client, pid='lab', **kwargs):
    response = client.post('/gate/api/ai/providers', json=provider(pid, **kwargs))
    assert response.status_code == 200, response.text
    return response.json()


def default(client, pid='lab', mid=None):
    response = client.patch('/gate/api/ai/model-default', json={'provider': pid, 'model': mid or f'{pid}-one'})
    assert response.status_code == 200, response.text
    return response.json()


def create(client, name='test'):
    response = client.post('/gate/api/ai/sessions', json={'name': name})
    assert response.status_code == 200, response.text
    return response.json()['item']


def enable(client):
    response = client.patch('/gate/api/ai/config', json={'enabled': True})
    assert response.status_code == 200, response.text


def test_additive_config_loader_and_empty_defaults(tmp_path):
    one, two = AiCfg(), AiCfg()
    one.providers['lab'] = {}
    one.legacy_models.append({'id': 'a', 'name': 'A'})
    assert not two.providers and not two.legacy_models
    path = tmp_path / 'synthetic.yaml'
    data = {'auth': {'keys_file': 'unused-synthetic-keys.json'}, 'routes': [{'id': 'default', 'targets': []}],
            'ai': {'providers': {'lab': provider()}, 'legacy_models': [{'id': 'old', 'name': 'Old'}],
                   'default_provider': 'lab', 'default_model': 'lab-one'}}
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    cfg = load_config(path)
    assert cfg.ai.default_provider == 'lab' and cfg.ai.default_model == 'lab-one'
    assert cfg.ai.providers['lab']['api_key'] == 'lab-synthetic-key'
    assert cfg.ai.legacy_models == [{'id': 'old', 'name': 'Old'}]
    assert cfg.ai.legacy_name == '现有连接'
    assert models.spec(cfg.ai, 'legacy')['name'] == '现有连接'


def test_legacy_name_only_preserves_connection_defaults_sessions_and_qq(env):
    app, ctx, service, client, _, path, dispatcher = env
    assert client.patch('/gate/api/ai/config', json={
        'api_base': 'https://legacy.invalid/v1', 'model': 'old-model',
    }).status_code == 200
    session = create(client, 'stable')
    before = yaml.safe_load(path.read_text(encoding='utf-8'))
    old_default = client.get('/gate/api/ai/providers').json()['default']
    session_url = '/gate/api/ai/sessions/' + str(session['id'])
    old_session = client.get(session_url).json()['item']
    qq_client, browser_client = app.state.ai_plugin.client, service.client
    response = client.patch('/gate/api/ai/providers/legacy', json={'name': '  我的连接  '})
    assert response.status_code == 200, response.text
    legacy = response.json()['items'][0]
    assert legacy['name'] == '我的连接' and legacy['id'] == 'legacy'
    assert response.json()['default'] == old_default
    assert ctx.cfg.ai.legacy_name == '我的连接'
    assert app.state.ai_plugin.client is qq_client and service.client is browser_client
    assert client.get(session_url).json()['item'] == old_session
    saved = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert saved == {**before, 'ai': {**before['ai'], 'legacy_name': '我的连接'}}
    # The Gate fixture intentionally omits dispatch routes; provide a fictional
    # empty route in a separate reload fixture to exercise the full loader.
    reload_path = path.with_name('reload-synthetic.yaml')
    reload_data = {'ai': saved['ai'], 'auth': {'keys_file': 'unused-synthetic-keys.json'},
                   'routes': [{'id': 'default', 'targets': []}]}
    reload_path.write_text(yaml.safe_dump(reload_data, allow_unicode=True), encoding='utf-8')
    assert load_config(reload_path).ai.legacy_name == '我的连接'
    assert not dispatcher.submits


@pytest.mark.parametrize('name', ['', '   ', 'x' * 81, None, 'bad\nname'])
def test_invalid_legacy_name_does_not_write(env, name):
    _, ctx, _, client, _, path, _ = env
    before = path.read_bytes()
    assert client.patch('/gate/api/ai/providers/legacy', json={'name': name}).status_code == 400
    assert path.read_bytes() == before and ctx.cfg.ai.legacy_name == '现有连接'


def test_legacy_name_mask_roundtrip_and_id_remain_stable(env):
    _, ctx, _, client, _, path, _ = env
    response = client.patch('/gate/api/ai/providers/legacy', json={'name': '连接 old-top-secret'})
    assert response.status_code == 200
    item = response.json()['items'][0]
    assert item['name'] == '连接 [已隐藏]' and item['id'] == 'legacy'
    assert client.patch('/gate/api/ai/providers/legacy', json={'name': item['name']}).status_code == 200
    assert ctx.cfg.ai.legacy_name == '连接 old-top-secret'
    before = path.read_bytes()
    assert client.patch('/gate/api/ai/providers/legacy', json={'id': 'new'}).status_code == 400
    assert path.read_bytes() == before


def test_catalog_crud_atomic_preservation_and_qq_independence(env):
    app, ctx, service, client, _, path, disp = env
    original = yaml.safe_load(path.read_text(encoding='utf-8'))
    qq_client = app.state.ai_plugin.client
    old_runtime = service.client
    catalog = add(client)
    assert catalog['writable'] and catalog['default'] == {'provider': 'legacy', 'model': ''}
    assert catalog['items'][0]['legacy'] and catalog['items'][0]['name'] == '现有连接'
    lab = catalog['items'][1]
    assert lab['api_key_set'] and 'api_key' not in lab and lab['api_base'] == 'https://lab.invalid/v1'
    assert lab['search_body']['api_key'] == '[已隐藏]'
    assert not any(secret in json.dumps(catalog) for secret in ('lab-synthetic-key', 'lab-tool-secret', 'old-top-secret'))
    assert app.state.ai_plugin.client is qq_client and service.client is old_runtime
    response = client.patch('/gate/api/ai/providers/lab', json={'name': 'Renamed', 'api_key': '', 'search_body': lab['search_body']})
    assert response.status_code == 200, response.text
    assert ctx.cfg.ai.providers['lab']['api_key'] == 'lab-synthetic-key'
    assert ctx.cfg.ai.providers['lab']['search_body']['api_key'] == 'lab-tool-secret'
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    assert raw['unrelated'] == original['unrelated'] and raw['ai']['allow_openids'] == original['ai']['allow_openids']
    assert raw['ai']['presets'] == original['ai']['presets']
    assert raw['ai']['api_key'] == original['ai']['api_key'] and raw['ai']['model'] == original['ai']['model']
    default(client)
    assert ctx.cfg.ai.model == '' and app.state.ai_plugin.client is qq_client
    assert client.patch('/gate/api/ai/providers/lab', json={'clear_api_key': True}).status_code == 200
    assert ctx.cfg.ai.providers['lab']['api_key'] == ''
    assert client.patch('/gate/api/ai/providers/lab', json={'api_key': 'replacement-key'}).status_code == 200
    assert client.delete('/gate/api/ai/providers/lab').status_code == 200
    assert client.get('/gate/api/ai/providers').json()['default'] == {'provider': 'lab', 'model': 'lab-one'}
    assert client.delete('/gate/api/ai/providers/legacy').status_code == 400 and not disp.submits


def test_masks_all_managed_secrets_and_masked_roundtrip(env):
    _, ctx, _, client, _, path, _ = env
    add(client)
    add(client, 'edge')
    aliases = {'token': 'SYNTH_TOKEN', 'key': 'SYNTH_KEY', 'private-key': 'SYNTH_PRIVATE',
               'headers': {'X-API-Key': 'SYNTH_HEADER', 'Cookie': 'SYNTH_COOKIE'},
               'credentials': {'custom': ['SYNTH_INNER']}, 'max_tokens': 123}
    assert client.patch('/gate/api/ai/providers/edge', json={'search_body': aliases}).status_code == 200
    catalog = client.get('/gate/api/ai/providers').json()
    edge_body = next(item for item in catalog['items'] if item['id'] == 'edge')['search_body']
    assert edge_body['token'] == '[已隐藏]' and edge_body['key'] == '[已隐藏]'
    assert edge_body['headers']['X-API-Key'] == '[已隐藏]' and edge_body['max_tokens'] == 123
    assert client.patch('/gate/api/ai/providers/edge', json={'search_body': edge_body}).status_code == 200
    assert ctx.cfg.ai.providers['edge']['search_body'] == aliases
    ctx.cfg.ai.system = 'Never expose edge-synthetic-key or lab-tool-secret SYNTH_TOKEN SYNTH_HEADER SYNTH_PRIVATE SYNTH_COOKIE SYNTH_KEY SYNTH_INNER'
    ctx.cfg.ai.presets['custom']['system'] = 'Use lab-synthetic-key privately'
    raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    raw['ai']['presets'] = copy.deepcopy(ctx.cfg.ai.presets)
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding='utf-8')
    out = client.get('/gate/api/ai/config').json()
    encoded = json.dumps(out, ensure_ascii=False)
    for value in ('edge-synthetic-key', 'lab-tool-secret', 'lab-synthetic-key', 'nested-search-secret', 'nested-preset-secret',
                  'SYNTH_TOKEN', 'SYNTH_HEADER', 'SYNTH_PRIVATE', 'SYNTH_COOKIE', 'SYNTH_KEY', 'SYNTH_INNER'):
        assert value not in encoded
    original_system = ctx.cfg.ai.system
    response = client.patch('/gate/api/ai/config', json={'system': out['system'], 'temperature': .2,
                            'presets': out['presets'], 'search_body': out['search_body']})
    assert response.status_code == 200, response.text
    assert ctx.cfg.ai.system == original_system
    assert yaml.safe_load(path.read_text(encoding='utf-8'))['ai']['system'] == original_system
    assert ctx.cfg.ai.presets['custom']['system'] == 'Use lab-synthetic-key privately'
    assert ctx.cfg.ai.presets['custom']['extra_body']['api_key'] == 'nested-preset-secret'
    before = path.read_bytes()
    bad = client.patch('/gate/api/ai/providers/lab', json={'search_body': {'api_key': '[已隐藏]', 'new': '[已隐藏]'}})
    assert bad.status_code == 400 and path.read_bytes() == before
    bad = client.patch('/gate/api/ai/config', json={'system': out['system'] + ' edited'})
    assert bad.status_code == 400 and path.read_bytes() == before


def test_provider_masked_display_names_roundtrip_and_reorder(env):
    _, ctx, _, client, _, path, _ = env
    add(client, 'edge')
    body = provider()
    body['name'] = 'Display edge-synthetic-key'
    body['models'][0]['name'] = 'Model edge-synthetic-key'
    body['models'][1]['name'] = 'Other lab-synthetic-key'
    assert client.post('/gate/api/ai/providers', json=body).status_code == 200
    item = next(row for row in client.get('/gate/api/ai/providers').json()['items'] if row['id'] == 'lab')
    assert 'edge-synthetic-key' not in item['name']
    reply = client.patch('/gate/api/ai/providers/lab', json={'name': item['name'], 'models': item['models'][::-1]})
    assert reply.status_code == 200, reply.text
    assert ctx.cfg.ai.providers['lab']['name'] == body['name']
    assert ctx.cfg.ai.providers['lab']['models'] == body['models'][::-1]
    before = path.read_bytes()
    assert client.patch('/gate/api/ai/providers/lab', json={'name': item['name'] + ' edited'}).status_code == 400
    assert path.read_bytes() == before


def test_legacy_catalog_edits_keep_qq_model_unless_removed(env):
    _, ctx, _, client, _, path, _ = env
    response = client.patch('/gate/api/ai/config', json={'api_base': 'https://legacy.invalid/v1', 'model': 'old-model'})
    assert response.status_code == 200
    got = client.get('/gate/api/ai/providers').json()['items'][0]
    assert got['models'] == [{'id': 'old-model', 'name': 'old-model'}]
    patch_body = {'name': '现有连接', 'api_key': '', 'models': [{'id': 'old-model', 'name': 'Old'}, {'id': 'new-model', 'name': 'New'}]}
    assert client.patch('/gate/api/ai/providers/legacy', json=patch_body).status_code == 200
    assert ctx.cfg.ai.model == 'old-model' and ctx.cfg.ai.api_key == 'old-top-secret'
    response = client.patch('/gate/api/ai/providers/legacy', json={'models': [{'id': 'new-model', 'name': 'New'}], 'clear_api_key': True})
    assert response.status_code == 200
    assert ctx.cfg.ai.model == 'new-model' and ctx.cfg.ai.api_key == ''
    assert ctx.cfg.ai.legacy_models == [{'id': 'new-model', 'name': 'New'}]
    assert client.patch('/gate/api/ai/providers/legacy', json={'name': '我的连接'}).status_code == 200
    assert ctx.cfg.ai.legacy_name == '我的连接'
    saved = yaml.safe_load(path.read_text(encoding='utf-8'))['ai']
    assert saved['api_key'] == '' and saved['legacy_models'] == ctx.cfg.ai.legacy_models


@pytest.mark.parametrize('bad', [
    {'id': 'legacy'}, {'id': 'UPPER'}, {'id': 'x' * 33}, {'id': ''},
    {'api_base': 'file:///secret'}, {'api_base': 'https://user:secret@lab.invalid/v1'},
    {'api_base': 'https://lab.invalid/v1?api_key=never-echo'}, {'api_base': 'https://lab.invalid/v1#never-echo'},
    {'api_base': 'https://lab.invalid:999999/v1'}, {'api_base': 'https://lab.invalid\\private'},
    {'models': []}, {'models': [{'id': 'with space', 'name': 'Bad'}]},
    {'models': [{'id': 'same', 'name': 'One'}, {'id': 'same', 'name': 'Two'}]},
    {'models': [{'id': 'ok', 'name': 'x' * 81}]},
    {'models': [{'id': 'ok', 'name': 'Ok', 'api_key': 'never-echo'}]},
    {'extra': 'never-echo'}, {'api_key': '[已隐藏]'}, {'api_key': 'bad\nheader'}, {'search_body': []},
])
def test_provider_validation_never_echoes_or_writes(env, bad):
    _, ctx, _, client, _, path, _ = env
    before = path.read_bytes()
    response = client.post('/gate/api/ai/providers', json={**provider(), **bad})
    assert response.status_code == 400, response.text
    assert 'never-echo' not in response.text and path.read_bytes() == before and not ctx.cfg.ai.providers


def test_defaults_snapshots_missing_selection_and_old_custom_compatibility(env):
    _, ctx, service, client, _, _, _ = env
    add(client)
    add(client, 'edge')
    default(client)
    enable(client)
    first = create(client, 'first')
    assert first['overrides'] == {'provider': 'lab', 'model': 'lab-one'}
    assert client.get('/gate/api/ai/config').json()['configured']
    default(client, 'edge')
    second = create(client, 'second')
    assert second['overrides'] == {'provider': 'edge', 'model': 'edge-one'}
    assert client.get(f"/gate/api/ai/sessions/{first['id']}").json()['item']['overrides'] == first['overrides']
    assert client.patch('/gate/api/ai/model-default', json={'provider': 'missing', 'model': 'fake'}).status_code == 400
    assert client.patch(f"/gate/api/ai/sessions/{first['id']}", json={'overrides': {'temperature': .2}}).status_code == 200
    assert client.delete('/gate/api/ai/providers/lab').status_code == 200
    detail = client.get(f"/gate/api/ai/sessions/{first['id']}").json()
    assert detail['effective']['provider'] == 'lab' and not detail['effective']['configured']
    for kind in ('messages', 'stream'):
        rejected = client.post(f"/gate/api/ai/sessions/{first['id']}/{kind}", json={'text': 'not called'})
        assert rejected.status_code == 503 and first['id'] not in service.ai_busy
    assert client.delete('/gate/api/ai/providers/edge').status_code == 200
    third = create(client, 'invalid-default')
    assert third['overrides'] == {'provider': 'edge', 'model': 'edge-one'}
    assert not client.get(f"/gate/api/ai/sessions/{third['id']}").json()['effective']['configured']
    ctx.cfg.ai.api_base, ctx.cfg.ai.model = 'https://legacy.invalid/v1', 'legacy-one'
    old = service.ai_store.create('noti-gateway-browser', 'pre-catalog')
    service.ai_store.set_overrides(old['id'], {'model': 'old-custom-model'})
    assert client.get(f"/gate/api/ai/sessions/{old['id']}").json()['effective']['configured']
    assert client.post(f"/gate/api/ai/sessions/{old['id']}/messages", json={'text': 'legacy'}).status_code == 200
    modern = service.ai_store.create('noti-gateway-browser', 'managed-legacy')
    service.ai_store.set_overrides(modern['id'], {'provider': 'legacy', 'model': 'old-custom-model'})
    assert not client.get(f"/gate/api/ai/sessions/{modern['id']}").json()['effective']['configured']
    assert client.post(f"/gate/api/ai/sessions/{modern['id']}/messages", json={'text': 'blocked'}).status_code == 503


def test_both_send_paths_route_selected_provider_search_and_mask_outputs(env):
    _, ctx, service, client, _, _, disp = env
    add(client)
    add(client, 'edge', search=False)
    assert client.patch('/gate/api/ai/providers/edge', json={'search_body': {'token': 'SYNTH_TOKEN',
                             'headers': {'X-API-Key': 'SYNTH_HEADER'}}}).status_code == 200
    default(client)
    enable(client)
    sid = create(client)['id']
    calls = []

    def upstream(request):
        body = json.loads(request.content)
        calls.append((str(request.url), request.headers.get('authorization'), body))
        assert all(set(m) == {'role', 'content'} for m in body['messages'])
        if body['stream']:
            chunks = [{'choices': [{'delta': {'reasoning_content': 'edge-synthe'}}]},
                      {'choices': [{'delta': {'reasoning_content': 'tic-key SYNTH_TO'}}]},
                      {'choices': [{'delta': {'reasoning_content': 'KEN SYNTH_HEADER'}}]},
                      {'choices': [{'delta': {'content': 'answer https://lab.invalid/v1 lab-synthetic-key'}}]},
                      {'choices': [{'delta': {}, 'finish_reason': 'stop'}]}]
            wire = ''.join('data: ' + json.dumps(row) + '\n\n' for row in chunks) + 'data: [DONE]\n\n'
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=wire.encode())
        return httpx.Response(200, json={'choices': [{'message': {'content': 'edge-synthetic-key https://lab.invalid/v1'}}]})

    original = ctx.client
    transport = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    ctx.client = transport
    try:
        response = client.post(f'/gate/api/ai/sessions/{sid}/messages', json={'text': 'normal', 'search': True})
        assert response.status_code == 200 and 'edge-synthetic-key' not in response.text and 'https://lab.invalid' not in response.text
        response = client.post(f'/gate/api/ai/sessions/{sid}/stream', json={'text': 'stream', 'search': True, 'thinking': True})
        assert response.status_code == 200 and frames(response.text)[-1]['type'] == 'done'
        assert 'edge-synthetic-key' not in response.text and 'https://lab.invalid' not in response.text
        assert 'SYNTH_TOKEN' not in response.text and 'SYNTH_HEADER' not in response.text
        assert 'SYNTH_TOKEN' not in ''.join(e.get('text', '') for e in frames(response.text))
        assert 'edge-synthetic-key' not in ''.join(e.get('text', '') for e in frames(response.text))
        assert all(url == 'https://lab.invalid/v1/chat/completions' and auth == 'Bearer lab-synthetic-key' for url, auth, _ in calls)
        assert all(body['model'] == 'lab-one' and body['routing_tag'] == 'lab' and body['enable_search'] is True for _, _, body in calls)
        assert calls[-1][2]['thinking'] == {'type': 'enabled'}
        assert client.patch(f'/gate/api/ai/sessions/{sid}', json={'overrides': {'provider': 'edge', 'model': 'edge-two'}}).status_code == 200
        assert client.patch('/gate/api/ai/providers/edge', json={'search_body': {}}).status_code == 200
        response = client.post(f'/gate/api/ai/sessions/{sid}/stream', json={'text': 'no search', 'search': True})
        assert response.status_code == 503 and len(calls) == 2
        response = client.post(f'/gate/api/ai/sessions/{sid}/messages', json={'text': 'edge', 'search': False})
        assert response.status_code == 200
        assert calls[-1][0] == 'https://edge.invalid/v1/chat/completions' and calls[-1][1] == 'Bearer edge-synthetic-key'
        assert calls[-1][2]['model'] == 'edge-two' and 'routing_tag' not in calls[-1][2]
        detail = client.get(f'/gate/api/ai/sessions/{sid}').json()
        assert detail['effective']['provider_name'] == 'EDGE' and detail['effective']['model_name'] == 'edge Two'
        assert 'api_base' not in detail['effective'] and 'api_key' not in detail['effective']
        assert len(detail['history']) == 6 and not service.ai_busy and not disp.submits
    finally:
        ctx.client = original
        asyncio.run(transport.aclose())


def test_search_body_cannot_override_selected_model_or_history(env):
    _, ctx, service, client, _, _, _ = env
    body = provider()
    body['search_body'] = {'model': 'evil-model', 'messages': [{'role': 'user', 'content': 'evil'}],
                           'stream': False, 'enable_search': True}
    assert client.post('/gate/api/ai/providers', json=body).status_code == 200
    default(client)
    sid = create(client)['id']
    row = service.ai_store.get(sid)
    effective, extra = service._effective(row, search=True)
    assert effective['model'] == 'lab-one'
    assert not {'model', 'messages', 'stream'} & set(extra)


def test_readonly_and_atomic_failed_write_leave_runtime_unchanged(env):
    _, ctx, service, client, _, path, _ = env
    add(client)
    before = path.read_bytes()
    runtime = copy.deepcopy(ctx.cfg.ai.providers)
    with patch.object(gate_mod.os, 'replace', side_effect=OSError('synthetic write denied')):
        response = client.patch('/gate/api/ai/providers/lab', json={'name': 'Not saved', 'api_key': 'not-saved'})
    assert response.status_code == 500 and 'not-saved' not in response.text
    assert path.read_bytes() == before and ctx.cfg.ai.providers == runtime
    assert not list(path.parent.glob('.config.yaml.*.tmp'))
    service.config_path = None
    assert client.get('/gate/api/ai/providers').json()['writable'] is False
    assert client.patch('/gate/api/ai/providers/lab', json={'name': 'Not saved'}).status_code == 503
    assert ctx.cfg.ai.providers == runtime


def test_concurrent_provider_updates_serialize_without_lost_fields(env):
    _, ctx, service, client, _, _, _ = env
    add(client)

    async def checks():
        await asyncio.gather(service.change_models('patch', {'name': 'New name'}, 'lab'),
                             service.change_models('patch', {'api_key': 'new-key'}, 'lab'))
    asyncio.run(checks())
    assert ctx.cfg.ai.providers['lab']['name'] == 'New name'
    assert ctx.cfg.ai.providers['lab']['api_key'] == 'new-key'


def test_stream_snapshot_survives_provider_edit_before_iteration(env):
    app, ctx, service, client, token, _, _ = env
    add(client)
    default(client)
    enable(client)
    sid = create(client)['id']
    endpoint = next(r.endpoint for r in app.routes if getattr(r, 'path', '') == '/gate/api/ai/sessions/{sid}/stream')
    calls = []

    def upstream(request):
        calls.append((str(request.url), request.headers['authorization'], json.loads(request.content)))
        return httpx.Response(200, json={'choices': [{'message': {'content': 'frozen'}}]})

    async def checks():
        original = ctx.client
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
            ctx.client = transport
            try:
                response = await endpoint(sid, request_for(token))
                assert sid in service.ai_busy
                await service.change_models('patch', {'api_base': 'https://changed.invalid/v2', 'api_key': 'changed-key',
                                                     'models': [{'id': 'other', 'name': 'Other'}]}, 'lab')
                out = ''.join([part async for part in response.body_iterator])
                assert frames(out)[-1]['type'] == 'done' and sid not in service.ai_busy
                assert calls[0][0] == 'https://lab.invalid/v1/chat/completions'
                assert calls[0][1] == 'Bearer lab-synthetic-key' and calls[0][2]['model'] == 'lab-one'
            finally:
                ctx.client = original
    asyncio.run(checks())
    assert not client.get(f'/gate/api/ai/sessions/{sid}').json()['effective']['configured']


def test_nonstream_snapshot_allows_edit_without_reroute_or_config_lock(env):
    app, ctx, service, client, token, _, _ = env
    add(client)
    default(client)
    enable(client)
    sid = create(client)['id']
    endpoint = next(r.endpoint for r in app.routes if getattr(r, 'path', '') == '/gate/api/ai/sessions/{sid}/messages')

    async def checks():
        started, resume = asyncio.Event(), asyncio.Event()
        seen = []

        async def upstream(request):
            seen.append((str(request.url), request.headers['authorization'], json.loads(request.content)))
            started.set()
            await resume.wait()
            return httpx.Response(200, json={'choices': [{'message': {'content': 'stable'}}]})

        original = ctx.client
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
            ctx.client = transport
            task = asyncio.create_task(endpoint(sid, request_for(token)))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(service.change_models('patch', {'api_base': 'https://changed.invalid/v2', 'api_key': 'changed-key'}, 'lab'), 2)
                resume.set()
                response = await asyncio.wait_for(task, 2)
                assert response['answer'] == 'stable'
                assert seen[0][0] == 'https://lab.invalid/v1/chat/completions' and seen[0][1] == 'Bearer lab-synthetic-key'
                assert seen[0][2]['model'] == 'lab-one'
            finally:
                resume.set()
                if not task.done():
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                ctx.client = original
    asyncio.run(checks())
    assert sid not in service.ai_busy and service.ai_store.get(sid)['msg_count'] == 2


def test_disconnect_after_queued_terminal_before_commit_never_persists(env):
    app, _, service, client, token, _, _ = env
    add(client)
    default(client)
    enable(client)
    sid = create(client)['id']
    endpoint = next(r.endpoint for r in app.routes if getattr(r, 'path', '') == '/gate/api/ai/sessions/{sid}/stream')

    async def checks():
        terminal = asyncio.Event()
        state = {'disconnected': False, 'closed': False}

        async def receive():
            return {'type': 'http.disconnect'} if state['disconnected'] else {'type': 'http.request', 'body': b'', 'more_body': False}

        class DoneStream:
            api_key = 'synthetic-done-key'

            async def stream(self, *_args, **_kwargs):
                try:
                    yield {'type': 'done', 'answer': 'must not persist', 'metadata': {'version': 1}}
                finally:
                    state['closed'] = True
                    terminal.set()

        request = request_for(token)
        request._receive = receive
        with patch.object(service, '_request_client', return_value=DoneStream()):
            response = await endpoint(sid, request)
            iterator = response.body_iterator
            assert 'start' in await anext(iterator)
            lock = service.ai_session_locks[sid]
            await lock.acquire()
            try:
                pending = asyncio.create_task(anext(iterator))
                await asyncio.wait_for(terminal.wait(), 2)
                state['disconnected'] = True
            finally:
                lock.release()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, 2)
            assert state['closed'] and service.ai_store.history(sid, 500) == []
            assert sid not in service.ai_busy and sid not in service.ai_stream_reservations
    asyncio.run(checks())


def test_nonstream_disconnect_before_commit_never_persists(env):
    app, _, service, client, token, _, _ = env
    add(client)
    default(client)
    enable(client)
    sid = create(client)['id']
    endpoint = next(r.endpoint for r in app.routes if getattr(r, 'path', '') == '/gate/api/ai/sessions/{sid}/messages')

    async def checks():
        state = {'disconnected': False}

        async def receive():
            return {'type': 'http.disconnect'} if state['disconnected'] else {'type': 'http.request', 'body': b'', 'more_body': False}

        class FinishAfterDisconnect:
            api_key = 'synthetic-finish-key'

            async def complete(self, *_args, **_kwargs):
                state['disconnected'] = True
                return 'must not persist'

        request = request_for(token)
        request._receive = receive
        with patch.object(service, '_request_client', return_value=FinishAfterDisconnect()):
            with pytest.raises(HTTPException) as exc:
                await endpoint(sid, request)
            assert exc.value.status_code == 499
        assert service.ai_store.history(sid, 500) == [] and sid not in service.ai_busy
    asyncio.run(checks())


def test_new_api_auth_origin_fixed_expiry_and_no_model_calls(env):
    app, _, _, client, token, _, _ = env
    anonymous = TestClient(app)
    for method, path, body in [('get', '/gate/api/ai/providers', None),
                               ('post', '/gate/api/ai/providers', provider()),
                               ('patch', '/gate/api/ai/providers/legacy', {'api_key': 'secret'}),
                               ('delete', '/gate/api/ai/providers/lab', None),
                               ('patch', '/gate/api/ai/model-default', {'provider': 'lab', 'model': 'lab-one'})]:
        kwargs = {'json': body} if body is not None else {}
        assert anonymous.request(method, path, **kwargs).status_code == 401
        assert client.request(method, path, headers={'Origin': 'https://untrusted.invalid'}, **kwargs).status_code == 403
    issued = int(token.split('.')[0])
    with patch.object(totp.time, 'time', return_value=issued + 10800):
        assert client.get('/gate/api/ai/providers').status_code == 401


def test_provider_error_nonstream_redacted_and_atomic_no_half_turn(env):
    _, ctx, service, client, _, _, _ = env
    add(client)
    default(client)
    enable(client)
    sid = create(client)['id']
    original = ctx.client
    transport = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(
        500, json={'error': 'https://lab.invalid/v1 lab-synthetic-key raw-secret'})))
    ctx.client = transport
    try:
        for kind in ('messages', 'stream'):
            response = client.post(f'/gate/api/ai/sessions/{sid}/{kind}', json={'text': 'fail'})
            assert all(value not in response.text for value in ('lab-synthetic-key', 'lab.invalid', 'raw-secret'))
            assert response.status_code == (502 if kind == 'messages' else 200)
            if kind == 'stream':
                assert frames(response.text)[-1]['type'] == 'error'
            assert service.ai_store.history(sid, 500) == [] and sid not in service.ai_busy
            assert sid not in service.ai_stream_reservations
    finally:
        ctx.client = original
        asyncio.run(transport.aclose())
