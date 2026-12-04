"""验证视频能力的逐轮连接、单次提交和 MP4 成果交付。"""
import asyncio
import json
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from capability_packs.registry import load_pack
from tests.deployment_fixtures import configuration_rows
from runtime.capability_operations import build_operation_server
from runtime.configuration import execution_entry
from runtime.deployment_config import configuration_scope, worker_configuration

REF = 'video-generation'
KEY = 'only-the-video-provider'
REAL_CLIENT = httpx.AsyncClient


def video_rows():
    rows = configuration_rows()
    rows['model_connections']['yyapi-video'] = dict(
        ref='yyapi-video', name='视频', base_url='https://video.test/v1',
        api_key=KEY, parameters={}, enabled=True)
    row = deepcopy(rows['capabilities']['conversation'])
    row.update(ref=REF, name='视频生成', prompt='根据描述生成视频', supports_attachments=False,
               skills=[], mcps=[], databases=[])
    row['config'] = {'execution': {'mode': 'direct'}, 'operationRefs': ['generate_video'],
                     'params': {'model': 'MiniMaxH3-2k', 'max_bytes': 4096},
                     'runtime': {'timeout_ms': 3600000, 'tool_timeout_ms': 3300000, 'max_turns': 8}}
    rows['capabilities'][REF] = row
    return rows


def mp4_box(kind, body):
    return (8 + len(body)).to_bytes(4, 'big') + kind + body


SAMPLE = (mp4_box(b'ftyp', b'isom\x00\x00\x00\x01isom') +
          mp4_box(b'moov', b'fixture') + mp4_box(b'mdat', b'frame-data'))


class VideoGenerationTests(unittest.IsolatedAsyncioTestCase):
    def test_provider_connection_only_reaches_the_selected_worker(self):
        from runtime.config import agent_environment
        from runtime.config_fields import ConfigurationError
        rows = video_rows()
        ordinary = execution_entry('conversation', rows=rows)
        with configuration_scope(ordinary['_configuration']):
            self.assertNotIn(KEY, repr(worker_configuration()))
        video = execution_entry(REF, rows=rows)
        with configuration_scope(video['_configuration']):
            self.assertEqual(worker_configuration()['operationConnection']['apiKey'], KEY)
            self.assertNotIn(KEY, repr(agent_environment({})))
        self.assertNotIn(KEY, repr(video['capability']))
        rows['model_connections']['yyapi-video']['enabled'] = False
        with self.assertRaises((ConfigurationError, ValueError)):
            execution_entry(REF, rows=rows)

    async def run_tool(self, serve, *, args=None, parallel=False, max_bytes=4096):
        rows = video_rows()
        rows['capabilities'][REF]['config']['modelConnectionRef'] = 'customer-video'
        rows['model_connections']['customer-video'] = {
            **rows['model_connections'].pop('yyapi-video'), 'ref': 'customer-video'}
        rows['capabilities'][REF]['config']['params']['max_bytes'] = max_bytes
        selected = execution_entry(REF, rows=rows)
        events = []
        transport = httpx.MockTransport(serve)
        def client(**kwargs):
            return REAL_CLIENT(transport=transport, **kwargs)
        with tempfile.TemporaryDirectory() as tmp, configuration_scope(selected['_configuration']), \
             patch('runtime.claude_sdk.create_sdk_mcp_server', side_effect=lambda name, **kw: kw), \
             patch('httpx.AsyncClient', side_effect=client):
            root = Path(tmp)
            work = root / 'work'
            work.mkdir()
            out = root / 'out'
            _, server, _ = build_operation_server(selected['capability'], {
                'run_id': 'run-video', 'work_directory': work, 'deliverables_directory': out,
                'session_directory': root, 'artifact_sink': events.append})
            self.assertEqual(server['timeout'], 3300000)
            tool = server['tools'][0]
            arguments = {'prompt': '桌上的茶杯冒着热气'} if args is None else args
            # SDK 的消息回调可在另一个异步上下文中执行，工具必须使用装配当轮的配置。
            with configuration_scope(execution_entry('conversation', rows=rows)['_configuration']):
                if parallel:
                    result, second = await asyncio.gather(tool.handler(arguments), tool.handler(arguments))
                    self.assertEqual(second, result)
                else:
                    result = await tool.handler(arguments)
            snapshots = [item.read_bytes() for item in out.glob('*/content')]
            self.assertEqual(list(work.iterdir()), [])
            return result, events, snapshots

    async def test_one_submission_publishes_one_identical_mp4(self):
        requests = []
        def serve(req):
            requests.append((req.method, req.url.path))
            self.assertEqual(req.headers.get('Authorization'), 'Bearer ' + KEY)
            if req.method == 'POST':
                self.assertEqual(json.loads(req.content), {'model': 'MiniMaxH3-2k', 'prompt': '桌上的茶杯冒着热气'})
                return httpx.Response(200, json={'id': 'video_123', 'status': 'queued'})
            if req.url.path.endswith('/content'):
                return httpx.Response(200, content=SAMPLE, headers={'content-type': 'video/mp4'})
            return httpx.Response(200, json={'id': 'video_123', 'status': 'completed',
                                             'video_url': 'https://unused.test/private'})
        result, events, snapshots = await self.run_tool(serve, parallel=True)
        self.assertFalse(result.get('isError'), result)
        receipt = json.loads(result['content'][0]['text'])
        self.assertEqual(set(receipt), {'artifactId', 'name', 'size'})
        self.assertEqual((receipt['size'], snapshots), (len(SAMPLE), [SAMPLE]))
        self.assertEqual(events, [{'type': 'artifact.published', 'artifactId': receipt['artifactId']}])
        self.assertEqual(requests, [('POST', '/v1/videos'), ('GET', '/v1/videos/video_123'),
                                    ('GET', '/v1/videos/video_123/content')])

    async def test_failed_or_uncertain_submission_cannot_be_billed_twice(self):
        for outcome in ('failed', 'unknown'):
            with self.subTest(outcome=outcome):
                submitted = []
                def serve(req):
                    if req.method == 'POST':
                        submitted.append(True)
                        if outcome == 'unknown':
                            raise httpx.ReadTimeout('private details', request=req)
                        return httpx.Response(200, json={'id': 'video_123', 'status': 'queued'})
                    return httpx.Response(200, json={'status': 'failed', 'error': {'message': KEY}})
                result, events, snapshots = await self.run_tool(serve, parallel=True)
                self.assertTrue(result['isError'])
                self.assertNotIn(KEY, str(result))
                self.assertEqual((submitted, events, snapshots), ([True], [], []))

    async def test_transient_status_and_queue_do_not_resubmit(self):
        calls = []
        states = iter([httpx.Response(503), httpx.Response(200, json={'status': 'queued'}),
                       httpx.Response(200, json={'status': 'in_progress'}), httpx.Response(200, json={'status': 'completed'})])
        def serve(req):
            calls.append(req.method)
            if req.method == 'POST':
                return httpx.Response(200, json={'id': 'job'})
            if req.url.path.endswith('/content'):
                return httpx.Response(200, content=SAMPLE)
            return next(states)
        with patch.dict(load_pack(REF).operations[0].execute.__globals__, POLL_SECONDS=0):
            result, events, snapshots = await self.run_tool(serve)
        self.assertFalse(result.get('isError'), result)
        self.assertEqual((calls, len(events), snapshots), (['POST'] + ['GET'] * 5, 1, [SAMPLE]))

    async def test_cancel_stops_waiting_for_the_provider(self):
        polling, stopped = asyncio.Event(), asyncio.Event()
        calls = []
        async def serve(req):
            calls.append(req.method)
            if req.method == 'POST':
                return httpx.Response(200, json={'id': 'job'})
            polling.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        task = asyncio.create_task(self.run_tool(serve))
        await asyncio.wait_for(polling.wait(), timeout=5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())
        self.assertEqual(calls, ['POST', 'GET'])

    async def test_download_redirect_never_receives_the_provider_key(self):
        hosts = []
        def serve(req):
            hosts.append(req.url.host)
            if req.method == 'POST':
                return httpx.Response(200, json={'id': 'job'})
            if req.url.path.endswith('/content'):
                return httpx.Response(307, headers={'location': 'https://other.test/private'})
            return httpx.Response(200, json={'status': 'completed'})
        result, events, snapshots = await self.run_tool(serve)
        self.assertTrue(result['isError'])
        self.assertEqual((hosts, events, snapshots), (['video.test'] * 3, [], []))

    async def test_bad_or_oversized_media_is_never_published(self):
        for content, limit in [(b'<html>bad</html>', 4096), (SAMPLE[:-2], 4096), (SAMPLE, 16)]:
            with self.subTest(size=len(content), limit=limit):
                def serve(req):
                    if req.method == 'POST':
                        return httpx.Response(200, json={'id': 'abc', 'status': 'queued'})
                    if req.url.path.endswith('/content'):
                        return httpx.Response(200, content=content, headers={'Content-Type': 'video/mp4'})
                    return httpx.Response(200, json={'status': 'completed'})
                result, events, snapshots = await self.run_tool(serve, max_bytes=limit)
                self.assertTrue(result['isError'])
                self.assertEqual((events, snapshots), ([], []))

    async def test_caller_cannot_override_provider(self):
        result, events, snapshots = await self.run_tool(
            lambda req: self.fail('不应发出请求'), args={'prompt': '茶杯', 'baseUrl': 'https://other.test'})
        self.assertTrue(result['isError'])
        self.assertEqual((events, snapshots), ([], []))
