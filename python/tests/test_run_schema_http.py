"""Run 契约的 HTTP、Worker 边界与 SQLite 终态；仅使用临时数据库和模型事件桩。"""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

import httpx

import server
from runtime.auth import encode_hs256_jwt
from runtime.artifact_delivery import ArtifactDelivery
from runtime.config import load_execution_entry
from runtime.observability import Observer
from runtime.run_queue import RunQueue
from runtime.run_schema import upgrade_run_database
from runtime.run_store import RunStore
from runtime.session_actor import SessionManager
from tests.deployment_fixtures import file_settings
from tests.test_session_actor import FakeClientWorker
from tools.artifacts import publish_artifact


class RunSchemaHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = root / 'runs.db'
        upgrade_run_database(self.database)
        self.store = self.enterContext(RunStore(self.database))
        self.observer = Observer(root / 'observation.db', enabled=True)
        self.addCleanup(self.observer.close)
        self.enterContext(patch.multiple(
            server, RUN_STORE=self.store, PROJECT_ROOT=root, CLIENT_SESSION_ROOT=root/'sessions',
            RUNTIME_JWT_SECRET='schema-test', RUN_QUEUE=RunQueue(max_pending=10),
            ARTIFACT_DELIVERY=None, WORKER_POOL=None, SESSION_MANAGER=None, OBSERVATION=self.observer,
            internal_tasks={}, internal_cancellations={}, internal_subscribers={}, internal_runs_lock=asyncio.Lock(),
            pending_terminals={}, RUN_TIMINGS={}, OBSERVATION_SECRETS={},
        ))
        self.entry = await asyncio.to_thread(server.load_execution_entry, 'conversation', tenant_id='tenant')
        self.enterContext(patch.object(server, 'load_execution_entry',
            side_effect=lambda *a, **kw: deepcopy(self.entry)))
        # 假 Worker 只发送 JSONL 对应的事件。HTTP 鉴权、登记、调度、分流和终态事务仍走产品链。
        self.mode_for_request = server._runtime_mode_for_request
        self.enterContext(patch.object(server, '_runtime_mode_for_request', return_value='query'))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url='http://runtime'))

    def headers(self, run_id, **overrides):
        now = int(time.time())
        claims = {'iss': server.RUNTIME_JWT_ISSUER, 'aud': server.RUNTIME_JWT_AUDIENCE, 'sub': 'user',
                  'tenant': 'tenant', 'iat': now, 'exp': now+60, 'jti': uuid.uuid4().hex,
                  'runId': run_id, 'messageId': run_id, 'businessSessionId': 'session',
                  'capabilityRef': 'conversation', **overrides}
        return {'Authorization': 'Bearer ' + encode_hs256_jwt(claims, 'schema-test')}

    def body(self, run_id, **fields):
        return {'protocol': 'agent-run/v1', 'domainName': 'files.example.test', 'runId': run_id,
                'businessSessionId': 'session', 'messageId': run_id, 'input': {'text': 'hello'}, **fields}

    async def post(self, run_id, **fields):
        return await self.client.post('/internal/v1/runs', headers=self.headers(run_id), json=self.body(run_id, **fields))

    async def execute(self, run_id, events):
        async def stream(*args, **kwargs):
            for event in events:
                yield event
        with patch.object(server, 'stream_agent', stream):
            created = await self.post(run_id)
            self.assertEqual(created.status_code, 202, created.text)
            task = server.internal_tasks.get(run_id)
            if task is not None:
                await asyncio.wait_for(task, 5)
        return (await self.client.get('/internal/v1/runs/'+run_id, headers=self.headers(run_id))).json()['run']

    async def test_input_validation_uses_normalized_shape_after_auth_before_enqueue_or_files(self):
        self.entry['capability']['inputSchema'] = {
            'type': 'object', 'required': ['input', 'payload'], 'additionalProperties': False,
            'properties': {'input': {'type': 'object', 'required': ['text', 'attachmentRefs'],
                'properties': {'attachmentRefs': {'type': 'array', 'items': {
                    'type': 'object', 'required': ['purpose'], 'properties': {'purpose': {'const': 'input'}}}}}},
                'payload': {'type': 'object', 'properties': {'count': {'type': 'integer'}}}}}
        fields = {'input': {'attachmentRefs': [{'fileId': 'authorized-file'}]}, 'payload': {'count': 'private-input'}}
        with patch.object(server, '_execute_internal_run') as execute:
            unauth = await self.client.post('/internal/v1/runs', json=self.body('invalid', **fields))
            self.assertEqual(unauth.status_code, 401)
            response = await self.post('invalid', **fields)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(response.json(), {'detail': {'code': 'input_schema_invalid',
                             'path': '/payload/count', 'rule': 'type'}})
            self.assertNotIn('private-input', response.text)
            self.assertIsNone(self.store.get_run('invalid'))
            self.assertEqual(server.RUN_QUEUE.pending, 0)
            execute.assert_not_called()
            # text / attachmentRefs[].purpose / 空 payload 由协议补齐；JWT 和凭据不属于校验对象。
            valid = await self.post('valid', input=fields['input'], credentials={'platformBearer': 'fresh-token'})
            self.assertEqual(valid.status_code, 202, valid.text)

    async def test_client_schema_overrides_are_forbidden_even_inside_payload(self):
        with patch.object(server, '_execute_internal_run'):
            for name in ('inputSchema', 'output_schema'):
                response = await self.post(name, payload={'nested': [{name: {'type': 'null'}}]})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertIsNone(self.store.get_run(name))

    async def test_contract_checks_wire_decimals_before_rounding_even_on_retries(self):
        self.entry['capability']['inputSchema'] = {'properties': {'payload': {
            'properties': {'count': {'type': 'integer'}}}}}
        async def post_number(run_id, literal):
            body = json.dumps(self.body(run_id, payload={'count': 'NUMBER'})).replace('"NUMBER"', literal)
            return await self.client.post('/internal/v1/runs', headers=self.headers(run_id), content=body)
        with patch.object(server, '_execute_internal_run'):
            bad = await post_number('rounded', '1.0000000000000001')
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertEqual(bad.json()['detail'], {'code': 'input_schema_invalid',
                             'path': '/payload', 'rule': 'numberPrecision'})
            self.assertIsNone(self.store.get_run('rounded'))
            self.assertEqual((await post_number('exact', '1.0')).status_code, 202)
            del self.entry['capability']['inputSchema']
            # 查询既有 Run 以首次契约为准，不能让舍入后的另一份正文绕过 409。
            self.assertEqual((await post_number('exact', '1.0000000000000001')).status_code, 409)
            self.assertEqual((await post_number('exact', '1.00')).status_code, 200)
            self.assertEqual((await post_number('free', '1.0000000000000001')).status_code, 202)

    async def test_redispatch_freezes_both_contracts_and_rechecks_current_credentials(self):
        cap = self.entry['capability']
        original = {'inputSchema': {}, 'outputSchema': {'type': 'object', 'properties': {'token': {'const': None}}}}
        cap.update(deepcopy(original))
        submissions = []
        async def interrupted(request, claims, *, execution_entry, **kwargs):
            submissions.append((execution_entry['capability'], request.credentials.platform_bearer))
        with patch.object(server, '_execute_internal_run', interrupted):
            first = await self.post('redispatch')
            self.assertEqual(first.status_code, 202)
            snapshot = self.store.get_run('redispatch')['metadata']['effectiveConfiguration']
            self.assertEqual(snapshot['outputSchema'], original['outputSchema'])
            self.store.save_client_runtime('redispatch', {'effort': 'low'})
            del cap['outputSchema']
            cap['inputSchema'] = {'type': 'null'}
            cap['auth'] = {'required': True}
            refused = await self.post('redispatch')
            self.assertEqual(refused.status_code, 400, refused.text)
            retried = await self.post('redispatch', credentials={'platformBearer': 'new-token'})
            self.assertEqual(retried.status_code, 200, retried.text)
            replayed, token = submissions[-1]
            self.assertEqual((replayed['inputSchema'], replayed['outputSchema'], token),
                             ({}, original['outputSchema'], 'new-token'))
            del cap['inputSchema']
            cap['auth'] = {}
            self.assertEqual((await self.post('legacy')).status_code, 202)
            cap.update(inputSchema={'type': 'null'}, outputSchema={})
            self.assertEqual((await self.post('legacy')).status_code, 200)
            self.assertNotIn('inputSchema', submissions[-1][0])
            self.assertNotIn('outputSchema', submissions[-1][0])

    async def test_terminal_retry_does_not_read_new_config_or_reveal_ownership_or_body_conflicts(self):
        private = {'password': 'business-value'}
        with patch.object(server, '_execute_internal_run'):
            self.assertEqual((await self.post('completed', payload=private)).status_code, 202)
        self.store.finish_run('completed', {'type': 'run.completed', 'runId': 'completed', 'payload': {}})
        with patch.object(server, 'load_execution_entry', side_effect=ValueError('current-config-cannot-run')):
            same = await self.post('completed', payload=private)
            self.assertEqual(same.status_code, 200, same.text)
            self.assertNotIn('result', same.json()['run'])
            conflicts = []
            for changes, who in (({'password': 'changed'}, {}), (private, {'sub': 'another'})):
                refused = await self.client.post('/internal/v1/runs', headers=self.headers('completed', **who),
                                                 json=self.body('completed', payload=changes))
                self.assertEqual(refused.status_code, 409)
                self.assertNotIn('business-value', refused.text)
                self.assertNotIn('current-config', refused.text)
                conflicts.append(refused.text)
            self.assertEqual(conflicts[0], conflicts[1])

    async def test_old_digest_cannot_prove_an_identical_nonempty_payload_but_get_still_works(self):
        from runtime.protocol import AgentRunRequest
        original = {'title': '实训简报', 'password': 'synthetic-field'}
        with patch.object(server, '_execute_internal_run'):
            for run_id, payload in [('old-payload', original), ('old-text', {})]:
                self.assertEqual((await self.post(run_id, payload=payload)).status_code, 202)
                wire = AgentRunRequest.from_dict(self.body(run_id, payload=payload)).to_dict()
                if 'payload' in wire:
                    del wire['payload']['password']  # 旧版先删除这类键，再计算未带版本的摘要。
                old = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False,
                                                separators=(',', ':')).encode()).hexdigest()
                with self.store._connection:
                    self.store._connection.execute('UPDATE runs SET request_hash=? WHERE run_id=?', (old, run_id))
                self.store.finish_run(run_id, {'type': 'run.completed', 'runId': run_id, 'payload': {}})
            self.assertEqual((await self.post('old-payload', payload=original)).status_code, 409)
            self.assertEqual((await self.post('old-payload', payload={'title': '实训简报'})).status_code, 409)
            self.assertEqual((await self.post('old-text')).status_code, 200)
            fetched = await self.client.get('/internal/v1/runs/old-payload', headers=self.headers('old-payload'))
            self.assertEqual(fetched.json()['run']['status'], 'succeeded')

    async def test_redispatched_writing_files_use_original_workspace_but_current_connection_and_bearer(self):
        self.entry = await asyncio.to_thread(load_execution_entry, 'document-writing', tenant_id='tenant')
        cap = self.entry['capability']
        cap['outputSchema'] = {'type': 'integer'}
        cap['auth'] = {'required': True}
        content = b'writing result'
        workers, uploads = {}, []

        def write(payload):
            run_id = payload['run_id']
            workers[run_id] = (payload['runtime_mode'], Path(payload['session_directory']),
                               payload['credentials']['platformBearer'])
            work = Path(payload['work_directory'])
            (work / 'brief.md').write_bytes(content)
            artifact = publish_artifact('brief.md', 'brief.md', work, payload['deliverables_directory'],
                                        payload['session_directory'])
            return [{'type': 'artifact.published', 'artifactId': artifact['artifactId']},
                    {'type': 'result', 'ok': True, 'structuredResult': 1}]

        async def query(payload, **kwargs):
            for event in write(payload):
                yield event

        def client(payload):
            return [*write(payload), {'type': 'client_run_completed', 'run_id': payload['run_id']}]

        def upload(request):
            uploads.append(request.url.host)
            return httpx.Response(200, json={'state': 200, 'success': True, 'data': {
                'id': 'writing-file', 'fileName': 'brief.md', 'fileSize': len(content),
                'fileSuffix': 'md', 'url': 'files/brief.md'}})

        current_key = server._client_session_key
        def first_key(request, claims):
            # 归属不变，但登记时的键与重派进程当前编码不同，可检出重算 Actor 键。
            return json.dumps(json.loads(current_key(request, claims)))

        manager = SessionManager(worker_factory=lambda **_: FakeClientWorker([client], worker_id=1),
                                 on_public_event=server._handle_client_public_event)
        self.addAsyncCleanup(manager.close_all)
        delivery = ArtifactDelivery(self.store, self.database.parent / 'archive', server._notify_stored_event,
                                    transport=httpx.MockTransport(upload))
        self.addAsyncCleanup(delivery.close)

        async def post(run_id, bearer):
            fields = {'businessSessionId': None, 'capabilityRef': 'document-writing'}
            body = self.body(run_id, **fields)
            del body['businessSessionId']
            if bearer is not None:
                body['credentials'] = {'platformBearer': bearer}
            return await self.client.post('/internal/v1/runs', json=body, headers=self.headers(run_id, **fields))

        with patch.multiple(server, SESSION_MANAGER=manager, ARTIFACT_DELIVERY=delivery, stream_agent=query,
                            _runtime_mode_for_request=self.mode_for_request):
            for original, edited in [('query', 'client'), ('client', 'query')]:
                with self.subTest(original=original):
                    run_id = 'writing-' + original
                    cap['runtime']['mode'] = original
                    self.entry['_configuration']['fileService'] = file_settings(base_url='https://original.test')
                    # 登记完成后模拟进程中断，既有 Run 没有活动任务或终态。
                    with patch.object(server, '_execute_internal_run'), patch.object(server, '_client_session_key', first_key):
                        self.assertEqual((await post(run_id, 'old-bearer')).status_code, 202)
                        if task := server.internal_tasks.get(run_id):
                            await task
                    cap['runtime']['mode'] = edited
                    self.entry['_configuration']['fileService'] = file_settings(base_url='https://updated.test')
                    self.assertEqual((await post(run_id, None)).status_code, 400)
                    resumed = await post(run_id, 'new-bearer')
                    self.assertEqual(resumed.status_code, 200, resumed.text)
                    if task := server.internal_tasks.get(run_id):
                        await asyncio.wait_for(task, 5)
                    run = self.store.get_run(run_id)
                    self.assertEqual(run['status'], 'succeeded', run.get('error'))
                    self.assertEqual(self.store.get_result(run_id), 1)
                    expected = server.PROJECT_ROOT / '.scribe-runs' / 'work' / run_id
                    if original == 'client':
                        workspace = self.store.find_workspace('tenant', 'user', 'run', run_id)
                        self.assertIsNotNone(workspace)
                        expected = server.CLIENT_SESSION_ROOT / workspace
                        self.assertIn(run['metadata']['sessionKey'], [actor['sessionKey'] for actor in manager.snapshots()])
                    self.assertEqual(workers[run_id], (original, expected, 'new-bearer'))
                    artifact, = delivery.list(run_id)
                    self.assertEqual((artifact['status'], artifact['fileId']), ('ready', 'writing-file'))
                    self.assertEqual(delivery.path(run_id, artifact['artifactId']).read_bytes(), content)
                    self.assertEqual(uploads[-1], 'updated.test')

    async def test_simultaneous_retry_can_read_completed_run_when_its_config_read_fails(self):
        first_read, second_read, allow_first, allow_second = (threading.Event() for _ in range(4))
        finished = asyncio.Event()

        def read(*args, **kwargs):
            if not first_read.is_set():
                first_read.set()
                if not allow_first.wait(5):
                    raise TimeoutError()
                return deepcopy(self.entry)
            second_read.set()
            if not allow_second.wait(5):
                raise TimeoutError()
            raise ValueError('capability_disabled')

        async def complete(request, *args, **kwargs):
            self.store.finish_run(request.run_id, {'type': 'run.completed', 'runId': request.run_id, 'payload': {}})
            finished.set()

        with patch.object(server, 'load_execution_entry', read), patch.object(server, '_execute_internal_run', complete):
            first = asyncio.create_task(self.post('parallel'))
            self.assertTrue(await asyncio.to_thread(first_read.wait, 5))
            second = asyncio.create_task(self.post('parallel'))
            self.assertTrue(await asyncio.to_thread(second_read.wait, 5))
            allow_first.set()
            self.assertEqual((await first).status_code, 202)
            await asyncio.wait_for(finished.wait(), 5)
            allow_second.set()
            retried = await second
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()['run']['status'], 'succeeded')

    async def test_only_authorized_single_run_returns_exact_result_even_after_retention_and_restart(self):
        secret = 'accepted-json-only-[^w1]'
        value = {'token': None, 'text': secret, 'parts': [True, 0, '', {'secret': 'business-field'}]}
        self.entry['capability']['outputSchema'] = {'type': 'object'}
        read = await self.execute('stored', [
            {'type': 'web.sources', 'payload': {'items': [{'ref': 'w1', 'title': 'news', 'url': 'https://example.test'}]}},
            {'type': 'text', 'text': secret}, {'type': 'thinking', 'text': secret},
            {'type': 'result', 'ok': True, 'message': secret, 'structuredResult': value, 'outputTokens': 4}])
        self.assertEqual(read.get('result'), value)
        self.assertEqual(read['status'], 'succeeded')
        path = '/internal/v1/runs/stored'
        self.assertEqual((await self.client.get(path, headers=self.headers('stored', tenant='other'))).status_code, 401)
        replay = await self.client.get(path+'/events', headers=self.headers('stored'))
        events = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith('data: ')]
        self.assertFalse(any(e['type'] == 'message.delta' for e in events))
        self.assertEqual(events[-1]['payload']['retrieverResources'], {'version': 1, 'items': []})
        self.assertEqual(events[-1]['payload']['outputTokens'], 4)
        self.assertNotIn(secret, replay.text)
        self.observer.flush()
        self.assertNotIn(secret, json.dumps(self.observer.read(0, 500)))
        self.assertNotIn(secret, json.dumps(self.store.get_run('stored')['metadata']))
        listing = await self.client.get('/internal/v1/sessions/session/runs', headers=self.headers('stored', scope='session.read'))
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertNotIn('result', listing.json()['runs'][0])
        for response in (await self.post('stored'), await self.client.post(path+'/cancel', headers=self.headers('stored'))):
            self.assertNotIn('result', response.json()['run'])
        self.store.cleanup_expired(now_ms=int(time.time()*1000) + 25*3600_000)
        self.assertEqual(self.store.events_after('stored'), [])
        self.store.close()
        with RunStore(self.database) as reopened, patch.object(server, 'RUN_STORE', reopened):
            restored = await self.client.get(path, headers=self.headers('stored'))
            self.assertEqual(restored.json()['run']['result'], value)

    async def test_missing_invalid_and_budget_results_fail_closed_while_json_null_is_present(self):
        self.entry['capability']['outputSchema'] = {'type': ['null', 'string']}
        for run_id, events, code in [
            ('default', [], 'output_schema_invalid'),
            ('missing', [{'type': 'result', 'ok': True}], 'output_schema_invalid'),
            ('wrong', [{'type': 'result', 'ok': True, 'structuredResult': ['private']}], 'output_schema_invalid'),
            ('too-large', [{'type': 'result', 'ok': True, 'structuredResult': 'x'*32769}], 'output_schema_invalid'),
            ('exhausted', [{'type': 'result', 'ok': False, 'code': 'output_schema_invalid'}], 'output_schema_invalid'),
            ('upstream', [{'type': 'result', 'ok': False, 'code': 'upstream_service_error'}], 'upstream_service_error'),
            ('budget', [{'type': 'result', 'ok': False, 'structuredResult': None,
                         'code': 'execution_budget_exceeded'}], 'execution_budget_exceeded')]:
            with self.subTest(run_id=run_id):
                result = await self.execute(run_id, events)
                self.assertEqual((result['status'], result.get('error')), ('failed', code))
                self.assertNotIn('result', result)
        accepted = await self.execute('null', [{'type': 'result', 'ok': True, 'structuredResult': None}])
        self.assertIn('result', accepted)
        self.assertIsNone(accepted['result'])

    async def test_cancel_and_execution_timeout_discard_an_already_received_candidate(self):
        cap = self.entry['capability']
        cap['outputSchema'] = {}
        for run_id, expected in (('cancel', 'cancelled'), ('timeout', 'failed')):
            seen = asyncio.Event()
            async def stream(*args, **kwargs):
                yield {'type': 'result', 'ok': True, 'structuredResult': 9}
                seen.set()
                await asyncio.Event().wait()
            cap['runtime']['timeout_ms'] = 5000 if run_id == 'cancel' else 80
            with patch.object(server, 'stream_agent', stream):
                self.assertEqual((await self.post(run_id)).status_code, 202)
                await asyncio.wait_for(seen.wait(), 5)
                task = server.internal_tasks[run_id]
                if run_id == 'cancel':
                    await self.client.post('/internal/v1/runs/cancel/cancel', headers=self.headers(run_id))
                await asyncio.gather(task, return_exceptions=True)
            result = (await self.client.get('/internal/v1/runs/'+run_id, headers=self.headers(run_id))).json()['run']
            self.assertEqual(result['status'], expected)
            if run_id == 'timeout':
                self.assertEqual(result['error'], 'timeout')
            self.assertNotIn('result', result)

    async def test_rejected_terminal_event_rolls_back_candidate_and_cancel_wins_afterwards(self):
        self.store.create_run('atomic', status='running', tenant_id='tenant', user_id='user',
                              business_session_id='session', capability_ref='conversation',
                              metadata={'effectiveConfiguration': {'outputSchema': {'type': 'integer'}}})
        await server._handle_agent_event('atomic', {'type': 'result', 'ok': True, 'structuredResult': 42})
        pending = server.pending_terminals.pop('atomic')
        self.store._connection.execute("""CREATE TEMP TRIGGER fail_terminal BEFORE INSERT ON run_events
            WHEN json_extract(NEW.event_json,'$.type')='run.completed'
            BEGIN SELECT RAISE(ABORT,'test transaction rollback'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await server._finish_run('atomic', pending)
        self.store._connection.execute('DROP TRIGGER fail_terminal')
        self.assertEqual(self.store.events_after('atomic'), [])
        self.assertEqual(self.store.get_run('atomic')['status'], 'running')
        with RunStore(self.database) as other, patch.object(server, 'RUN_STORE', other):
            read = await self.client.get('/internal/v1/runs/atomic', headers=self.headers('atomic'))
            self.assertEqual(read.status_code, 200, read.text)
            self.assertNotIn('result', read.json()['run'])
        await server._finish_run('atomic', {'type': 'run.cancelled', 'runId': 'atomic', 'payload': {}})
        await server._finish_run('atomic', pending)
        self.assertEqual(self.store.get_run('atomic')['status'], 'cancelled')
        read = await self.client.get('/internal/v1/runs/atomic', headers=self.headers('atomic'))
        self.assertNotIn('result', read.json()['run'])
