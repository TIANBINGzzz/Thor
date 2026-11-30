"""锁定版本的真实 SDK CLI 仅连接回环模型桩，覆盖 Query 和同一空白 Client 的连续轮次。"""
import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_worker
from runtime.config import agent_environment
from runtime.run_budget import BudgetExceeded
from tests.loopback_model import LoopbackModel
from tests.test_worker_output_schemas import frozen_payload


class WorkerOutputSchemaCLITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.directory = directory.name
        async def release_directory():
            # Windows 在中断 CLI 后稍晚释放 cwd 句柄，不能因此跳过临时数据清理。
            async with asyncio.timeout(5):
                while True:
                    try:
                        directory.cleanup()
                        return
                    except PermissionError:
                        await asyncio.sleep(.05)
        self.addAsyncCleanup(release_directory)
        self.model = LoopbackModel()
        self.addCleanup(self.model.close)
        environment = {**agent_environment(), 'ANTHROPIC_BASE_URL': self.model.url,
            'ANTHROPIC_AUTH_TOKEN': 'synthetic-loopback-key', 'CLAUDE_CONFIG_DIR': self.directory,
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'NO_PROXY': '127.0.0.1'}
        self.enterContext(patch('runtime.config.agent_environment', return_value=environment))
        self.enterContext(patch('runtime.config.load_execution_entry', side_effect=AssertionError('禁止重读能力')))
        self.schema = {'title': 'LOCAL_INTEGER_CONTRACT', 'type': 'object',
            'properties': {'count': {'type': 'integer'}}, 'required': ['count']}

    async def test_query_corrects_invalid_candidate_in_same_run(self):
        self.model.replies.extend(['{"count":"private-invalid"}', '{"count":null}', '{"count":2}'])
        events = []
        with patch.object(agent_worker, 'emit', events.append):
            await agent_worker.run(frozen_payload(self.directory, self.schema, timeout_ms=30000))
        final = next(e for e in events if e['type'] == 'result')
        self.assertTrue(final['ok'], final)
        self.assertEqual(final['structuredResult'], {'count': 2})
        self.assertEqual(len(self.model.requests), 3)
        self.assertIn('LOCAL_INTEGER_CONTRACT', json.dumps(self.model.requests[0]['messages']))
        self.assertFalse(any(e['type'] == 'text' for e in events))

    async def test_query_repairs_consume_model_call_budget_and_cannot_return_result_after_it(self):
        self.model.replies.extend(['{"count":"invalid"}', '{"count":2}'])
        payload = frozen_payload(self.directory, self.schema, timeout_ms=30000)
        payload['_execution_entry']['capability']['runtime']['max_model_calls'] = 1
        events = []
        with patch.object(agent_worker, 'emit', events.append), self.assertRaisesRegex(BudgetExceeded, 'model_call'):
            await agent_worker.run(payload)
        self.assertFalse(any(e['type'] in {'result', 'text'} for e in events))

    async def test_query_and_reused_client_require_whole_main_answer_not_last_public_block(self):
        mixed = ['ordinary heading', '42']
        rounds = [[mixed, '43'], [mixed, mixed, mixed]]
        for mode in ('query', 'client'):
            with self.subTest(mode=mode):
                groups, current, calls = [], [], []
                finished = asyncio.Event()
                def emit(event):
                    current.append(event)
                    if event['type'] in {'client_run_completed', 'client_error'}:
                        finished.set()
                def payload(i):
                    return frozen_payload(self.directory, {'type': 'integer'}, type='client_query',
                        prompt=f'Synthetic grouped response {i}', run_id=f'blocks-{i}', timeout_ms=30000)
                async def execute(queue=None):
                    for i, replies in enumerate(rounds):
                        before = len(self.model.requests)
                        self.model.replies.clear()
                        self.model.replies.extend(replies)
                        if queue is None:
                            await agent_worker.run(payload(i))
                        else:
                            finished.clear()
                            queue.put_nowait(payload(i))
                            await finished.wait()
                        calls.append(len(self.model.requests) - before)
                        groups.append(current[:])
                        current.clear()
                    if queue is not None:
                        queue.put_nowait({'type': 'client_close'})
                with patch.object(agent_worker, 'emit', emit):
                    if mode == 'query':
                        await execute()
                    else:
                        with patch.object(agent_worker, '_read_client_commands', execute):
                            await asyncio.wait_for(agent_worker.run_client(frozen_payload(self.directory)), 60)
                finals = [next(e for e in g if e['type'] == 'result') for g in groups]
                self.assertEqual(calls, [2, 3])
                self.assertEqual(finals[0]['structuredResult'], 43)
                self.assertEqual(finals[1]['code'], 'output_schema_invalid')
                self.assertNotIn('structuredResult', finals[1])
                self.assertFalse(any(e['type'] == 'text' for g in groups for e in g))
                if mode == 'client':
                    self.assertEqual(finals[0]['sessionId'], finals[1]['sessionId'])

    async def test_blank_client_changes_schema_denies_repair_tool_and_reuses_free_text_mode(self):
        destination = Path(self.directory, 'should-stay-absent.txt')
        rounds = [
            (self.schema, ['{"count":"invalid"}', {'name': 'Write',
                'input': {'file_path': str(destination), 'content': 'forbidden repair'}}, '{"count":0}']),
            ({'type': 'null'}, ['null']),
            (None, ['ordinary prose']),
            (self.schema, ['invalid-one', 'invalid-two', 'invalid-three']),
        ]
        groups, current = [], []
        finished = asyncio.Event()

        def emit(event):
            current.append(event)
            if event['type'] in {'client_run_completed', 'client_error'}:
                groups.append(current[:])
                current.clear()
                finished.set()

        async def commands(queue):
            for index, (schema, replies) in enumerate(rounds):
                self.model.replies.extend(replies)
                finished.clear()
                queue.put_nowait(frozen_payload(self.directory, schema, type='client_query',
                    prompt=f'Synthetic turn {index}', run_id=f'run-{index}', timeout_ms=30000))
                await finished.wait()
            queue.put_nowait({'type': 'client_close'})

        with patch.object(agent_worker, 'emit', emit), patch.object(agent_worker, '_read_client_commands', commands):
            await asyncio.wait_for(agent_worker.run_client(frozen_payload(self.directory)), 60)
        self.assertEqual(len(groups), 4, groups)
        results = [next(e for e in group if e['type'] == 'result') for group in groups]
        self.assertEqual(len({e['sessionId'] for e in results}), 1)
        self.assertEqual(results[0]['structuredResult'], {'count': 0})
        self.assertFalse(destination.exists(), '修正时实际文件不能写入')
        self.assertIsNone(results[1]['structuredResult'])
        self.assertNotIn('structuredResult', results[2])
        self.assertIn('ordinary prose', ''.join(e['text'] for e in groups[2] if e['type'] == 'text'))
        self.assertEqual(results[3]['code'], 'output_schema_invalid')
        self.assertNotIn('structuredResult', results[3])
        self.assertFalse(any(e['type'] == 'text' for i in (0, 1, 3) for e in groups[i]))
        self.assertEqual(len(self.model.requests), sum(len(replies) for _, replies in rounds))

    async def test_steered_client_commits_only_the_answer_to_the_applied_steer(self):
        self.model.replies.extend(['1', '2'])
        loop = asyncio.get_running_loop()
        first_request = asyncio.Event()
        delivered = threading.Event()
        done = asyncio.Event()
        events = []

        def hold_first(count):
            if count == 1:
                loop.call_soon_threadsafe(first_request.set)
                delivered.wait(10)
        self.model.before_reply = hold_first

        def emit(event):
            events.append(event)
            if event['type'] == 'client_steer_ack' and event['status'] == 'delivered':
                delivered.set()
            if event['type'] in ('client_run_completed', 'client_error'):
                done.set()

        async def commands(queue):
            queue.put_nowait(frozen_payload(self.directory, {'type': 'integer'}, type='client_query',
                prompt='Initial request', run_id='steer', timeout_ms=30000))
            await first_request.wait()
            queue.put_nowait({'type': 'client_steer', 'run_id': 'steer', 'message_id': 'change', 'text': 'Give new value'})
            await done.wait()
            queue.put_nowait({'type': 'client_close'})

        try:
            with patch.object(agent_worker, 'emit', emit), patch.object(agent_worker, '_read_client_commands', commands):
                await asyncio.wait_for(agent_worker.run_client(frozen_payload(self.directory)), 40)
        finally:
            delivered.set()
        self.assertEqual([e['status'] for e in events if e['type'] == 'client_steer_ack'], ['delivered', 'applied'])
        finals = [e for e in events if e['type'] == 'result']
        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0]['structuredResult'], 2)
        self.assertFalse(any(e['type'] == 'text' for e in events))
        self.assertEqual(len(self.model.requests), 2)


if __name__ == '__main__':
    unittest.main()
