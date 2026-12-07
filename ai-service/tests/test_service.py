import asyncio
import json
import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as service


def test_retrieval_returns_relevant_source_and_no_unrelated_text():
    sources = [service.Source(id="a", name="材料要求", text="源程序前后各30页，程序每页不少于50行。"),
               service.Source(id="b", name="午餐", text="餐厅今日提供咖啡和面包。")]
    hits = service.retrieve("源程序每页多少行", sources)
    assert hits and hits[0]["id"] == "a"
    assert all(hit["id"] != "b" for hit in hits)


def test_config_masks_key_and_preserves_it_when_blank(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setenv("SERVICE_TOKEN", "test-token")
    client = TestClient(service.app)
    assert client.get("/config").status_code == 401
    headers = {"X-Service-Token": "test-token"}
    r = client.put("/config", headers=headers, json={"base_url": "http://localhost:9000/v1", "model": "local", "api_key": "secret"})
    assert r.status_code == 200 and r.json()["api_key_set"]
    assert "secret" not in r.text and "api_key" not in r.json()
    client.put("/config", headers=headers, json={"model": "local-v2"})
    assert service.read_config().api_key == "secret"
    assert (service.CONFIG_PATH.stat().st_mode & 0o777) == 0o600
    client.put("/config", headers=headers, json={"clear_api_key": True})
    assert not service.read_config().api_key


def test_chat_completion_payload_and_actual_provider_response():
    seen = {}
    def handler(request):
        seen.update(json.loads(request.content))
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(200, json={"choices": [{"message": {"content": "测试模型的实际回答"}}], "usage": {"total_tokens": 12}})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await service.call_model(service.ModelConfig(base_url="http://model/v1", api_key="test-key", model="test", reasoning_effort="high"), [{"role": "user", "content": "问题"}], client)
    answer, usage = asyncio.run(run())
    assert answer == "测试模型的实际回答"
    assert seen["reasoning_effort"] == "high" and seen["stream"] is False
    assert usage["total_tokens"] == 12


def test_default_effort_is_omitted_for_compatible_models():
    def handler(request):
        assert "reasoning_effort" not in json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await service.call_model(service.ModelConfig(base_url="http://model/v1/chat/completions", model="test"), [], client)
    assert asyncio.run(run())[0] == "ok"


def test_missing_model_stops_before_retrieval(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setenv("SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(service, 'local_sources', lambda: (_ for _ in ()).throw(AssertionError('retrieval started')))
    client = TestClient(service.app)
    for endpoint, body in [('/agent/step', {'question': '多少行？'}),
                           ('/chat', {'question': '多少行？', 'query': '源程序行数'})]:
        assert client.post(endpoint, headers={'X-Service-Token': 'test-token'}, json=body).status_code == 409


def test_model_rewrites_follow_up_before_retrieval(monkeypatch):
    config = service.ModelConfig(base_url='http://model/v1', model='configured')
    monkeypatch.setattr(service, 'read_config', lambda: config)
    monkeypatch.setenv('SERVICE_TOKEN', 'test-token')
    responses = iter(['{"action":"knowledge","args":{"query":"源程序每页行数"}}', '不少于50行。[1]',
                      '{"action":"knowledge","args":{"query":" "}}'])
    called = []

    async def model(config_used, messages):
        assert config_used is config
        called.append(messages)
        return next(responses), {}

    monkeypatch.setattr(service, 'call_model', model)
    monkeypatch.setattr(service, 'local_sources', lambda: [service.Source(id='rule', name='规范', text='源程序每页不少于50行。')])
    client = TestClient(service.app, headers={'X-Service-Token': 'test-token'})
    body = {'question': '那每页呢？', 'history': [{'role': 'user', 'content': '源程序要求'}]}
    plan = client.post('/agent/step', json=body)
    assert len(called) == 1 and '源程序要求' in called[0][-1]['content']
    answer = client.post('/chat', json={**body, **plan.json()['args']})
    assert answer.json()['sources'][0]['id'] == 'rule' and '50行' in called[1][0]['content']
    assert client.post('/agent/step', json=body).status_code == 502


def test_path_evidence_retries_invalid_json_and_accepts_summaries_over_4000_chars():
    from manual_jobs import InvalidModelReply, compact_evidence

    facts = [f'src/Page{i}.vue：' + '界面细节' * 1200 for i in range(4)]
    attempts = {}

    async def summarize(batch, target, feedback):
        key = batch[0]['path']
        attempts[key] = attempts.get(key, 0) + 1
        if key == '0' and not feedback:
            raise InvalidModelReply('模型没有返回有效 JSON')
        paths = [entry['text'].split('：', 1)[0] for entry in batch]
        details = '路径细节' * 1100 if key == '2' else ''
        return {'facts': '、'.join(paths) + '：打开资料列表' + details}

    evidence = asyncio.run(compact_evidence(facts, 12000, summarize))
    assert attempts == {'0': 2, '2': 1}
    assert len(evidence[1]) > 4000
    assert all(f'src/Page{i}.vue' in '、'.join(evidence) for i in range(4))
    assert sum(map(len, evidence)) <= 12000


def test_path_evidence_preserves_original_batch_when_model_cannot_summarize():
    from manual_jobs import compact_evidence

    facts = [f'src/Page{i}.vue：' + '路径细节' * 1375 for i in range(3)]

    async def summarize(batch, target, feedback):
        if batch[0]['path'] == '0':
            return {'facts': []}
        return {'facts': 'src/Page2.vue：打开资料列表'}

    evidence = asyncio.run(compact_evidence(facts, 12000, summarize))
    assert evidence == ['\n'.join(facts[:2]), 'src/Page2.vue：打开资料列表']


def test_manual_login_validation_does_not_echo_invalid_credentials(monkeypatch):
    monkeypatch.setenv('SERVICE_TOKEN', 'test-token')
    client = TestClient(service.app, headers={'X-Service-Token': 'test-token'})
    password = 'synthetic-secret-' * 100
    response = client.post('/manual/jobs/preflight', json={
        'owner': 'user:project',
        'url': 'http://127.0.0.1:3000/',
        'browserReady': True,
        'login': {'username': 'fixture-user', 'password': password},
    })
    assert response.status_code == 422
    assert 'synthetic-secret-' not in response.text


def test_parallel_jobs_share_window_limit_and_preserve_order():
    from manual_capture import WindowPool, parallel_map

    async def run():
        pool = WindowPool()
        peak = 0

        async def work(index):
            nonlocal peak
            async with pool.slot(lambda: 2):
                peak = max(peak, pool.active)
                await asyncio.sleep(0.001 * (4 - index))
                return index

        items = list(range(5))
        results = await asyncio.gather(*(parallel_map(items, 4, work) for _ in range(2)))
        assert results == [items, items]
        assert peak == 2 and pool.active == 0

    asyncio.run(run())


def test_highlight_box_limits_padding_and_clamps_to_viewport():
    from manual_capture import highlight_box

    assert highlight_box({'x': 100, 'y': 50, 'width': 200, 'height': 100},
                         {'width': 500, 'height': 400}) == {
        'x': 88, 'y': 40, 'width': 224, 'height': 120,
    }
    assert highlight_box({'x': 0, 'y': 0, 'width': 50, 'height': 30},
                         {'width': 100, 'height': 100}) == {
        'x': 0, 'y': 0, 'width': 55, 'height': 33,
    }
    assert highlight_box(None, {'width': 100, 'height': 100}) is None


def test_screenshot_reuses_full_viewport_for_independent_operation_highlights():
    from io import BytesIO

    from PIL import Image
    from manual_capture import render_screenshot

    source = BytesIO()
    Image.new('RGB', (200, 120), 'white').save(source, format='PNG')
    boxes = [
        {'x': 20, 'y': 30, 'width': 40, 'height': 20},
        {'x': 120, 'y': 70, 'width': 40, 'height': 20},
    ]
    for index, box in enumerate(boxes):
        with Image.open(BytesIO(render_screenshot(source.getvalue(), box))) as result:
            assert result.size == (200, 120)
            r, g, b = result.getpixel((box['x'] + 10, box['y'] + 1))
            assert r > 200 and g < 40 and b < 40
            other = boxes[1 - index]
            assert result.getpixel((other['x'] + 10, other['y'] + 1)) == (255, 255, 255)
            assert result.getpixel((0, 0)) == (255, 255, 255)


def test_operation_screenshot_focuses_control_without_clicking_it():
    from manual_capture import Shot
    from manual_jobs import Operation, Page, validate_plan

    page = Page(id='home', moduleId='main', title='首页', description='首页内容', source='src/home.vue',
                steps=[], visibleText='欢迎使用')
    operation = Operation(id='open-report', pageId='home', title='查看报表', description='进入报表页',
                          instructions=['点击查看报表'], capture=True, controlRole='button',
                          controlLabel='查看报表', captureCause=None, captureReason=None)
    shots = [
        Shot(id='page-1', pageId='home', title='首页', steps=[], visibleText='欢迎使用'),
        Shot(id='operation-1', pageId='home', operationId='open-report', title='查看报表',
             steps=[], visibleText='欢迎使用', focusRole='button', focusLabel='查看报表'),
    ]

    validate_plan([page], [operation], shots)


def test_large_frontend_file_is_read_in_full(tmp_path):
    from zipfile import ZipFile
    from manual_jobs import source_catalog, read_sources, chunks

    source = '界面组件' * 20000 + '末尾的导航入口'
    with ZipFile(tmp_path / 'source.zip', 'w') as archive:
        archive.writestr('src/main.vue', source)
        archive.writestr('node_modules/example.js', 'ignored')
    with ZipFile(tmp_path / 'source.zip') as archive:
        files = read_sources(archive, source_catalog(archive))
    assert list(files) == ['src/main.vue']
    assert ''.join(entry['text'] for batch in chunks(files, 16000) for entry in batch) == source
