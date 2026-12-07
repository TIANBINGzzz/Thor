from runtime.asset_registry import read_manifest
import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
import uuid
import httpx
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import server
from runtime.auth import encode_hs256_jwt
from runtime.protocol import AgentRunRequest
from runtime.run_queue import RunQueue
from runtime.run_store import RunStore
from runtime.artifact_delivery import ArtifactDelivery
from tools.artifacts import publish_artifact
from runtime.observability import Observer
from runtime.telemetry import Timing


class RuntimeHTTPTests(unittest.TestCase):
    def test_full_queue_returns_failed_run_and_sse_without_starting_work(self):
        async def exercise():
            queue = RunQueue(max_pending=1)
            waiting = queue.enqueue('another-session', timeout_ms=1000)
            with patch.object(server, 'RUN_QUEUE', queue), \
                 patch.object(server, '_execute_internal_run', new_callable=AsyncMock) as execute:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                             base_url='http://runtime') as client:
                    response = await asyncio.wait_for(client.post('/internal/v1/runs', json=self.body,
                        headers=self.headers('run.execute')), 1)
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(response.json()['run']['error'], 'worker_capacity_exceeded')
                    replay = await client.get(response.json()['eventsUrl'], headers=self.headers())
                    events = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith('data: ')]
                self.assertEqual([event['type'] for event in events], ['run.failed'])
                execute.assert_not_called()
            waiting.release()

        asyncio.run(exercise())

    def test_memory_queue_timeout_reaches_run_and_sse_replay_for_both_modes(self):
        from runtime.session_actor import SessionManager
        from runtime.worker_pool import WorkerPool
        async def exercise(mode, run_id):
            request = AgentRunRequest.from_dict({**self.body, 'runId': run_id})
            self.store.create_run(run_id, request=request, tenant_id='tenant-test', user_id='user-test')
            pool = WorkerPool(max_idle=0, max_starting=1, min_available_memory_mib=1024)
            manager = SessionManager(worker_factory=pool.acquire)
            try:
                with patch.object(server, 'SESSION_MANAGER', manager), patch.object(server, 'WORKER_POOL', pool), \
                     patch.object(server, '_runtime_mode_for_request', return_value=mode), \
                     patch.object(server, 'RUN_QUEUE_TIMEOUT_MS', 80), \
                     patch('runtime.worker_pool.available_memory_mib', return_value=684):
                    await server._execute_internal_run(request, {'tenant': 'tenant-test', 'sub': 'user-test'})
                self.assertEqual(pool.snapshot()['live'], 0)
                if mode == 'client':
                    self.assertTrue(all(actor._task.done() for actor in manager._actors.values()))
            finally:
                await manager.close_all()
                await pool.close()
            events = self.store.events_after(run_id)
            self.assertTrue(any(event['payload'].get('name') == 'queued' for event in events))
            self.assertFalse(any(event['payload'].get('name') == 'model_starting' for event in events))
            self.assertEqual(self.store.get_run(run_id)['error'], 'run_queue_timeout')
            self.assertEqual(events[-1]['payload']['message'], '用户请求过多，排队超时')

        asyncio.run(exercise('client', 'run-test'))
        asyncio.run(exercise('query', 'query-timeout'))
        run = self.assert_public_run(self.client.get('/internal/v1/runs/run-test', headers=self.headers()))
        self.assertEqual(run['error'], 'run_queue_timeout')
        events = self.store.events_after('run-test')
        response = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        replay = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual(replay, events)
        self.assertNotIn('business-token', response.text)

    def test_http_cancel_removes_cold_run_while_same_session_reuses_its_client(self):
        from runtime.session_actor import SessionManager
        from runtime.worker_pool import LOCAL_WORKER_START, WorkerPool
        from tests.test_session_actor import FakeClientWorker, complete_script
        from tests.test_worker_pool import until

        async def exercise():
            queue, workers = RunQueue(max_pending=4), []

            class Worker(FakeClientWorker):
                @property
                def awaiting_connection(self):
                    return not self.started and not self.closed

            def factory(**kwargs):
                worker = Worker([complete_script(), complete_script()], worker_id=len(workers))
                workers.append(worker)
                return worker

            pool = WorkerPool(max_idle=0, max_starting=1, min_available_memory_mib=1024,
                              worker_factory=factory, on_change=queue.notify)
            manager = SessionManager(worker_factory=pool.acquire, on_worker_exit=pool.notify)
            root = Path(self.temp.name)
            try:
                with patch.multiple(server, RUN_QUEUE=queue, SESSION_MANAGER=manager, WORKER_POOL=pool,
                                    CLIENT_SESSION_ROOT=root / 'sessions'), \
                     patch('runtime.worker_pool.available_memory_mib', return_value=1024) as memory:
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                                 base_url='http://runtime') as client:
                        async def submit(run_id, session):
                            binding = {'runId': run_id, 'businessSessionId': session, 'messageId': f'msg-{run_id}'}
                            headers = self.headers('run.execute', **binding)
                            response = await client.post('/internal/v1/runs', json={**self.body, **binding}, headers=headers)
                            self.assertEqual(response.status_code, 202, response.text)
                            return headers

                        await submit('first', 'existing')
                        await until(lambda: self.store.get_run('first')['status'] == 'succeeded')
                        memory.return_value = 1023
                        cold_headers = await submit('cold', 'new')
                        await until(lambda: queue.waiting_for(LOCAL_WORKER_START))
                        self.assertEqual(self.store.get_run('cold')['status'], 'queued')
                        await submit('hot', 'existing')
                        await until(lambda: self.store.get_run('hot')['status'] == 'succeeded')
                        self.assertEqual(len(workers), 1)
                        cancelled = await client.post('/internal/v1/runs/cold/cancel', headers=cold_headers)
                        self.assertEqual(cancelled.json()['run']['status'], 'cancelled')
                        self.assertEqual(queue.pending, 0)
                        self.assertFalse(queue.waiting_for(LOCAL_WORKER_START))
                        memory.return_value = 1024
                        pool.notify()
                        await submit('later', 'new')
                        await until(lambda: self.store.get_run('later')['status'] == 'succeeded')
                        self.assertEqual([event['payload'].get('name') for event in self.store.events_after('cold')],
                                         ['queued', None])
                        self.assertEqual(len(workers), 2)
            finally:
                await manager.close_all()
                await pool.close()

        asyncio.run(exercise())

    def test_thinking_chunks_stay_private_through_run_completion(self):
        self.seed()
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        timing = Timing('runtime', active=True)

        async def exercise():
            await server._publish_internal_event('run-test', {
                'runId': 'run-test', 'type': 'run.started', 'payload': {'status': 'running'}})
            await server._run_phase('run-test', {'name': 'queued'})
            await server._run_phase('run-test', {'name': 'model_starting'})
            for _ in range(20):
                await server._handle_agent_event('run-test', {
                    'type': 'thinking', 'scope': 'main', 'text': 'private-reasoning'})
            await server._handle_agent_event('run-test', {'type': 'tool_use', 'id': 'c1', 'name': 'Read'})
            await server._handle_agent_event('run-test', {'type': 'tool_progress', 'id': 'c1'})
            await server._handle_agent_event('run-test', {'type': 'tool_result', 'id': 'c1', 'text': 'private-source'})
            await server._handle_agent_event('run-test', {'type': 'text', 'text': 'answer'})
            await server._handle_client_public_event('run-test', {
                'type': 'thinking', 'scope': 'sub:task', 'text': 'private-child-reasoning'})
            await server._handle_agent_event('run-test', {'type': 'result', 'ok': True})
            await server._finish_run('run-test', server.pending_terminals.pop('run-test'))

        with patch.object(server, 'OBSERVATION', observer), patch.dict(server.RUN_TIMINGS, {'run-test': timing}):
            asyncio.run(exercise())
        observer.flush()
        events = self.store.events_after('run-test')
        self.assertEqual([event['type'] for event in events], [
            'run.started', 'phase', 'phase', 'tool.started', 'tool.progress', 'tool.finished', 'message.delta', 'run.completed'])
        self.assertEqual(events[0]['payload']['displayName'], '')
        self.assertEqual(events[2]['payload']['displayName'], '正在思考')
        for event in events[3:6]:
            self.assertEqual(event['payload']['toolCallId'], 'c1')
            self.assertEqual(event['payload']['toolKey'], 'file.read')
            self.assertEqual(event['payload']['displayName'], '读取资料')
        self.assertEqual(events[-1]['payload']['displayName'], '已完成')
        self.assertEqual(events[-2]['payload']['textDelta'], 'answer')
        self.assertNotIn('private-', json.dumps(events))
        self.assertIn('first_thinking', timing.elapsed)
        evidence = [record['data'] for record in observer.read(0, 500)['records']
                    if record['kind'] == 'evidence' and record['data'].get('type') == 'thinking']
        self.assertEqual(len(evidence), 21)
        self.assertEqual(evidence[-1]['text'], 'private-child-reasoning')
        tool_evidence = [record['data']['type'] for record in observer.read(0, 500)['records']
                         if record['kind'] == 'evidence' and record['data'].get('type') in {'tool_use', 'tool_result'}]
        self.assertEqual(tool_evidence, ['tool_use', 'tool_result'])
        response = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        self.assertEqual(response.status_code, 200)
        streamed = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual(streamed, events)

    def test_public_text_chunks_do_not_evict_diagnostic_evidence(self):
        self.seed()
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True, max_records=10)
        self.addCleanup(observer.close)
        async def exercise():
            await server._handle_agent_event('run-test', {'type': 'tool_use', 'id': 'c1', 'name': 'Read'})
            await server._handle_agent_event('run-test', {'type': 'tool_result', 'id': 'c1', 'text': 'source evidence'})
            for _ in range(30):
                await server._handle_agent_event('run-test', {'type': 'text', 'text': 'answer'})
        with patch.object(server, 'OBSERVATION', observer):
            asyncio.run(exercise())
        observer.flush()
        records = observer.read(0, 100)['records']
        self.assertTrue(any(r['kind'] == 'evidence' and r['data'].get('text') == 'source evidence' for r in records))
        self.assertFalse(any(r['data'].get('name') == 'message.delta' for r in records))
        self.assertEqual(sum(e['type'] == 'message.delta' for e in self.store.events_after('run-test')), 30)

    def test_runtime_exception_keeps_private_diagnostics_and_releases_tool_tracking(self):
        self.seed()
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        async def stream(payload, *, timing_enabled=False):
            yield {'type': 'tool_use', 'id': 'c1', 'name': 'Read'}
            raise ValueError('upstream exploded business-token')
        with patch.object(server, 'OBSERVATION', observer), \
             patch.object(server, '_runtime_mode_for_request', return_value='query'), \
             patch.object(server, '_internal_worker_payload', return_value={'timeout_ms': 2000}), \
             patch.object(server, 'stream_agent', stream):
            asyncio.run(server._execute_internal_run(AgentRunRequest.from_dict(self.body),
                {'tenant': 'tenant-test', 'sub': 'user-test'}))
        observer.flush()
        records = observer.read(0, 500)['records']
        errors = [r['data'] for r in records if r['kind'] == 'evidence' and r['data'].get('type') == 'diagnostic']
        self.assertTrue(errors)
        self.assertEqual(errors[-1]['exceptionType'], 'ValueError')
        self.assertIn('upstream exploded', errors[-1]['message'])
        self.assertTrue(errors[-1]['frames'])
        self.assertNotIn('business-token', json.dumps(records))
        self.assertNotIn('upstream exploded', json.dumps(self.store.events_after('run-test')))
        self.assertEqual(self.store.get_run('run-test')['status'], 'failed')
        summary = [r['data'] for r in records if r['kind'] == 'run'][-1]
        self.assertEqual((summary.get('tenantId'), summary.get('userId'), summary.get('messageId')),
                         ('tenant-test', 'user-test', 'msg-test'))
        self.assertEqual(summary.get('error'), 'runtime_error')
        self.assertFalse(observer.tool_starts)
        incomplete = [r['data'] for r in records if r['kind'] == 'milestone' and r['data'].get('name') == 'tool.incomplete']
        self.assertEqual(incomplete[0]['callId'], 'c1')

    def test_worker_diagnostics_are_private(self):
        self.seed()
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer):
            for event in (
                {'type': 'assistant_turn', 'messageId': 'sdk-message', 'scope': 'main'},
                {'type': 'diagnostic', 'exceptionType': 'RuntimeError', 'message': 'private failure'},
            ):
                asyncio.run(server._handle_client_public_event('run-test', event))
        observer.flush()
        evidence = [r['data']['type'] for r in observer.read(0, 100)['records'] if r['kind'] == 'evidence']
        self.assertEqual(evidence, ['assistant_turn', 'diagnostic'])
        self.assertEqual(self.store.events_after('run-test'), [])

    def setUp(self):
        self.store = RunStore(":memory:")
        self.addCleanup(self.store.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.body = {
            "protocol": "agent-run/v1", "runId": "run-test", "messageId": "msg-test",
            "businessSessionId": "session-test", "capabilityRef": "conversation",
            "domainName": "school.example.test",
            "input": {"text": "hello"},
            "credentials": {"platformBearer": "business-token"},
        }
        for name, value in {
            "RUN_STORE": self.store, "RUNTIME_JWT_SECRET": "test-runtime-secret",
            "OBSERVATION_JWT_SECRET": "test-observation-secret",
            "SESSION_MANAGER": None, "internal_tasks": {}, "internal_subscribers": {},
            "PROJECT_ROOT": Path(self.temp.name),
            "pending_terminals": {},
            "RUN_TIMINGS": {}, "OBSERVATION_SECRETS": {},
            "internal_cancellations": {},
            "OBSERVATION": Observer(Path(self.temp.name)/'unused'),
            "ARTIFACT_DELIVERY": ArtifactDelivery(self.store, Path(self.temp.name) / 'archive',
                server._notify_stored_event),
        }.items():
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(server.app, base_url=f"http://localhost:{server.PORT}")
        self.addCleanup(self.client.close)

    def headers(self, scope=None, **overrides):
        claims = {
            "iss": server.RUNTIME_JWT_ISSUER, "aud": server.RUNTIME_JWT_AUDIENCE,
            "iat": int(time.time()), "exp": int(time.time()) + 60, "jti": uuid.uuid4().hex,
            "sub": "user-test", "tenant": "tenant-test", "runId": "run-test",
            "capabilityRef": "conversation", "businessSessionId": "session-test",
            "messageId": "msg-test", "scope": scope,
        }
        if scope is None:
            claims.pop('scope')
        claims.update(overrides)
        return {"Authorization": "Bearer " + encode_hs256_jwt(claims, "test-runtime-secret")}

    def observation_headers(self, scope="observation.read", secret="test-observation-secret", **overrides):
        now = int(time.time())
        claims = {
            "iss": "ccsdk-hawkeye", "aud": "ccsdk-runtime-observability",
            "iat": now, "exp": now + 60, "jti": uuid.uuid4().hex,
            "sub": "hawkeye-collector", "scope": scope,
        }
        claims.update(overrides)
        return {"Authorization": "Bearer " + encode_hs256_jwt(claims, secret)}

    def seed(self, status="running"):
        self.store.create_run(
            "run-test", request=AgentRunRequest.from_dict(self.body), status=status,
            tenant_id="tenant-test", user_id="user-test",
            runtime_session_ref="provider-private", metadata={"messageId": "msg-test", "private": "internal-value"},
        )

    def seed_artifact(self):
        root = Path(self.temp.name)
        work = root / 'work'
        work.mkdir(exist_ok=True)
        (work / 'result.txt').write_bytes(b'result')
        item = publish_artifact('result.txt', 'result.txt', work, root / 'spool', root)
        async def register():
            await server.ARTIFACT_DELIVERY.accept('run-test', root / 'spool', item['artifactId'])
            await server.ARTIFACT_DELIVERY.wait('run-test')
        asyncio.run(register())
        return server.ARTIFACT_DELIVERY.list('run-test')[0]

    def test_run_idempotency_binds_domain_name(self):
        self.seed()
        changed = dict(self.body, domainName='other-school.example.test')
        request = AgentRunRequest.from_dict(changed)
        with self.assertRaisesRegex(PermissionError, 'Run request mismatch'):
            self.store.create_run('run-test', request=request, tenant_id='tenant-test', user_id='user-test')

    def test_create_run_uses_body_domain_without_jwt_domain_claim(self):
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            response = self.client.post('/internal/v1/runs', json=self.body,
                headers=self.headers('run.execute'))
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.store.get_run('run-test')['metadata']['domainName'], 'school.example.test')

    def test_observation_requires_observation_jwt_and_business_reports_stay_identity_bound(self):
        self.seed()
        observer=Observer(Path(self.temp.name)/'observe.db',enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server,'OBSERVATION',observer):
            for endpoint in ('info', 'records', 'snapshot', 'metrics'):
                path='/internal/observability/v1/'+endpoint
                self.assertEqual(self.client.get(path).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.headers()).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(scope='run.read')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(scope=['observation.read','run.execute'])).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(runId='run-test')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(sub='other-service')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(aud='ccsdk-runtime')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(aud=['ccsdk-runtime-observability','ccsdk-runtime'])).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(iss='string-ai-center-service')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(secret='wrong-secret')).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(exp=int(time.time())-1)).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers(exp=int(time.time())+3600)).status_code, 401)
                self.assertEqual(self.client.get(path,headers=self.observation_headers()).status_code, 200)
            self.assertEqual(self.client.get('/internal/observability/v1/metrics',headers=self.observation_headers()).headers.get('x-ccsdk-instance-id'), observer.instance_id)
            self.assertEqual(self.client.get('/internal/observability/v1/info',headers=self.headers()).status_code,401)
            self.assertEqual(self.client.get('/internal/observability/v1/info',headers={**self.observation_headers(),'Origin':'http://browser.example'}).status_code,403)
            self.assertEqual(self.client.get('/internal/v1/runs/run-test',headers=self.observation_headers()).status_code,401)

    def test_runtime_first_text_excludes_whitespace_only_sdk_chunks(self):
        self.seed()
        timing=server.telemetry.Timing('runtime',active=True)
        server.RUN_TIMINGS['run-test']=timing
        async def exercise():
            await server._handle_agent_event('run-test',{'type':'text','text':'  \n '})
            self.assertNotIn('first_text',timing.elapsed)
            await server._handle_agent_event('run-test',{'type':'text','text':'hello'})
        asyncio.run(exercise())
        self.assertIn('first_text',timing.elapsed)

    def test_runtime_first_message_ignores_worker_timing_events(self):
        self.seed()
        timing=server.telemetry.Timing('runtime',active=True)
        server.RUN_TIMINGS['run-test']=timing
        asyncio.run(server._handle_agent_event('run-test',{
            'type':'performance','version':1,'scope':'worker_boot',
            'elapsedMs':{'imported':10},'cpuMs':{},'counts':{},
        }))
        self.assertNotIn('first_message',timing.elapsed)
        asyncio.run(server._handle_agent_event('run-test',{'type':'init'}))
        self.assertIn('first_message',timing.elapsed)

    def test_observation_requires_configured_secret(self):
        observer=Observer(Path(self.temp.name)/'observe-enabled.db',enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer), patch.object(server, 'OBSERVATION_JWT_SECRET', ''):
            response=self.client.get('/internal/observability/v1/info',headers=self.observation_headers())
        self.assertEqual(response.status_code,503)

    def test_observation_refuses_the_business_run_secret(self):
        observer=Observer(Path(self.temp.name)/'observe-shared-secret.db',enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer), patch.object(server, 'OBSERVATION_JWT_SECRET', 'test-runtime-secret'):
            response=self.client.get('/internal/observability/v1/info',headers=self.observation_headers(secret='test-runtime-secret'))
        self.assertEqual(response.status_code,503)

    def test_disabled_observation_returns_not_found_without_affecting_health(self):
        self.assertEqual(self.client.get('/internal/observability/v1/info').status_code, 404)
        self.assertEqual(self.client.get('/health').status_code, 200)

    def test_observation_conversion_failure_cannot_change_public_output(self):
        self.seed()
        with patch.object(server.OBSERVATION,'enabled',True), patch.object(server.OBSERVATION,'sdk',side_effect=OSError('disk unavailable')):
            asyncio.run(server._handle_agent_event('run-test',{'type':'text','text':'answer'}))
        self.assertEqual(self.store.events_after('run-test')[-1]['payload']['textDelta'],'answer')

    def test_performance_is_private_and_observation_switch_controls_recording(self):
        self.seed()
        event = {'type': 'performance', 'version': 1, 'scope': 'worker_run',
                 'elapsedMs': {'first_text': 10, 'token': 'business-token'},
                 'cpuMs': {}, 'prompt': 'private'}
        asyncio.run(server._handle_agent_event('run-test', event))
        self.assertEqual(self.store.events_after('run-test'), [])
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer):
            asyncio.run(server._handle_agent_event('run-test', event))
        observer.flush()
        trace = observer.read(0, 100)['records'][0]['data']
        self.assertEqual(trace['elapsedMs'], {'first_text': 10})
        self.assertNotIn('prompt', trace)
        self.assertEqual(self.store.events_after('run-test'), [])

    def test_performance_storage_failure_preserves_run_result_and_cleanup(self):
        self.seed()
        server.RUN_TIMINGS['run-test'] = server.telemetry.Timing('runtime', active=True)
        server.internal_tasks['run-test'] = object()

        async def stream(payload, *, timing_enabled=False):
            yield {'type': 'performance', 'version': 1, 'scope': 'worker_run',
                   'elapsedMs': {'first_text': 10}, 'cpuMs': {}, 'counts': {}}
            yield {'type': 'text', 'text': 'answer'}
            yield {'type': 'result', 'ok': True}

        with patch.object(server.OBSERVATION, 'enabled', True), \
             patch.object(server.OBSERVATION, 'sdk', side_effect=OSError('diagnostic storage unavailable')), \
             patch.object(server, '_runtime_mode_for_request', return_value='query'), \
             patch.object(server, '_internal_worker_payload', return_value={'timeout_ms': 2000}), \
             patch.object(server, '_clear_runtime_input') as clear, \
             patch.object(server, 'stream_agent', stream):
            asyncio.run(server._execute_internal_run(AgentRunRequest.from_dict(self.body),
                {'tenant': 'tenant-test', 'sub': 'user-test'}))
        self.assertEqual(self.store.get_run('run-test')['status'], 'succeeded')
        self.assertNotIn('run-test', server.RUN_TIMINGS)
        self.assertNotIn('run-test', server.OBSERVATION_SECRETS)
        self.assertNotIn('run-test', server.internal_tasks)
        clear.assert_called_once()

    def test_query_runtime_enables_worker_timing_from_observation_switch(self):
        self.seed()
        timing_values = []

        def stream(payload, *, timing_enabled=False):
            timing_values.append(timing_enabled)

            async def events():
                yield {'type': 'text', 'text': 'answer'}
                yield {'type': 'result', 'ok': True}

            return events()

        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer), \
             patch.object(server, 'stream_agent', stream), \
             patch.object(server, '_record_observation'), \
             patch.object(server, '_runtime_mode_for_request', return_value='query'), \
             patch.object(server, '_internal_worker_payload', return_value={'prompt': 'hello', 'timeout_ms': 2000}), \
             patch.object(server, '_clear_runtime_input'):
            asyncio.run(server._execute_internal_run(
                AgentRunRequest.from_dict(self.body),
                {'tenant': 'tenant-test', 'sub': 'user-test'},
            ))
        self.assertEqual(timing_values, [True])
        self.assertEqual(self.store.get_run('run-test')['status'], 'succeeded')

    def test_only_runtime_and_health_routes_are_exposed(self):
        """内部服务不暴露浏览器 API，也不接受浏览器直接发起 Run。"""
        paths = {route.path for route in server.app.routes}
        self.assertTrue(all(path == "/health" or path.startswith(("/internal/v1/", "/internal/observability/v1/", "/internal/config/v1/")) for path in paths), paths)
        self.assertNotIn('/internal/v1/runs/{run_id}/observations', paths)
        self.assertEqual(self.client.get("/health").status_code, 200)
        for path in ("/api/sessions", "/api/capabilities", "/api/models", "/api/files/test"):
            self.assertEqual(self.client.get(path).status_code, 404)
        response = self.client.post("/internal/v1/runs", headers={"Origin": "http://browser.example"})
        self.assertEqual(response.status_code, 403)

    def test_asset_management_routes_are_removed(self):
        for method, path in (
            ('GET', '/internal/v1/assets/catalog'),
            ('POST', '/internal/v1/assets/capabilities/validate'),
            ('POST', '/internal/v1/assets/capabilities/preview'),
            ('POST', '/internal/v1/assets/capabilities'),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.request(method, path).status_code, 404)

    def test_catalog_is_public_and_does_not_grant_run_access(self):
        for secret in ("test-runtime-secret", ""):
            with self.subTest(secret_configured=bool(secret)), patch.object(server, "RUNTIME_JWT_SECRET", secret):
                response = self.client.get("/internal/v1/capabilities")
                self.assertEqual(response.status_code, 200, response.text)
                items = response.json()["capabilities"]
                self.assertEqual({item["capabilityRef"] for item in items}, set(server.CAPABILITIES))
                for item in items:
                    self.assertEqual(set(item), {"capabilityRef", "name", "description", "supportsAttachments"})
        self.assertEqual(self.client.post("/internal/v1/runs", json=self.body).status_code, 401)
        self.seed()
        self.assertEqual(self.client.get("/internal/v1/runs/run-test").status_code, 401)
        self.assertEqual(self.client.post("/internal/v1/runs/run-test/cancel").status_code, 401)

    def test_all_capabilities_accept_standard_attachment_only_requests(self):
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            for capability in server.CAPABILITIES:
                run_id = 'attachment-' + capability
                body = {**self.body, 'runId': run_id, 'capabilityRef': capability,
                        'input': {'text': '', 'attachmentRefs': [{'fileId': 'authorized-file'}]}}
                response = self.client.post('/internal/v1/runs', json=body,
                    headers=self.headers('run.execute', runId=run_id, capabilityRef=capability))
                self.assertEqual(response.status_code, 202, response.text)

    def test_attachment_switch_uses_current_entry_not_startup_catalog(self):
        from runtime.capabilities import capability_entry, CAPABILITIES
        entry = capability_entry(CAPABILITIES['conversation'].directory)
        entry['supports_attachments'] = False
        body = {**self.body, 'input': {'text': '', 'attachmentRefs': [{'fileId': 'authorized-file'}]}}
        with patch('runtime.config.load_execution_entry', return_value={'capability': entry}), patch('server.load_execution_entry', return_value={'capability': entry}), patch.object(
                server, '_execute_internal_run', new_callable=AsyncMock) as execute:
            response = self.client.post('/internal/v1/runs', json=body, headers=self.headers('run.execute'))
        self.assertEqual(response.status_code, 400)
        self.assertIn('capability_does_not_support_attachments', response.text)
        execute.assert_not_called()

    def test_omitted_capability_binds_only_to_conversation_jwt(self):
        body={k:v for k,v in self.body.items() if k!='capabilityRef'}
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            self.assertEqual(self.client.post('/internal/v1/runs',json=body,
                headers=self.headers('run.execute',capabilityRef='document-writing')).status_code,401)
            self.assert_public_run(self.client.post('/internal/v1/runs',json=body,
                headers=self.headers('run.execute')),202)

    def test_detailed_evidence_uses_collection_jwt_and_stays_out_of_sse(self):
        self.seed()
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer), patch.dict('os.environ', {'TEST_API_KEY': 'private-test-key'}):
            asyncio.run(server._handle_agent_event('run-test', {'type': 'thinking', 'text': '测试模型返回的思考'}))
            asyncio.run(server._handle_agent_event('run-test', {'type': 'tool_use', 'id': 'c1', 'name': 'Read',
                'input': {'path': 'template.docx', 'text': 'private-test-key'}}))
            observer.flush()
            route = '/internal/observability/v1/records'
            self.assertEqual(self.client.get(route, headers=self.headers()).status_code, 401)
            response = self.client.get(route, headers=self.observation_headers())
        self.assertEqual(response.status_code, 200)
        self.assertIn('template.docx', response.text)
        self.assertNotIn('private-test-key', response.text)
        public = json.dumps(self.store.events_after('run-test'), ensure_ascii=False)
        self.assertNotIn('测试模型返回的思考', public)
        self.assertNotIn('template.docx', public)

    def test_upstream_failure_persists_failed_status_and_safe_sse(self):
        self.seed()
        raw = {'type': 'result', 'ok': False, 'code': 'upstream_service_error',
               'message': 'private-upstream-response', 'inputTokens': 17, 'outputTokens': 9}
        async def finish():
            await server._handle_agent_event('run-test', {'type': 'text', 'text': 'partial answer'})
            await server._handle_agent_event('run-test', raw)
            await server._finish_run('run-test', server.pending_terminals.pop('run-test'))
        observer = Observer(Path(self.temp.name) / 'observe.db', enabled=True)
        self.addCleanup(observer.close)
        with patch.object(server, 'OBSERVATION', observer):
            asyncio.run(finish())
        run = self.assert_public_run(self.client.get('/internal/v1/runs/run-test', headers=self.headers()))
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['error'], 'upstream_service_error')
        observer.flush()
        evidence = [r['data'] for r in observer.read(0, 100)['records'] if r['kind'] == 'evidence']
        self.assertEqual(evidence[-1]['code'], 'upstream_service_error')
        stored = self.store.events_after('run-test')
        self.assertNotIn('private-upstream-response', json.dumps(stored))
        response = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        self.assertEqual(response.status_code, 200)
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual([event['type'] for event in events], ['message.delta', 'run.failed'])
        self.assertEqual(events[0]['payload']['textDelta'], 'partial answer')
        self.assertEqual(events[-1]['payload']['code'], 'upstream_service_error')
        self.assertEqual(events[-1]['payload']['inputTokens'], 17)
        self.assertEqual(events[-1]['payload']['outputTokens'], 9)
        self.assertTrue(events[-1]['payload']['message'])
        self.assertNotEqual(events[-1]['payload']['message'], 'upstream_service_error')
        self.assertNotIn('private-upstream-response', response.text)
        self.assertFalse(any(event['type'] == 'run.completed' for event in events))

    def test_chart_capability_uses_existing_jwt_and_generic_execution(self):
        items = self.client.get('/internal/v1/capabilities').json()['capabilities']
        charts = [item for item in items if item['capabilityRef'] == 'chart-generation']
        self.assertEqual(len(charts), 1)
        self.assertEqual(charts[0]['name'], '图表生成')
        body = {**self.body, 'capabilityRef': 'chart-generation',
                'input': {'text': '甲10，乙20，请画柱状图。'}}
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            self.assertEqual(self.client.post('/internal/v1/runs', json=body,
                headers=self.headers('run.execute')).status_code, 401)
            self.assert_public_run(self.client.post('/internal/v1/runs', json=body,
                headers=self.headers('run.execute', capabilityRef='chart-generation')), 202)
        # 构建镜像不携带 .env；测试显式提供模型，避免依赖开发机配置。
        with patch.object(server, 'DEFAULT_MODEL', 'test-model'):
            payload = server._internal_worker_payload(AgentRunRequest.from_dict(body), Path(self.temp.name))
        self.assertEqual(payload['model'], server.load_execution_entry('chart-generation')['capability']['runtime']['model'])
        self.assertNotIn('workflow_name', payload)
        from runtime.config import build_options, create_run_services
        self.assertIsNone(create_run_services(payload))
        self.assertIn('charts', build_options(payload).mcp_servers)

    def test_business_session_shares_history_across_capabilities_but_not_identities(self):
        claims={'tenant':'tenant-test','sub':'user-test'}
        keys=[]
        for capability in (None,'document-writing','national-excellence-data-qa','chart-generation'):
            request=AgentRunRequest.from_dict({**self.body,'capabilityRef':capability})
            keys.append(server._client_session_key(request,claims))
        self.assertEqual(len(set(keys)), 1)
        for identity in ({'tenant': 'other', 'sub': 'user-test'},
                         {'tenant': 'tenant-test', 'sub': 'other'}):
            self.assertNotEqual(keys[0], server._client_session_key(request, identity))
        other = AgentRunRequest.from_dict({**self.body, 'businessSessionId': 'other'})
        self.assertNotEqual(keys[0], server._client_session_key(other, claims))

    def test_business_session_always_uses_client_and_stateless_keeps_configured_mode(self):
        for capability in ('conversation', 'image-generation', 'document-writing', 'chart-generation'):
            request = AgentRunRequest.from_dict({**self.body, 'capabilityRef': capability})
            with patch.object(server, 'runtime_mode_for', return_value='query'):
                self.assertEqual(server._runtime_mode_for_request(request), 'client')
                stateless = AgentRunRequest.from_dict({**self.body, 'businessSessionId': None,
                                                      'capabilityRef': capability})
                self.assertEqual(server._runtime_mode_for_request(stateless), 'query')

    def test_trusted_data_identity_does_not_enter_model_prompt(self):
        with patch.object(server, 'DEFAULT_MODEL', 'test-model'):
            payload=server._internal_worker_payload(AgentRunRequest.from_dict(self.body),Path(self.temp.name),
                claims={'tenant':'trusted-secret-tenant','sub':'trusted-secret-user'})
        self.assertEqual(payload['_data_identity']['tenant_id'],'trusted-secret-tenant')
        self.assertNotIn('trusted-secret-tenant',payload['prompt'])
        self.assertNotIn('trusted-secret-user',payload['prompt'])

    def test_database_request_can_be_queued_before_worker_validates_business_identity(self):
        body = {**self.body, 'capabilityRef': 'national-excellence-data-qa'}
        body.pop('credentials')
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            response = self.client.post('/internal/v1/runs', json=body,
                headers=self.headers('run.execute', capabilityRef=body['capabilityRef']))
        self.assertEqual(response.status_code, 202)
        self.assertIsNotNone(self.store.get_run('run-test'))

    def test_double_high_business_token_only_enters_private_worker_credentials(self):
        body = {**self.body, 'capabilityRef': 'national-excellence-data-qa'}
        with patch.object(server, '_execute_internal_run', new_callable=AsyncMock):
            response = self.client.post('/internal/v1/runs', json=body,
                headers=self.headers('run.execute', capabilityRef=body['capabilityRef']))
        self.assertEqual(response.status_code, 202)
        with patch.object(server, 'DEFAULT_MODEL', 'test-model'):
            payload = server._internal_worker_payload(AgentRunRequest.from_dict(body), Path(self.temp.name),
                claims={'tenant': 'tenant-test', 'sub': 'user-test'})
        self.assertEqual(payload.pop('credentials'), body['credentials'])
        self.assertNotIn('business-token', json.dumps(payload))
        self.assertNotIn('business-token', json.dumps(self.store.get_run('run-test')))
        self.assertNotIn('business-token', response.text)

    def test_test_school_marker_is_public_text_only_for_the_pinned_qa_run(self):
        from runtime.citations import stored_answer
        ref = 'national-excellence-data-qa'
        async def stream(payload, **kwargs):
            yield {'type': 'text', 'text': '【测试'}
            yield {'type': 'text', 'text': '学校数据】\n\n'}
            yield {'type': 'text', 'text': '项目合计'}
            yield {'type': 'text', 'text': '三项'}
            yield {'type': 'result', 'ok': True, 'structuredResult': 3}
        cases = [('fixture-school-b', False), (None, False), ('fixture-school-b', True)]
        for number, (fixed, structured) in enumerate(cases):
            rid = f'qa-marker-{number}'
            body = {**self.body, 'runId': rid, 'capabilityRef': ref, 'input': {'text': '只查本校'},
                    'credentials': {'platformBearer': encode_hs256_jwt({'tenantId': 'school-a'}, 'fixture')}}
            request = AgentRunRequest.from_dict(body)
            entry = server.load_execution_entry(ref)
            access = entry['_configuration']['databases']['schoolDoubleHigh']['access']
            access['tenantIds'] = ['self', 'fixture-school-b']
            if fixed:
                access['testTenantId'] = fixed
            if structured:
                entry['capability']['outputSchema'] = {'type': 'integer'}
            self.store.create_run(rid, request=request, tenant_id='school-a', user_id='user-test')
            with patch.object(server, 'stream_agent', stream), patch.object(server, '_runtime_mode_for_request', return_value='query'):
                asyncio.run(server._execute_internal_run(request, {'tenant': 'school-a', 'sub': 'user-test'}, execution_entry=entry))
            self.assertEqual(self.store.get_run(rid)['status'], 'succeeded')
            events = self.store.events_after(rid)
            started = next(e['payload'] for e in events if e['type'] == 'run.started')
            self.assertEqual(started.get('dataScopeLabel'), '【测试学校数据】' if fixed else None)
            if structured:
                self.assertEqual(self.store.get_result(rid), 3)
                self.assertFalse(any(e['type'] == 'message.delta' for e in events))
            else:
                self.assertEqual(stored_answer(self.store, rid), ('【测试学校数据】\n\n' if fixed else '') + '项目合计三项')
            self.assertNotIn('fixture-school-b', json.dumps(events))

    def test_payload_reaches_query_and_client_prompt_and_binds_retry(self):
        body = {**self.body, "payload": {"reportTitle": "Annual report", "year": 2026,
                                       "sections": [{"name": "Budget", "amount": 120}]}}
        request = AgentRunRequest.from_dict(body)
        with patch.object(server, 'DEFAULT_MODEL', "test-model"):
            for mode in ("query", "client"):
                result = server._internal_worker_payload(request, Path(self.temp.name) / mode, runtime_mode=mode)
                self.assertIn(json.dumps(body["payload"], ensure_ascii=False), result["prompt"])
                self.assertEqual(result['model'], server.load_execution_entry('conversation')['capability']['runtime']['model'])
                self.assertNotIn("workflow_name", result)
        with patch.object(server, "_execute_internal_run", new_callable=AsyncMock):
            self.assert_public_run(self.client.post("/internal/v1/runs", json=body,
                                                   headers=self.headers("run.execute")), 202)
            response = self.client.post("/internal/v1/runs", json={**body, "payload": {"year": 2027}},
                                        headers=self.headers("run.execute"))
            self.assertEqual(response.status_code, 409, response.text)

    def test_writing_budget_comes_from_trusted_capability_for_both_modes(self):
        # 验证预算来源而非固定部署值，允许可信Workflow调整长篇撰写时限。
        capability_path = Path(__file__).resolve().parents[1] / 'capability_packs/document-writing'
        expected_timeout = server.load_execution_entry('document-writing')['capability']['runtime']['timeout_ms']
        self.assertIs(type(expected_timeout), int)
        self.assertGreater(expected_timeout, 0)
        self.assertNotEqual(expected_timeout, 500)
        request = AgentRunRequest.from_dict({**self.body, 'capabilityRef': 'document-writing',
                                            'payload': {'timeout_ms': 1}})
        with patch.object(server, 'DEFAULT_MODEL', 'test-model'), patch.object(server, 'RUN_EXECUTION_TIMEOUT_MS', 500):
            for mode in ('query', 'client'):
                payload = server._internal_worker_payload(request, Path(self.temp.name) / mode, runtime_mode=mode)
                self.assertEqual(payload['timeout_ms'], expected_timeout)
            conversation = server._internal_worker_payload(AgentRunRequest.from_dict(self.body), Path(self.temp.name))
            self.assertEqual(conversation['timeout_ms'], server.load_execution_entry('conversation')['capability']['runtime']['timeout_ms'])

    def assert_public_run(self, response, status_code=200):
        self.assertEqual(response.status_code, status_code, response.text)
        run = response.json()["run"]
        self.assertEqual(set(run) - {"error"}, {"runId", "status", "lastSequence"})
        self.assertEqual(run["runId"], "run-test")
        return run

    def test_create_retry_and_query_hide_internal_record(self):
        with patch.object(server, "_execute_internal_run", new_callable=AsyncMock):
            created = self.client.post("/internal/v1/runs", json=self.body, headers=self.headers("run.execute"))
            self.assert_public_run(created, 202)
            self.assertEqual(created.json()["eventsUrl"], "/internal/v1/runs/run-test/events")
            retried = self.client.post("/internal/v1/runs", json=self.body, headers=self.headers("run.execute"))
            self.assert_public_run(retried)
        stored = self.store.get_run("run-test")
        self.assertEqual(stored["tenantId"], "tenant-test")
        self.assertEqual(stored["userId"], "user-test")
        self.assertEqual(stored["metadata"]["messageId"], "msg-test")
        self.assertNotIn("business-token", json.dumps(stored))
        self.store.update_status("run-test", "failed", error="timeout")
        result = self.assert_public_run(self.client.get("/internal/v1/runs/run-test", headers=self.headers()))
        self.assertEqual(result["error"], "timeout")

    def test_identity_still_checked_on_all_existing_run_routes(self):
        self.seed()
        for identity in ({"sub": "other-user"}, {"tenant": "other-tenant"}):
            for method, suffix, scope in (
                ("GET", "", "run.read"), ("GET", "/events", "run.read"),
                ("GET", "/artifacts", "run.read"),
                ("POST", "/cancel", "run.execute"),
            ):
                with self.subTest(identity=identity, suffix=suffix):
                    response = self.client.request(method, "/internal/v1/runs/run-test" + suffix,
                                                   headers=self.headers(scope, **identity))
                    self.assertEqual(response.status_code, 401, response.text)

    def test_run_routes_accept_grants_without_scope_or_with_existing_scopes(self):
        self.seed("succeeded")
        run_path = "/internal/v1/runs/run-test"
        for scope in (None, 'run.read', 'run.execute', 'run.control', 'run.cancel', ['run.read', 'run.execute']):
            for method, suffix, body in (
                ('GET', '', None), ('GET', '/events', None), ('GET', '/artifacts', None),
                ('POST', '/cancel', None),
            ):
                with self.subTest(scope=scope, suffix=suffix, body=body):
                    response = self.client.request(method, run_path + suffix,
                                                   headers=self.headers(scope), json=body)
                    self.assertEqual(response.status_code, 200, response.text)

    def test_business_token_cannot_replace_runtime_header(self):
        response = self.client.post("/internal/v1/runs", json=self.body)
        self.assertEqual(response.status_code, 401)
        response = self.client.post("/internal/v1/runs", json=self.body,
                                    headers={"Authorization": "Bearer business-token"})
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(self.store.get_run("run-test"))

    def test_jwt_identity_required_and_retry_cannot_change_owner(self):
        for identity in ({"sub": None}, {"tenant": None}):
            response = self.client.post("/internal/v1/runs", json=self.body,
                                        headers=self.headers("run.execute", **identity))
            self.assertEqual(response.status_code, 401, response.text)
        self.assertIsNone(self.store.get_run("run-test"))
        with patch.object(server, "_execute_internal_run", new_callable=AsyncMock):
            self.assert_public_run(self.client.post("/internal/v1/runs", json=self.body,
                                                   headers=self.headers("run.execute")), 202)
            for identity in ({"sub": "other-user"}, {"tenant": "other-tenant"}):
                response = self.client.post("/internal/v1/runs", json=self.body,
                                            headers=self.headers("run.execute", **identity))
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.store.get_run("run-test")["userId"], "user-test")

    def test_removed_control_endpoint_does_not_change_run(self):
        self.seed()
        for body in ({"option": "interrupt"}, {"option": "cancel"}, {}):
            with self.subTest(body=body):
                response = self.client.post("/internal/v1/runs/run-test/control", json=body,
                                            headers=self.headers("run.execute"))
                self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.store.get_run("run-test")["status"], "running")

    def test_cancel_reuses_creation_jwt_and_emits_one_terminal(self):
        headers = self.headers("run.execute")
        with patch.object(server, "_execute_internal_run", new_callable=AsyncMock):
            created = self.client.post('/internal/v1/runs', json=self.body, headers=headers)
        self.assertEqual(created.status_code, 202)
        for _ in range(3):
            response = self.client.post('/internal/v1/runs/run-test/cancel', headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['run']['status'], 'cancelled')
        terminals = [e for e in self.store.events_after('run-test') if e['type'] == 'run.cancelled']
        self.assertEqual(len(terminals), 1)

    def test_cancel_coalesces_concurrent_requests_and_survives_caller_disconnect(self):
        self.seed()
        async def exercise():
            entered, release = asyncio.Event(), asyncio.Event()
            commands = []
            async def cancel(run_id):
                commands.append(run_id)
                entered.set()
                await release.wait()
            async def execute():
                await release.wait()
                await server._finish_run('run-test', {'runId': 'run-test', 'type': 'run.cancelled', 'payload': {}})
            task = asyncio.create_task(execute())
            manager = SimpleNamespace(actor_for_run=lambda _: SimpleNamespace(active_run_id='run-test'), cancel=cancel)
            with patch.object(server, 'SESSION_MANAGER', manager), patch.object(server, 'internal_tasks', {'run-test': task}):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://runtime') as client:
                    headers = self.headers('run.execute')
                    first = asyncio.create_task(client.post('/internal/v1/runs/run-test/cancel', headers=headers))
                    await entered.wait()
                    second = asyncio.create_task(client.post('/internal/v1/runs/run-test/cancel', headers=headers))
                    await asyncio.sleep(0.02)
                    first.cancel()
                    await asyncio.gather(first, return_exceptions=True)
                    release.set()
                    response = await second
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()['run']['status'], 'cancelled')
                    self.assertEqual(commands, ['run-test'])
                    await task
        asyncio.run(asyncio.wait_for(exercise(), 2))

    def test_cancel_completion_race_returns_existing_terminal_state(self):
        for status in ('succeeded', 'failed', 'cancelled'):
            with self.subTest(status=status):
                if self.store.get_run('run-test') is None:
                    self.seed()
                self.store.update_status('run-test', 'running')
                async def cancel(_):
                    self.store.update_status('run-test', status)
                    raise server.SessionActorError('Run ended', code='run_not_active')
                manager = SimpleNamespace(actor_for_run=lambda _: SimpleNamespace(active_run_id='run-test'), cancel=cancel)
                with patch.object(server, 'SESSION_MANAGER', manager):
                    response = self.client.post('/internal/v1/runs/run-test/cancel', headers=self.headers('run.execute'))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()['run']['status'], status)

    def test_cancel_timeout_keeps_shared_operation_alive_until_terminal(self):
        self.seed()
        async def exercise():
            release = asyncio.Event()
            commands = []
            async def cancel(run_id):
                commands.append(run_id)
                await release.wait()
                await server._finish_run(run_id, {'runId': run_id, 'type': 'run.cancelled', 'payload': {}})
            manager = SimpleNamespace(actor_for_run=lambda _: SimpleNamespace(active_run_id='run-test'), cancel=cancel)
            settings = SimpleNamespace(timeouts=SimpleNamespace(worker_control_ms=10))
            with patch.object(server, 'SESSION_MANAGER', manager), patch.object(server, 'RUNTIME_SETTINGS', settings):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://runtime') as client:
                    headers = self.headers('run.execute')
                    for retry_headers in (headers, self.headers('run.execute')):
                        response = await client.post('/internal/v1/runs/run-test/cancel', headers=retry_headers)
                        self.assertEqual(response.status_code, 504, response.text)
                        self.assertEqual(self.store.get_run('run-test')['status'], 'running')
                    release.set()
                    response = await client.post('/internal/v1/runs/run-test/cancel', headers=headers)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()['run']['status'], 'cancelled')
                    self.assertEqual(commands, ['run-test'])
                    await asyncio.sleep(0)
                    self.assertEqual(server.internal_cancellations, {})
        asyncio.run(asyncio.wait_for(exercise(), 2))

    def test_repeated_cancel_still_requires_valid_resource_bound_authorization(self):
        self.seed('succeeded')
        for overrides in ({'sub': 'other'}, {'tenant': 'other'},
                          {'runId': 'other'}, {'businessSessionId': 'other'},
                          {'iat': int(time.time()) - 120, 'exp': int(time.time()) - 60}):
            with self.subTest(overrides=overrides):
                response = self.client.post('/internal/v1/runs/run-test/cancel',
                                            headers=self.headers(**{'scope': 'run.execute', **overrides}))
                self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.store.get_run('run-test')['status'], 'succeeded')

    def test_cancel_hides_internal_record_in_each_branch(self):
        self.seed()
        for mode in ("no-actor", "actor", "terminal"):
            with self.subTest(mode=mode):
                self.store.update_status("run-test", "succeeded" if mode == "terminal" else "running")
                manager = SimpleNamespace(actor_for_run=lambda _: SimpleNamespace(active_run_id="run-test"),
                                          cancel=AsyncMock()) if mode == "actor" else None
                with patch.object(server, "SESSION_MANAGER", manager):
                    response = self.client.post("/internal/v1/runs/run-test/cancel",
                                                headers=self.headers("run.execute"))
                self.assert_public_run(response)

    def test_events_and_artifacts_expose_only_their_own_data(self):
        self.seed("succeeded")
        raw = {"type": "tool_use", "id": "call-1", "name": "tool-1", "sessionId": "provider-private",
               "input": {"secret": "business-token"}, "metadata": {"private": "internal-value"}}
        event = server._public_internal_event("run-test", raw)
        self.store.append_event("run-test", {"protocolVersion": "agent-events/v1", **event})
        events = self.client.get("/internal/v1/runs/run-test/events", headers=self.headers())
        self.assertEqual(events.status_code, 200)
        for private in ("provider-private", "business-token", "internal-value", "tenantId", "userId"):
            self.assertNotIn(private, events.text)
        item = self.seed_artifact()
        listing = self.client.get("/internal/v1/runs/run-test/artifacts", headers=self.headers())
        self.assertEqual(listing.json(), {"files": [item]})
        download = self.client.get(f"/internal/v1/runs/run-test/artifacts/{item['artifactId']}/content", headers=self.headers())
        self.assertEqual(download.content, b"result")
        self.assertNotIn(self.temp.name, str(download.headers))

    def test_terminal_write_failure_rolls_back_before_notifying_subscribers(self):
        self.seed()
        run_id = 'run-test'
        self.store.create_steering(run_id, 'pending-guide', '补充条件')
        web = {'ref': 'w1', 'kind': 'web', 'title': '公告', 'url': 'https://example.org/news'}
        self.store.append_event(run_id, {'type': 'web.sources', 'payload': {'items': [web]}})
        self.store.append_event(run_id, {'type': 'message.delta', 'payload': {'textDelta': '查到公告。[^w1]'}})
        cursor = self.store.get_run(run_id)['lastSequence']
        subscriber = asyncio.Queue()
        completed = {'type': 'run.completed', 'runId': run_id, 'payload': {}}

        with patch.dict(server.internal_subscribers, {run_id: {subscriber}}):
            for write in ("BEFORE INSERT ON run_events WHEN json_extract(NEW.event_json, '$.type') = 'run.completed'",
                          "BEFORE UPDATE OF status ON runs WHEN NEW.status = 'succeeded'"):
                with self.subTest(write=write):
                    self.store._connection.execute(f"""CREATE TEMP TRIGGER reject_terminal {write}
                        BEGIN SELECT RAISE(ABORT, 'terminal write rejected'); END""")
                    try:
                        with self.assertRaisesRegex(sqlite3.IntegrityError, 'terminal write rejected'):
                            asyncio.run(server._finish_run(run_id, completed))
                    finally:
                        self.store._connection.execute("DROP TRIGGER reject_terminal")
                    self.assertEqual(self.store.get_run(run_id)['status'], 'running')
                    self.assertEqual(self.store.get_run(run_id)['lastSequence'], cursor)
                    self.assertEqual(self.store.get_steering(run_id, 'pending-guide')['status'], 'accepted')
                    self.assertEqual(self.store.events_after(run_id, cursor), [])
                    self.assertTrue(subscriber.empty())

            asyncio.run(server._finish_run(run_id, completed))
            asyncio.run(server._finish_run(run_id, {'type': 'run.cancelled', 'runId': run_id, 'payload': {}}))

        response = self.client.get('/internal/v1/runs/run-test/events', params={'afterSequence': cursor},
                                   headers=self.headers())
        self.assertEqual(response.status_code, 200)
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual([e['type'] for e in events], ['steering.unknown', 'run.completed'])
        self.assertEqual(events[-1]['payload']['retrieverResources'], {'version': 1, 'items': [web]})
        self.assertEqual([subscriber.get_nowait() for _ in range(subscriber.qsize())], events)
        self.assertEqual(self.store.get_run(run_id)['status'], 'succeeded')

    def test_terminal_sse_keeps_citations_when_markdown_defines_the_same_labels(self):
        self.seed()
        pages = [{'ref': f'w{n}', 'kind': 'web', 'title': f'公告 {n}', 'url': f'https://example.org/news/{n}'}
                 for n in range(1, 5)]
        chunks = ('结论。[^w', '1][^w4]\n\n普通链接：[^w2](https://example.org/other)、[公告][^w2]、[^w2][guide]。\n\n',
                  '[^w1]: https://example.org/written-one\n[^w4]: https://example.org/written-four\n'
                  '[^w2]: https://example.org/other\n[^w3]: https://example.org/unused\n'
                  '[guide]: https://example.org/guide\n')

        async def finish():
            await server._handle_agent_event('run-test', {'type': 'web.sources', 'payload': {'items': pages}})
            for chunk in chunks:
                await server._handle_agent_event('run-test', {'type': 'text', 'text': chunk})
            await server._handle_agent_event('run-test', {'type': 'result', 'ok': True})
            await server._finish_run('run-test', server.pending_terminals.pop('run-test'))

        def read_events(after=0):
            response = self.client.get('/internal/v1/runs/run-test/events', params={'afterSequence': after},
                                       headers=self.headers())
            self.assertEqual(response.status_code, 200)
            return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]

        asyncio.run(finish())
        events = read_events()
        self.assertEqual(''.join(e['payload']['textDelta'] for e in events if e['type'] == 'message.delta'), ''.join(chunks))
        terminal = events[-1]
        self.assertEqual(terminal['type'], 'run.completed')
        self.assertEqual(terminal['payload']['retrieverResources'], {'version': 1, 'items': [pages[0], pages[3]]})
        self.assertEqual(read_events(terminal['sequence'] - 1), [terminal])

    def test_artifacts_hide_internal_publication_metadata(self):
        self.seed('succeeded')
        item = self.seed_artifact()
        route = '/internal/v1/runs/run-test/artifacts'
        response = self.client.get(route, headers=self.headers())
        self.assertEqual(response.json(), {'files': [item]})
        for private in ('sha256', 'storagePath', self.temp.name, 'runId'):
            self.assertNotIn(private, response.text)
        self.assertEqual(self.client.get(route, params={'name': '.published.json'},
                                        headers=self.headers()).status_code, 400)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        detail = route + '/' + item['artifactId']
        self.assertEqual(self.client.get(detail, headers=self.headers()).json(), {'file': item})
        self.assertEqual(self.client.get(route + '/unknown', headers=self.headers()).status_code, 404)
        for suffix in ('', '/' + item['artifactId'], '/' + item['artifactId'] + '/content'):
            for identity in ({'sub': 'other-user'}, {'tenant': 'other-tenant'}):
                self.assertEqual(self.client.get(route + suffix, headers=self.headers(**identity)).status_code, 401)

    def test_ready_image_file_id_is_visible_in_http_listing_and_sse_replay(self):
        self.seed('succeeded')
        item = self.seed_artifact()
        record = self.store.artifact(item['artifactId'])
        asyncio.run(server.ARTIFACT_DELIVERY._state(record, 'ready', fileId='remote-image-id', suffix='png'))
        listing = self.client.get('/internal/v1/runs/run-test/artifacts', headers=self.headers())
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['files'][0]['fileId'], 'remote-image-id')
        events = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        self.assertEqual(events.status_code, 200)
        decoded = [json.loads(line[6:]) for line in events.text.splitlines() if line.startswith('data: ')]
        ready = [e for e in decoded if e['type'] == 'artifact.ready']
        self.assertEqual(ready[-1]['payload']['fileId'], 'remote-image-id')

    def test_event_replay_includes_file_result_after_more_than_500_events(self):
        self.seed('succeeded')
        for _ in range(505):
            self.store.append_event('run-test', {'type': 'message.delta', 'payload': {'textDelta': 'x'}})
        item = self.seed_artifact()
        self.store.append_event('run-test', {'type': 'run.completed', 'payload': {}})
        response = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
        self.assertEqual(events[-1]['type'], 'run.completed')
        self.assertIn({**item, 'displayName': '上传失败'},
                      [e['payload'] for e in events if e['type'] == 'artifact.failed'])
        self.assertEqual([e['sequence'] for e in events], list(range(1, len(events) + 1)))

    def test_sse_replay_removes_old_internal_tool_names(self):
        self.seed('succeeded')
        self.store.append_event('run-test', {'type': 'tool.started', 'payload': {
            'toolName': 'private-internal-tool', 'toolCallId': 'old-call', 'status': 'started'}})
        response = self.client.get('/internal/v1/runs/run-test/events', headers=self.headers())
        event = json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith('data: ')))
        self.assertNotIn('private-internal-tool', response.text)
        self.assertNotIn('toolName', event['payload'])
        self.assertEqual(event['payload']['displayName'], '')
        self.assertEqual(event['payload']['toolCallId'], 'old-call')

    def test_artifact_retry_endpoint_is_removed(self):
        self.seed('succeeded')
        item = self.seed_artifact()
        route = '/internal/v1/runs/run-test/artifacts/' + item['artifactId'] + '/retry'
        self.assertEqual(self.client.post(route, headers=self.headers('run.execute')).status_code, 404)
        self.assertNotIn('retryable', item)
