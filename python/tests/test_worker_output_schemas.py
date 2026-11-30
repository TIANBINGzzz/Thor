"""用本轮冻结能力运行 Worker；模拟 SDK 回执丢失、取消和预算竞争。"""
import asyncio
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import agent_worker
from runtime.claude_sdk import ClientState, ClientTurnPolicy, SDKMessage
from runtime.config import build_options, prepare_capability_assets
from runtime.configuration import execution_entry
from runtime.run_budget import BudgetExceeded, RunBudget
from tests.deployment_fixtures import configuration_rows


def frozen_payload(directory, schema=None, **extra):
    rows = configuration_rows()
    rows['capabilities']['conversation']['config']['toolRefs'] = []
    rows['models'][rows['capabilities']['conversation']['model_ref']]['model_name'] = 'claude-sonnet-4-6'
    entry = execution_entry(rows=rows)
    if schema is not None:
        entry['capability']['outputSchema'] = schema
    return {'_execution_entry': entry, 'capability_ref': 'conversation', 'cwd': directory, 'model': 'claude-sonnet-4-6',
            'prompt': '合成测试', **extra}


async def hook(hooks, name, **values):
    return await hooks[name][0].hooks[0]({'hook_event_name': name, **values}, None, {})


def result(text, **extra):
    return SDKMessage('result', {'subtype': 'success', 'is_error': False, 'result': text, **extra})


def answer(message_id, *texts):
    return SDKMessage('assistant', {'message_id': message_id, 'content': [{'type': 'text', 'text': t} for t in texts]})


class WorkerOutputSchemaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    async def query(self, schema, script, **payload_extra):
        payload = frozen_payload(self.directory, schema, **payload_extra)
        events = []
        # Worker 只用父进程冻结的契约；禁止在 Query 执行中重读配置库。
        with patch('runtime.config.load_execution_entry', side_effect=AssertionError('配置不应重读')), \
                patch.object(agent_worker, 'emit', events.append), patch.object(agent_worker, 'stream_query', script):
            await agent_worker.run(payload)
        return events

    async def test_valid_stop_is_required_even_when_sdk_returns_success_and_valid_text(self):
        async def no_stop(prompt, options, **kw):
            yield SDKMessage('assistant', {'message_id': 'synthetic',
                'content': [{'type': 'text', 'text': '"private-candidate"'}]})
            yield result('"private-candidate"')
        events = await self.query({}, no_stop)
        self.assertNotIn('private-candidate', json.dumps(events))
        final = next(e for e in events if e['type'] == 'result')
        self.assertFalse(final['ok'])
        self.assertEqual(final['code'], 'output_schema_invalid')
        self.assertNotIn('structuredResult', final)

    async def test_query_requires_one_sdk_completion_before_releasing_result(self):
        for count in (0, 2):
            with self.subTest(count=count):
                async def run(prompt, options, **kw):
                    yield answer('one', 'null')
                    await hook(options.hooks, 'Stop', last_assistant_message='null')
                    for _ in range(count):
                        yield result('null')
                events = await self.query({'type': 'null'}, run)
                results = [e for e in events if e['type'] == 'result']
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]['code'], 'output_schema_invalid')
                self.assertNotIn('structuredResult', results[0])

    async def test_final_gate_checks_native_main_answer_even_if_stop_arrived_first(self):
        for blocks in ([], ['ordinary heading', '42'], ['41']):
            with self.subTest(blocks=blocks):
                async def run(prompt, options, **kw):
                    await hook(options.hooks, 'Stop', last_assistant_message='42')
                    for block in blocks:
                        yield answer('late-main', block)
                    yield result('42')
                final = next(e for e in await self.query({'type': 'integer'}, run) if e['type'] == 'result')
                self.assertEqual(final['code'], 'output_schema_invalid')
                self.assertNotIn('structuredResult', final)

    async def test_previous_response_tool_and_thinking_are_not_part_of_final_text(self):
        async def run(prompt, options, **kw):
            yield answer('previous-tool-response', 'Working', 'Collecting evidence')
            yield SDKMessage('assistant', {'message_id': 'previous-tool-response', 'content': [
                {'type': 'tool_use', 'id': 'lookup', 'name': 'Read', 'input': {}}]})
            yield SDKMessage('assistant', {'message_id': 'final-main-response', 'content': [
                {'type': 'thinking', 'thinking': 'private reasoning'}]})
            yield answer('final-main-response', '42')
            self.assertEqual(await hook(options.hooks, 'Stop', last_assistant_message='42'), {})
            yield result('42')
        final = next(e for e in await self.query({'type': 'integer'}, run) if e['type'] == 'result')
        self.assertEqual(final['structuredResult'], 42)

    async def test_stop_waits_for_main_model_end_and_cancel_wakes_waiting_hook(self):
        policy = ClientTurnPolicy()
        options = build_options(frozen_payload(self.directory, {'type': 'integer'}), turn_policy=policy)
        def marker(kind, **fields):
            policy.observe_answer(SDKMessage('stream', {'event': {'type': kind, **fields}}))
        async def pending_stop():
            entered = asyncio.Event()
            async def call():
                entered.set()
                return await hook(options.hooks, 'Stop', session_id='session', last_assistant_message='42')
            task = asyncio.create_task(call())
            await entered.wait()
            self.assertFalse(task.done())
            return task
        marker('message_start', message={'id': 'tool-step'})
        policy.observe_answer(answer('tool-step', 'Working'))
        marker('message_delta', delta={'stop_reason': 'tool_use'})
        marker('message_stop')
        stop = await pending_stop()
        marker('message_start', message={'id': 'answer'})
        policy.observe_answer(answer('answer', 'heading'))
        policy.observe_answer(answer('answer', '42'))
        marker('message_delta', delta={'stop_reason': 'end_turn'})
        marker('message_stop')
        self.assertEqual((await asyncio.wait_for(stop, 1))['decision'], 'block')
        next_stop = await pending_stop()
        policy.cancel()
        self.assertEqual(await asyncio.wait_for(next_stop, 1), {})

    async def test_only_validated_main_stop_and_matching_final_text_can_produce_a_result(self):
        for mode in ('subagent', 'background', 'mismatch', 'new-prompt', 'missing-prompt-id', 'parse-markdown', 'extra-json'):
            with self.subTest(mode=mode):
                async def run(prompt, options, **kw):
                    hooks = options.hooks
                    text = 'false'
                    yield answer('main', text)
                    if mode == 'subagent':
                        await hook(hooks, 'Stop', last_assistant_message=text, agent_id='sub-agent')
                    elif mode == 'missing-prompt-id':
                        await hook(hooks, 'UserPromptSubmit', prompt_id='current', prompt='补充要求')
                        await hook(hooks, 'Stop', last_assistant_message=text)
                    elif mode == 'new-prompt':
                        await hook(hooks, 'Stop', last_assistant_message=text)
                        await hook(hooks, 'UserPromptSubmit', prompt='补充要求')
                    else:
                        text = {'parse-markdown': '```json\nfalse\n```', 'extra-json': 'false\ntrue'}.get(mode, text)
                        await hook(hooks, 'Stop', last_assistant_message=text)
                    yield result('true' if mode == 'mismatch' else text,
                                 **({'origin': {'kind': 'task-notification'}} if mode == 'background' else {}))
                final = next(e for e in await self.query({'type': 'boolean'}, run) if e['type'] == 'result')
                self.assertEqual(final['code'], 'output_schema_invalid')
                self.assertNotIn('structuredResult', final)

    async def test_null_false_zero_and_empty_results_are_present_but_never_streamed(self):
        for value in (None, False, 0, '', [], {}):
            with self.subTest(value=value):
                text = json.dumps(value)
                async def run(prompt, options, **kw):
                    self.assertTrue(options.include_partial_messages, '修正轮必须计入可观察模型预算')
                    yield SDKMessage('stream', {'event': {'type': 'content_block_delta',
                        'delta': {'type': 'text_delta', 'text': 'private-partial'}}})
                    yield SDKMessage('assistant', {'content': [{'type': 'text', 'text': 'private-subagent'}]},
                                     parent_tool_use_id='sub')
                    yield SDKMessage('assistant', {'message_id': 'main', 'content': [{'type': 'text', 'text': text},
                        {'type': 'tool_use', 'id': 'progress', 'name': 'Read', 'input': {}}]})
                    self.assertEqual(await hook(options.hooks, 'Stop', last_assistant_message=text), {})
                    yield result(text)
                events = await self.query({}, run)
                self.assertFalse(any(e['type'] == 'text' for e in events))
                self.assertTrue(any(e['type'] == 'tool_use' for e in events))
                final = next(e for e in events if e['type'] == 'result')
                self.assertTrue(final['ok'])
                self.assertEqual(final['structuredResult'], value)

    async def test_two_repairs_share_the_tool_policy_and_cannot_reopen_after_exhaustion(self):
        schema = {'type': 'object', 'properties': {'count': {'type': 'integer'}}, 'required': ['count']}
        policy = ClientTurnPolicy()
        payload = frozen_payload(self.directory, schema)
        prepare_capability_assets(payload)
        options = build_options(payload)
        options.allowed_tools = ['mcp__local__*']
        policy.bind(options, output_schema=schema)
        options.hooks = policy.hooks()
        tools = ('Read', 'mcp__local__synthetic')
        for tool in tools:
            self.assertEqual(await hook(options.hooks, 'PreToolUse', tool_name=tool), {})
        for attempt in range(3):
            verdict = await hook(options.hooks, 'Stop', last_assistant_message='{"count":"private-value"}')
            if attempt < 2:
                self.assertEqual(verdict['decision'], 'block')
                self.assertIn('count', verdict['reason'])
                self.assertIn('type', verdict['reason'])
                self.assertNotIn('private-value', verdict['reason'])
            else:
                self.assertEqual(verdict, {})
            for tool in tools:
                denial = (await hook(options.hooks, 'PreToolUse', tool_name=tool))['hookSpecificOutput']
                self.assertEqual(denial['permissionDecision'], 'deny')
        with patch.object(agent_worker, 'emit') as output:
            async def receive(**kw):
                await hook(options.hooks, 'Stop', last_assistant_message='{"count":2}')
                yield result('{"count":2}')
            await agent_worker._receive_client_response(SimpleNamespace(receive_response=receive), {}, {},
                asyncio.Queue(), None, policy=policy)
        self.assertEqual(output.call_args.args[0]['code'], 'output_schema_invalid')
        policy.clear()
        self.assertEqual(await hook(options.hooks, 'Stop', last_assistant_message='null'), {})
        self.assertNotIn('count', (await hook(options.hooks, 'UserPromptSubmit'))['hookSpecificOutput']['additionalContext'])

    async def test_valid_candidate_cannot_override_sdk_failure_or_expose_provider_error_body(self):
        for fields in ({'is_error': True, 'errors': ['private-error']},
                       {'subtype': 'error_max_turns', 'terminal_reason': 'max_turns'},
                       {'terminal_reason': 'aborted_streaming'}):
            with self.subTest(fields=fields):
                async def run(prompt, options, **kw):
                    await hook(options.hooks, 'Stop', last_assistant_message='null')
                    yield result('null', **fields)
                events = await self.query({'type': 'null'}, run)
                final = next(e for e in events if e['type'] == 'result')
                self.assertFalse(final['ok'])
                self.assertNotIn('structuredResult', final)
                self.assertNotEqual(final.get('code'), 'output_schema_invalid')
                self.assertNotIn('private-error', json.dumps(events))

    async def test_budget_failure_outranks_earlier_mcp_failure(self):
        callback = None
        def bind(payload, **kwargs):
            nonlocal callback
            callback = kwargs['mcp_error_sink']
            return build_options(payload, **kwargs)
        async def run(prompt, options, **kw):
            callback({'stage': 'mcp_tool'})
            await hook(options.hooks, 'Stop', last_assistant_message='null')
            yield result('null', subtype='error_max_turns', terminal_reason='max_turns')
        with patch.object(agent_worker, 'build_options', bind):
            events = await self.query({'type': 'null'}, run)
        final = next(e for e in events if e['type'] == 'result')
        self.assertEqual(final['code'], 'execution_budget_exceeded')
        self.assertNotIn('structuredResult', final)

    async def test_failed_budget_and_cancel_do_not_release_a_valid_candidate(self):
        policy = ClientTurnPolicy()
        options = build_options(frozen_payload(self.directory, {'type': 'null'}), turn_policy=policy)
        async def receive(**kw):
            await hook(options.hooks, 'Stop', last_assistant_message='null')
            yield result('null')
        client = SimpleNamespace(receive_response=receive, state=ClientState.READY)
        budget = RunBudget({})
        budget.fail('token_budget_exceeded')
        with patch.object(agent_worker, 'emit') as emit:
            with self.assertRaises(BudgetExceeded):
                await agent_worker._receive_client_response(client, {'run_id': 'one'}, {}, asyncio.Queue(), None,
                                                            budget=budget, policy=policy)
            commands = asyncio.Queue()
            commands.put_nowait({'type': 'client_cancel', 'run_id': 'one'})
            self.assertTrue((await agent_worker._receive_client_response(client, {'run_id': 'one'}, {}, commands,
                                                                         None, policy=policy)).cancelled)
            emit.assert_not_called()

    async def test_structured_run_bypasses_chart_text_fallback_but_delivers_artifact_progress(self):
        from runtime.chart_delivery import ChartDelivery
        policy = ClientTurnPolicy()
        options = build_options(frozen_payload(self.directory, {'type': 'null'}), turn_policy=policy)
        events = []
        charts = ChartDelivery(events.append)
        charts.record('```mermaid\ngraph LR\n A-->B\n```')
        async def receive(**kw):
            yield SDKMessage('assistant', {'content': [{'type': 'tool_use', 'name': 'Write', 'id': 'file', 'input': {}}]})
            yield answer('main', 'null')
            await hook(options.hooks, 'Stop', last_assistant_message='null')
            yield result('null')
        with patch.object(agent_worker, 'emit', events.append):
            await agent_worker._receive_client_response(SimpleNamespace(receive_response=receive), {}, {},
                asyncio.Queue(), None, chart_delivery=charts, policy=policy)
        self.assertEqual([e['type'] for e in events], ['tool_use', 'result'])


if __name__ == '__main__':
    unittest.main()
