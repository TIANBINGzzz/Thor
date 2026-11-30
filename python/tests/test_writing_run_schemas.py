"""撰写契约验收：临时 SQLite、回环文件服务和模型协议桩；实际运行 Python Worker 与 SDK CLI。"""
import asyncio
import json
import os
import re
import tempfile
import threading
import time
import unittest
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import server
from runtime import process
from runtime.auth import encode_hs256_jwt
from runtime.observability import Observer
from runtime.run_queue import RunQueue
from runtime.run_store import RunStore
from tests.deployment_fixtures import file_settings, install_configuration_store
from tests import loopback_model


class WritingRunSchemasTest(unittest.IsolatedAsyncioTestCase):
    async def test_text_and_two_files_become_an_accepted_result_and_one_published_brief(self):
        text = '根据附件写一份实训简报，生成 brief.md，并列出实际使用的文件。'
        materials = {'agenda.txt': '实训包括平台演示和课件练习。', 'attendance.txt': '共有24名教师参加。'}
        brief = '本次实训包括平台演示和课件练习，共有24名教师参加。'
        expected = {'summary': brief, 'files': list(materials)}
        with tempfile.TemporaryDirectory() as directory, RunStore(':memory:') as runs:
            root = Path(directory)
            downloads, uploads, answers, requests = [], [], [], []
            work_file = root / '.scribe-runs' / 'work' / 'writing-schema' / '.work' / 'brief.md'

            model = loopback_model.LoopbackModel()
            self.addCleanup(model.close)
            def model_reply(messages):
                history = json.dumps(messages, ensure_ascii=False)
                if text not in history:
                    return 'OK'
                requests.append(history)
                def tool(name, args):
                    return {'name': name, 'input': args}
                # 只有看见 SDK 返回的两份原文，协议桩才产生包含这些事实的成稿。
                for name, fact in materials.items():
                    if fact not in history:
                        return tool('mcp__attachments__read', {'path': name})
                if not any(block.get('name') == 'Write' for msg in messages
                           if isinstance(msg['content'], list) for block in msg['content']):
                    return tool('Write', {'file_path': str(work_file), 'content': brief})
                if not re.search(r'artifact_[0-9a-f]{32}', history):
                    return tool('mcp__artifacts__publish_file', {'source_path': str(work_file), 'file_name': 'brief.md'})
                # 第一次故意返回字符串；下一轮必须收到针对 files 的校验反馈。
                candidate = expected if answers else {**expected, 'files': ','.join(materials)}
                answers.append(candidate)
                return json.dumps(candidate, ensure_ascii=False)

            model.before_reply = lambda count: model.replies.append(model_reply(model.requests[-1]['messages']))

            class Endpoint(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def reply(self, body, mime, headers=None):
                    self.send_response(200)
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(len(body)))
                    for key, value in (headers or {}).items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    file_id = self.path.split('/')[2]
                    filename = file_id + '.txt'
                    downloads.append(file_id)
                    self.reply(materials[filename].encode(), 'text/plain',
                               {'Content-Disposition': f'attachment; filename="{filename}"'})

                def do_POST(self):
                    raw = self.rfile.read(int(self.headers['Content-Length']))
                    if not self.path.endswith('/ai/upload/'):
                        self.send_error(404)
                        return
                    envelope = b'Content-Type: ' + self.headers['Content-Type'].encode() + b'\r\n\r\n' + raw
                    part = next(p for p in BytesParser(policy=policy.default).parsebytes(envelope).iter_parts() if p.get_filename())
                    content = part.get_payload(decode=True)
                    uploads.append((part.get_filename(), content))
                    data = dict(id='test-brief', fileSize=len(content), fileName='brief.md', url='/test/brief', fileSuffix='md')
                    self.reply(json.dumps(dict(state=200, success=True, data=data)).encode(), 'application/json')

            with ThreadingHTTPServer(('127.0.0.1', 0), Endpoint) as endpoint:
                threading.Thread(target=endpoint.serve_forever, args=(.02,), daemon=True).start()
                try:
                    url = f'http://127.0.0.1:{endpoint.server_port}'
                    input_schema = {'type': 'object', 'required': ['input'], 'properties': {
                        'input': {'type': 'object', 'required': ['text', 'attachmentRefs'], 'properties': {
                            'text': {'type': 'string', 'pattern': r'\S'},
                            'attachmentRefs': {'type': 'array', 'minItems': 1, 'maxItems': 2}}}}}
                    output_schema = {'type': 'object', 'additionalProperties': False, 'required': ['summary', 'files'],
                                     'properties': {'summary': {'type': 'string', 'minLength': 1},
                                                    'files': {'type': 'array', 'items': {'type': 'string'}}}}
                    obs = Observer(root / 'unused')
                    self.addCleanup(obs.close)
                    with patch('runtime.config_store._STORE'), patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(root / 'sdk'), 'NO_PROXY': '127.0.0.1'}), \
                            patch.object(process, 'WORKER', Path(loopback_model.__file__)), \
                            patch.multiple(server, PROJECT_ROOT=root, RUN_STORE=runs, RUN_QUEUE=RunQueue(max_pending=4),
                                           WORKER_POOL=None, SESSION_MANAGER=None, OBSERVATION=obs, ARTIFACT_DELIVERY=None,
                                           internal_tasks={}, internal_cancellations={}, internal_subscribers={}, internal_runs_lock=asyncio.Lock(),
                                           pending_terminals={}, RUN_EXECUTION_ENTRIES={}, RUN_TIMINGS={}, OBSERVATION_SECRETS={}):
                        cfg = install_configuration_store()
                        self.addCleanup(cfg.engine.dispose)
                        cfg.save('settings', 'security', {'secrets': {'configurationJwtSecret': 'test-schema-admin'}}, partial=True)
                        cfg.save('settings', 'files', {'value': file_settings(url, url)}, partial=True)
                        cfg.save('model_connections', 'default', {'base_url': model.url.replace('http:', 'https:'),
                                 'api_key': 'loopback-test'}, partial=True)
                        now = int(time.time())
                        def auth(secret, claims):
                            token = encode_hs256_jwt({'iss': server.RUNTIME_JWT_ISSUER, 'iat': now, 'exp': now + 120,
                                                      'jti': uuid4().hex, **claims}, secret)
                            return {'Authorization': 'Bearer ' + token}
                        admin = auth('test-schema-admin', dict(sub='fixture-admin', aud='ccsdk-config', scope='configuration.manage'))
                        def run_headers(run_id):
                            return auth('test-runtime-secret', dict(sub='writer', tenant='fixture-school', runId=run_id,
                                        capabilityRef='document-writing', messageId='msg-' + run_id, aud=server.RUNTIME_JWT_AUDIENCE))
                        def request(run_id, content, ids):
                            return {'protocol': 'agent-run/v1', 'runId': run_id, 'messageId': 'msg-' + run_id,
                                    'domainName': 'writing.example.test', 'capabilityRef': 'document-writing',
                                    'input': {'text': content, 'attachmentRefs': [{'fileId': x} for x in ids]}}
                        path = '/internal/config/v1/capabilities/document-writing'
                        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://runtime') as client:
                            saved = await client.patch(path, headers=admin, json={
                                'prompt': '从本轮附件提炼事实，撰写所需文字成果。', 'skills': [], 'databases': [],
                                'config': {'runtime': {'mode': 'query', 'timeout_ms': 45000, 'max_turns': 12},
                                           'instructions': [], 'templates': [], 'toolRefs': ['artifacts'],
                                           'inputSchema': input_schema, 'outputSchema': output_schema}})
                            self.assertEqual(saved.status_code, 200, saved.text)
                            for idx, (content, ids) in enumerate([(text, []), ('', ['agenda'])]):
                                run_id = f'writing-invalid-{idx}'
                                resp = await client.post('/internal/v1/runs', json=request(run_id, content, ids), headers=run_headers(run_id))
                                self.assertEqual(resp.status_code, 400, resp.text)
                                self.assertIn('input_schema_invalid', resp.text)
                                self.assertIsNone(runs.get_run(run_id))
                            self.assertEqual((downloads, requests), ([], []))
                            run_id = 'writing-schema'
                            created = await client.post('/internal/v1/runs', json=request(run_id, text, ['agenda', 'attendance']), headers=run_headers(run_id))
                            self.assertEqual(created.status_code, 202, created.text)
                            replay = await asyncio.wait_for(client.get(created.json()['eventsUrl'], headers=run_headers(run_id)), 65)
                            events = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith('data: ')]
                            self.assertEqual(events[-1]['type'], 'run.completed',
                                             ([e['type'] for e in events], events[-1]['payload'], len(requests), len(answers)))
                            got = await client.get(f'/internal/v1/runs/{run_id}', headers=run_headers(run_id))
                            self.assertEqual(got.json()['run']['result'], expected)
                            self.assertEqual(downloads, ['agenda', 'attendance'])
                            self.assertEqual(uploads, [('brief.md', brief.encode())])
                            self.assertEqual(len(answers), 2)
                            self.assertIn('/files', requests[-1])
                            self.assertEqual([e['payload']['fileId'] for e in events if e['type'] == 'artifact.ready'], ['test-brief'])
                            self.assertFalse(any(e['type'] == 'message.delta' for e in events))
                            self.assertEqual(events[-1]['payload']['retrieverResources']['items'], [])
                finally:
                    await asyncio.to_thread(endpoint.shutdown)
