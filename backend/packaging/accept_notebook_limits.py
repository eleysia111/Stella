"""B4 controlled-upstream acceptance, intentionally outside the 300s pytest gate."""
from __future__ import annotations
import base64
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
import httpx
from fastapi.testclient import TestClient
from app.main import create_app
from app.role_registry import RoleRegistryStore
from app.role_notebook import CHAPTERS
from stella.memory.store import MemoryStore
from test_role_registry_api import API_KEY
from test_role_drafts import create, avatar
from test_role_ai_stream import activate, AsyncChunks


def sample():
    chapters = dict.fromkeys(CHAPTERS, '')
    beginnings = {
        'identity': '她叫白龙。',
        'personality_history': '她没有其他过去。',
        'speaking_style': '她说短句。',
        'home_world': '她住在书房。',
        'daily_life': '每周一08:30在书房读书',
    }
    for chapter, prefix in beginnings.items():
        marker = '\n末尾校验：' + chapter
        fill_length = 20000 - len(prefix) - len(marker)
        filler = '已有设定保持不变。'
        chapters[chapter] = prefix + (filler * (fill_length // len(filler) + 1))[:fill_length] + marker
    assert sum(map(len, chapters.values())) == 100000
    return chapters


def evidence(chapters, chapter, quote):
    start = chapters[chapter].index(quote)
    return {'chapter_id': chapter, 'start': start, 'end': start + len(quote), 'quote': quote}


def run():
    with tempfile.TemporaryDirectory(prefix='b4-limits-') as temp:
        directory = Path(temp)
        runtime = SimpleNamespace(data_dir=directory, config=SimpleNamespace(role_id='shiroha'))
        runtime.store = MemoryStore(directory / 'memory.sqlite3', default_role_id='shiroha').open()
        app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY,
                         desktop_encryption_key=base64.urlsafe_b64encode(b'L' * 32))
        chapters = sample()
        captured = []
        output = {
            'home_world': {'places': [evidence(chapters, 'home_world', '书房')]},
            'daily_life': {'activities': [{
                'description': evidence(chapters, 'daily_life', '每周一08:30在书房读书'),
                'material': evidence(chapters, 'daily_life', '读书'),
                'place': evidence(chapters, 'daily_life', '书房'),
            }]},
        }
        hang = AsyncChunks(hang=True)
        mode = {'timeout': False}
        def upstream(request):
            body = json.loads(request.content)
            captured.append({'bytes': len(request.content), 'body': body})
            assert json.loads(body['messages'][1]['content'])['chapters'] == {
                c: chapters[c] for c in ('home_world', 'daily_life')}
            if mode['timeout']:
                return httpx.Response(200, stream=hang)
            return httpx.Response(200, json={'choices': [{'message': {
                'content': json.dumps(output, ensure_ascii=False)}, 'finish_reason': 'stop'}]})
        app.state.role_ai_transport = httpx.MockTransport(upstream)
        results = []
        try:
            with TestClient(app, base_url='http://127.0.0.1', headers={'X-API-Key': API_KEY}) as client:
                activate(app)
                for role, timeout in (('maximum-ok', False), ('maximum-timeout', True)):
                    mode['timeout'] = timeout
                    create(client, role); assert avatar(client, role).status_code == 201
                    endpoint = '/api/v1/roles/' + role + '/notebook'
                    view = client.get(endpoint).json()['data']
                    request_body = {k: view[k] for k in ('notebook_version', 'source_revision')} | {'chapters': chapters}
                    saved = client.put(endpoint, json=request_body)
                    assert saved.status_code == 200, saved.text
                    current = saved.json()['data']
                    registry = RoleRegistryStore(runtime)
                    before = registry.package_files(role)
                    record = registry.require_role(role)
                    pending = app.state.desktop.pending_restarts()
                    payload = {k: current[k] for k in ('notebook_version', 'source_revision')} | {'operation_id': str(uuid4())}
                    started = time.perf_counter()
                    response = client.post(endpoint + '/apply', json=payload)
                    seconds = time.perf_counter() - started
                    result = {'case': role, 'chapter_characters': 100000,
                              'save_request_bytes': len(saved.request.content),
                              'upstream_request_bytes': captured[-1]['bytes'], 'seconds': round(seconds, 3),
                              'http': response.status_code}
                    if timeout:
                        assert 89 <= seconds < 100, seconds
                        assert response.status_code == 504, response.text
                        assert response.json()['error']['code'] == 'UPSTREAM_TIMEOUT', response.text
                        assert hang.closed
                        assert registry.package_files(role) == before
                        assert registry.require_role(role) == record
                        assert app.state.desktop.pending_restarts() == pending
                        count = len(captured)
                        retry = client.post(endpoint + '/apply', json=payload)
                        assert retry.status_code == 504 and len(captured) == count, retry.text
                        assert retry.json()['error']['details']['replayed']
                        result.update(atomic=True, upstream_closed=True, replay_without_new_call=True)
                    else:
                        assert response.status_code == 200, response.text
                        assert seconds < 90
                        files = registry.package_files(role)
                        assert chapters['identity'].encode() in files['persona/prompt.txt']
                        assert chapters['personality_history'].encode() in files['persona/prompt.txt']
                        import yaml
                        assert yaml.safe_load(files['persona/rules.yaml'])['rules'] == chapters['speaking_style']
                        final = client.get(endpoint).json()['data']
                        assert final['chapters'] == chapters and not final['unapplied_changes'] and not final['out_of_sync']
                        result.update(input_preserved=True, atomic=True)
                    results.append(result)
                    print(json.dumps(result, ensure_ascii=True), flush=True)
        finally:
            runtime.store.close()
    return results


if __name__ == '__main__':
    run()
