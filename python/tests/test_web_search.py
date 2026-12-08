import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from runtime.claude_sdk import SDKToolScope
from runtime.tool_catalog import TOOL_CATALOG
from tools.web_search import search_web, create_web_server, provide_tool


NATIVE_URL = 'https://example.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation'


def dashscope_sse(*frames):
    body = ''.join(f'id:{i}\nevent:result\n:HTTP_STATUS/200\ndata: {json.dumps(frame, ensure_ascii=False)}\n\n'
                   for i, frame in enumerate(frames, 1))
    return httpx.Response(200, headers={'content-type': 'text/event-stream;charset=utf-8'}, content=body)


def sources_frame(*sources):
    return {'output': {'search_info': {'search_results': list(sources)}}}


def attached_web_tool(run_state, source_sink):
    settings = {'baseUrl': 'https://example.maas.aliyuncs.com/api/v1', 'apiKey': 'model-secret'}
    with patch('tools.web_search.deployment_section', return_value=settings), \
            patch('tools.web_search.create_sdk_mcp_server', side_effect=lambda name, **kw: kw['tools'][0]):
        _, tool = provide_tool(TOOL_CATALOG.resolve('web'), {
            'model': 'qwen', 'source_sink': source_sink, 'operation_services': SimpleNamespace(run_state=run_state)})
    return tool


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_and_public_event_agree_on_verified_source_before_tool_returns(self):
        events = []
        tool = attached_web_tool({}, events.append)
        response = dashscope_sse(
            sources_frame(
                {'url': 'file:///not-a-web-source'},
                {'url': 'https://user:private@example.org/a'},
                {'url': 'https://example.org:broken/port'},
                {'url': 'https://example.org/a\nb'},
                {'url': 'https://example.org/policy', 'title': '政策原文', 'site_name': '教育部',
                 'icon': 'https://example.org/logo.svg', 'index': 3,
                 'page_age': '2026-09-22', 'encrypted_content': 'upstream-only'},
            ),
            {'output': {'choices': [{'message': {'content': [{'text': '搜索摘要'}]}}]}},
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response))
        with patch('tools.web_search.httpx.AsyncClient', return_value=client):
            result = await tool.handler({'queries': ['本轮检索词']})

        expected = {'ref': 'w1', 'kind': 'web', 'title': '政策原文', 'url': 'https://example.org/policy',
                    'siteName': '教育部', 'icon': 'https://example.org/logo.svg', 'index': 3, 'pageAge': '2026-09-22'}
        self.assertEqual(events, [{'type': 'web.sources', 'payload': {'items': [expected]}}])
        group = json.loads(result['content'][0]['text'])['results'][0]
        self.assertEqual(group['sources'], [{**expected, 'citation': '[^w1]'}])
        self.assertEqual(group['query'], '本轮检索词')
        self.assertIn('搜索摘要', group['summary'])

    async def test_concurrent_calls_and_later_server_reuse_first_snapshot_of_same_url(self):
        run_state, events = {}, []
        first = attached_web_tool(run_state, events.append)
        second = attached_web_tool(run_state, events.append)
        positions = {'甲': 3, '乙': 8, '丙': 4, '丁': None}

        async def search(query, **kwargs):
            await asyncio.sleep(0)
            item = {'title': query, 'url': 'https://example.org/shared'}
            if positions[query] is not None:
                item['index'] = positions[query]
            return {'summary': '摘要', 'sources': [item]}

        with patch('tools.web_search.search_web', side_effect=search):
            results = await asyncio.gather(first.handler({'queries': ['甲', '乙']}), second.handler({'queries': ['丙']}))
            results.append(await attached_web_tool(run_state, events.append).handler({'queries': ['丁']}))
        self.assertEqual(len(events), 1)
        snapshots = events[0]['payload']['items']
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]['ref'], 'w1')
        self.assertEqual(snapshots[0]['index'], positions[snapshots[0]['title']])
        self.assertNotIn('pageAge', snapshots[0])
        for result in results:
            for group in json.loads(result['content'][0]['text'])['results']:
                expected = {**snapshots[0], 'citation': '[^w1]'}
                expected.pop('index')
                if positions[group['query']] is not None:
                    expected['index'] = positions[group['query']]
                self.assertEqual(group['sources'], [expected])

    async def test_new_source_events_split_at_twenty_and_next_run_starts_at_one(self):
        events = []
        tool = attached_web_tool({}, events.append)
        async def search(query, **kwargs):
            return {'summary': '', 'sources': [{'title': str(i), 'url': f'https://example.org/{query}/{i}'}
                                                for i in range(5)]}

        with patch('tools.web_search.search_web', side_effect=search):
            await tool.handler({'queries': ['a', 'b', 'c', 'd', 'e']})
            await tool.handler({'queries': ['b']})
            next_events = []
            await attached_web_tool({}, next_events.append).handler({'queries': ['e']})
        self.assertEqual([len(event['payload']['items']) for event in events], [20, 5])
        self.assertEqual(events[-1]['payload']['items'][-1]['ref'], 'w25')
        first_next = next_events[0]['payload']['items'][0]
        self.assertEqual((first_next['ref'], first_next['url']), ('w1', 'https://example.org/e/0'))

    async def test_retry_after_interrupted_publication_only_publishes_missing_sources(self):
        run_state, events = {}, []
        def interrupted_sink(event):
            if events:
                raise ValueError('第二批事件未写入')
            events.append(event)
        async def search(query, **kwargs):
            return {'summary': '', 'sources': [{'title': str(i), 'url': f'https://example.org/{query}/{i}'}
                                                for i in range(5)]}

        queries = {'queries': ['a', 'b', 'c', 'd', 'e']}
        with patch('tools.web_search.search_web', side_effect=search):
            first = await attached_web_tool(run_state, interrupted_sink).handler(queries)
            self.assertTrue(first.get('isError'), first)
            retry = await attached_web_tool(run_state, events.append).handler(queries)
        self.assertEqual([len(event['payload']['items']) for event in events], [20, 5])
        last_group = json.loads(retry['content'][0]['text'])['results'][-1]
        self.assertEqual([source['citation'] for source in last_group['sources']],
                         ['[^w21]', '[^w22]', '[^w23]', '[^w24]', '[^w25]'])

    async def test_previous_turn_web_tool_cannot_publish_to_a_reused_worker(self):
        scope, events = SDKToolScope(), []
        scope.start()
        with scope.capture():
            old_tool = attached_web_tool({}, events.append)
        scope.stop()
        await scope.drain(timeout_ms=1000)
        scope.start()
        with patch('tools.web_search.search_web', return_value={
                'summary': '旧轮摘要', 'sources': [{'title': '旧来源', 'url': 'https://example.org/old'}]}):
            late = await old_tool.handler({'queries': ['迟到调用']})
        scope.stop()
        self.assertTrue(late.get('isError'), late)
        self.assertEqual(events, [])

    async def test_mcp_thinking_switch_keeps_reasoning_private(self):
        for switch in (None, False, True):
            with self.subTest(thinking=switch):
                requests = []
                def respond(request):
                    requests.append(json.loads(request.content))
                    return dashscope_sse(
                        sources_frame({'title': '公开来源', 'url': 'https://example.org/source'}),
                        {'output': {'choices': [{'message': {'content': [], 'reasoning_content': 'private-reasoning'}}]}},
                        {'output': {'choices': [{'message': {'content': [{'text': '简短摘要'}]}}]}},
                    )
                client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                with patch('tools.web_search.create_sdk_mcp_server') as create:
                    create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
                    tool = create.call_args.kwargs['tools'][0]
                    schema = tool.input_schema
                    self.assertEqual(schema['properties']['thinking']['type'], 'boolean')
                    self.assertNotIn('thinking', tool.input_schema['required'])
                    self.assertEqual(schema['properties']['queries']['maxItems'], 10)
                    arguments = {'queries':['公开检索词']}
                    if switch is not None:
                        arguments['thinking'] = switch
                    with patch('tools.web_search.httpx.AsyncClient', return_value=client):
                        result = await tool.handler(arguments)
                self.assertFalse(result.get('isError'), result)
                self.assertIs(requests[0]['parameters']['enable_thinking'], bool(switch))
                content = json.loads(result['content'][0]['text'])
                self.assertEqual(content['results'][0]['summary'], '简短摘要')
                self.assertEqual(len(content['results'][0]['sources']), 1)
                self.assertNotIn('private-reasoning', json.dumps(result))

    async def test_mcp_batches_distinct_queries_concurrently_and_keeps_results_grouped(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        started = []
        both_started = asyncio.Event()

        async def search(query, **kwargs):
            started.append(query)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return {'summary': f'摘要:{query}', 'sources': [{'url': f'https://example.org/{query}'}]}

        with patch('tools.web_search.search_web', side_effect=search):
            result = await tool.handler({'queries':['政策年份', '行业趋势']})

        self.assertFalse(result.get('isError'), result)
        self.assertCountEqual(started, ['政策年份', '行业趋势'])
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual([item['query'] for item in payload['results']], ['政策年份', '行业趋势'])
        self.assertEqual(payload['results'][0]['summary'], '摘要:政策年份')
        self.assertEqual(payload['results'][1]['sources'][0]['url'], 'https://example.org/行业趋势')

    async def test_mcp_batch_preserves_success_when_one_query_fails(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]

        async def search(query, **kwargs):
            if query == '无结果':
                raise RuntimeError('该查询没有可核验来源')
            return {'summary': '有来源', 'sources': [{'url': 'https://example.org/ok'}]}

        with patch('tools.web_search.search_web', side_effect=search):
            result = await tool.handler({'queries':['有结果', '无结果']})

        self.assertFalse(result.get('isError'), result)
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['results'][0]['summary'], '有来源')
        self.assertIn('error', payload['results'][1])

    async def test_search_budget_is_shared_across_server_recreation_within_run(self):
        run_state = {}
        queries = [f'q{index}' for index in range(14)]

        calls = []

        async def record_search(query, **kwargs):
            calls.append(query)
            return {'summary': query, 'sources': [{'url': f'https://example.org/{query}'}]}

        with patch('tools.web_search.create_sdk_mcp_server') as create, \
                patch('tools.web_search.search_web', side_effect=record_search):
            create_web_server(endpoint=NATIVE_URL, api_key='secret',
                              model='qwen', run_state=run_state)
            first_tool = create.call_args.kwargs['tools'][0]
            first = await first_tool.handler({'queries': queries[:8]})
            create_web_server(endpoint=NATIVE_URL, api_key='secret',
                              model='qwen', run_state=run_state)
            second_tool = create.call_args.kwargs['tools'][0]
            second = await second_tool.handler({'queries': queries[8:]})

        first_payload = json.loads(first['content'][0]['text'])
        second_payload = json.loads(second['content'][0]['text'])
        self.assertEqual(len(calls), 10)
        self.assertEqual([item['query'] for item in second_payload['results'][:2]], ['q8', 'q9'])
        self.assertTrue(all('error' in item for item in second_payload['results'][2:]))
        self.assertNotIn('error', first_payload['results'][0])

    async def test_concurrent_batches_cannot_exceed_run_search_budget(self):
        run_state = {}
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen',
                              run_state=run_state)
        tool = create.call_args.kwargs['tools'][0]
        calls = []

        async def search(query, **kwargs):
            calls.append(query)
            await asyncio.sleep(0)
            return {'summary': query, 'sources': [{'url': f'https://example.org/{query}'}]}

        with patch('tools.web_search.search_web', side_effect=search):
            batches = await asyncio.gather(
                tool.handler({'queries':[f'a{i}' for i in range(8)]}),
                tool.handler({'queries':[f'b{i}' for i in range(8)]}),
            )

        self.assertEqual(len(calls), 10)
        capped = sum('error' in item for result in batches
                     for item in json.loads(result['content'][0]['text'])['results'])
        self.assertEqual(capped, 6)

    async def test_mcp_batch_rejects_duplicate_or_more_than_ten_queries(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        invalid = [
            {'queries':[' same ', 'same']},
            {'queries':['q'] * 11},
            {'queries':['']},
            {'queries':['q' * 2001]},
            {'query':'legacy single query'},
        ]
        for arguments in invalid:
            with self.subTest(arguments=arguments):
                with patch('tools.web_search.search_web') as search:
                    result = await tool.handler(arguments)
                self.assertTrue(result.get('isError'))
                search.assert_not_called()

    async def test_mcp_rejects_non_boolean_thinking_and_budget_overrides(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        invalid = [{'queries':['q'],'thinking':value} for value in ('false', 0, 1, None, {}, [])]
        invalid += [{'queries':['q'],'thinking':True,'max_tokens':999999}, {'thinking':True}]
        for arguments in invalid:
            with self.subTest(arguments=arguments), patch('tools.web_search.httpx.AsyncClient') as client:
                result = await tool.handler(arguments)
                self.assertTrue(result.get('isError'))
                client.assert_not_called()

    async def test_dashscope_native_sse_returns_site_icon_index_and_summary(self):
        requests = []

        def respond(request):
            requests.append(request)
            return dashscope_sse(
                sources_frame(
                    {'title': '政策原文', 'url': 'https://example.gov.cn/policy', 'index': 3,
                     'icon': 'https://static.example.gov.cn/favicon.png', 'site_name': '教育部'},
                    {'title': '原始报道', 'url': 'https://www.example.org/article', 'index': 4,
                     'icon': 'javascript:alert(1)', 'site_name': ' 无 '},
                ),
                {'output': {'choices': [{'message': {'content': [{'text': '已找到'}]}, 'finish_reason': 'null'}]}},
                sources_frame({'title': '重复条目', 'url': 'https://example.gov.cn/policy'}),
                {'output': {'choices': [{'message': {'content': '政策原文。'}, 'finish_reason': 'stop'}]}},
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch('tools.web_search.httpx.AsyncClient', return_value=client):
            tool = attached_web_tool({}, None)
            result = await tool.handler({'queries': ['公开政策'], 'thinking': True})

        request, = requests
        self.assertEqual(str(request.url), NATIVE_URL)
        self.assertEqual(request.headers['Authorization'], 'Bearer model-secret')
        self.assertEqual(request.headers['X-DashScope-SSE'], 'enable')
        self.assertNotIn('anthropic-version', request.headers)
        body = json.loads(request.content)
        self.assertEqual(body['model'], 'qwen')
        self.assertEqual(body['input']['messages'][-1], {'role': 'user', 'content': [{'text': '公开政策'}]})
        self.assertTrue(body['parameters']['enable_search'])
        self.assertTrue(body['parameters']['enable_thinking'])
        self.assertTrue(body['parameters']['incremental_output'])
        self.assertTrue(body['parameters']['search_options']['forced_search'])
        self.assertTrue(body['parameters']['search_options']['enable_source'])
        self.assertEqual(body['parameters']['search_options']['search_strategy'], 'max')
        group, = json.loads(result['content'][0]['text'])['results']
        self.assertEqual(group['summary'], '已找到政策原文。')
        self.assertEqual(group['sources'], [
            {'ref': 'w1', 'citation': '[^w1]', 'kind': 'web', 'title': '政策原文',
             'url': 'https://example.gov.cn/policy', 'siteName': '教育部', 'index': 3,
             'icon': 'https://static.example.gov.cn/favicon.png'},
            {'ref': 'w2', 'citation': '[^w2]', 'kind': 'web', 'title': '原始报道',
             'url': 'https://www.example.org/article', 'siteName': 'example.org', 'index': 4},
        ])

    async def test_placeholder_only_results_are_reported_as_unverified_to_agent(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        for url in ('https://dashscope.aliyuncs.com/', 'https://dashscope.aliyuncs.com'):
            with self.subTest(url=url):
                client = httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: dashscope_sse(sources_frame({'title': 'Search result', 'url': url}))))
                with patch('tools.web_search.httpx.AsyncClient', return_value=client):
                    result = await tool.handler({'queries': ['公开政策原文']})
                self.assertFalse(result.get('isError'))
                payload = json.loads(result['content'][0]['text'])
                self.assertIn('不能声称已经查证', payload['results'][0]['error'])
                self.assertNotIn(url, result['content'][0]['text'])

    async def test_text_or_extra_tool_info_cannot_substitute_for_web_sources(self):
        for output in (
                {'choices': [{'message': {'content': [{'text': '原文 https://fake.test'}]}}]},
                {'search_info': {'search_results': [], 'extra_tool_info': [{'url': 'https://fake.test'}]}},
        ):
            with self.subTest(output=output):
                client = httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: dashscope_sse({'output': output})))
                with patch('tools.web_search.httpx.AsyncClient', return_value=client), self.assertRaisesRegex(RuntimeError, '来源'):
                    await search_web('query', endpoint=NATIVE_URL, api_key='secret', model='qwen')

    async def test_errors_are_sanitized_and_not_retried(self):
        for response in (
                httpx.Response(401, text='private-key'),
                httpx.Response(200, headers={'content-type': 'text/event-stream'}, text='data: private-invalid-json\n\n'),
                dashscope_sse(sources_frame({'url': 'https://example.org/source'}),
                              {'code': 'UpstreamError', 'message': 'private-upstream-error'}),
        ):
            calls = []
            def respond(request):
                calls.append(request)
                return response
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            with patch('tools.web_search.httpx.AsyncClient', return_value=client), self.assertRaises(RuntimeError) as caught:
                await search_web('query', endpoint=NATIVE_URL, api_key='secret', model='qwen')
            self.assertNotIn('private', str(caught.exception))
            self.assertEqual(len(calls), 1)

    async def test_mcp_rejects_credentials_or_endpoint_in_tool_arguments(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(endpoint=NATIVE_URL, api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        with patch('tools.web_search.httpx.AsyncClient') as client:
            result = await tool.handler({'queries': ['query'], 'base_url': 'https://attacker.test'})
        self.assertTrue(result['isError'])
        client.assert_not_called()
