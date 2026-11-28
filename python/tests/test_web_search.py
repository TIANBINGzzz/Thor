import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from runtime.claude_sdk import SDKToolScope
from runtime.tool_catalog import TOOL_CATALOG
from tools.web_search import search_web, create_web_server, provide_tool


def attached_web_tool(run_state, source_sink):
    settings = {'baseUrl': 'https://example.maas.aliyuncs.com/apps/anthropic', 'apiKey': 'model-secret'}
    with patch('tools.web_search.deployment_section', return_value=settings), \
            patch('tools.web_search.create_sdk_mcp_server', side_effect=lambda name, **kw: kw['tools'][0]):
        _, tool = provide_tool(TOOL_CATALOG.resolve('web'), {
            'model': 'qwen', 'source_sink': source_sink, 'operation_services': SimpleNamespace(run_state=run_state)})
    return tool


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_and_public_event_agree_on_verified_source_before_tool_returns(self):
        events = []
        tool = attached_web_tool({}, events.append)
        response = {'content': [
            {'type': 'server_tool_use', 'id': 's1', 'name': 'web_search'},
            {'type': 'web_search_tool_result', 'tool_use_id': 'other', 'content': [
                {'type': 'web_search_result', 'url': 'https://unverified.test'}]},
            {'type': 'web_search_tool_result', 'tool_use_id': 's1', 'content': [
                {'type': 'web_search_result', 'url': 'file:///not-a-web-source'},
                {'type': 'web_search_result', 'url': 'https://user:private@example.org/a'},
                {'type': 'web_search_result', 'url': 'https://example.org:broken/port'},
                {'type': 'web_search_result', 'url': 'https://example.org/a\nb'},
                {'type': 'web_search_result', 'url': 'https://example.org/policy', 'title': '政策原文',
                 'page_age': '2026-09-22', 'encrypted_content': 'upstream-only'}]},
            {'type': 'text', 'text': '搜索摘要，含未核验链接 https://summary-link.test'},
        ]}
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)))
        with patch('tools.web_search.httpx.AsyncClient', return_value=client):
            result = await tool.handler({'queries': ['本轮检索词']})

        expected = {'ref': 'w1', 'kind': 'web', 'title': '政策原文', 'url': 'https://example.org/policy',
                    'pageAge': '2026-09-22'}
        self.assertEqual(events, [{'type': 'web.sources', 'payload': {'items': [expected]}}])
        group = json.loads(result['content'][0]['text'])['results'][0]
        self.assertEqual(group['sources'], [{**expected, 'citation': '[^w1]'}])
        self.assertEqual(group['query'], '本轮检索词')
        self.assertIn('搜索摘要', group['summary'])

    async def test_concurrent_calls_and_later_server_reuse_first_snapshot_of_same_url(self):
        run_state, events = {}, []
        first = attached_web_tool(run_state, events.append)
        second = attached_web_tool(run_state, events.append)
        async def search(query, **kwargs):
            await asyncio.sleep(0)
            return {'summary': '摘要', 'sources': [{'title': query, 'url': 'https://example.org/shared'}]}

        with patch('tools.web_search.search_web', side_effect=search):
            results = await asyncio.gather(first.handler({'queries': ['甲', '乙']}), second.handler({'queries': ['丙']}))
            results.append(await attached_web_tool(run_state, events.append).handler({'queries': ['丁']}))
        self.assertEqual(len(events), 1)
        snapshots = events[0]['payload']['items']
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]['ref'], 'w1')
        self.assertNotIn('pageAge', snapshots[0])
        for result in results:
            for group in json.loads(result['content'][0]['text'])['results']:
                self.assertEqual(group['sources'], [{**snapshots[0], 'citation': '[^w1]'}])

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
                    return httpx.Response(200, json={'content': [
                        {'type':'server_tool_use','id':'search-1','name':'web_search'},
                        {'type':'web_search_tool_result','tool_use_id':'search-1','content':[
                            {'type':'web_search_result','title':'公开来源','url':'https://example.org/source'}]},
                        {'type':'thinking','thinking':'private-reasoning'},
                        {'type':'text','text':'简短摘要'},
                    ]})
                client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                with patch('tools.web_search.create_sdk_mcp_server') as create:
                    create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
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
                self.assertEqual(requests[0]['thinking'], {'type':'enabled' if switch else 'disabled'})
                content = json.loads(result['content'][0]['text'])
                self.assertEqual(content['results'][0]['summary'], '简短摘要')
                self.assertEqual(len(content['results'][0]['sources']), 1)
                self.assertNotIn('private-reasoning', json.dumps(result))

    async def test_mcp_batches_distinct_queries_concurrently_and_keeps_results_grouped(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        started = []
        both_started = asyncio.Event()

        async def search(query, **kwargs):
            started.append(query)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return {'summary': f'摘要:{query}', 'sources': [{'url': f'https://example.org/{query}'}],
                    'searchRequests': 1}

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
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]

        async def search(query, **kwargs):
            if query == '无结果':
                raise RuntimeError('该查询没有可核验来源')
            return {'summary': '有来源', 'sources': [{'url': 'https://example.org/ok'}], 'searchRequests': 1}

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
            return {'summary': query, 'sources': [{'url': f'https://example.org/{query}'}],
                    'searchRequests': 1}

        with patch('tools.web_search.create_sdk_mcp_server') as create, \
                patch('tools.web_search.search_web', side_effect=record_search):
            create_web_server(base_url='https://provider.test', api_key='secret',
                              model='qwen', run_state=run_state)
            first_tool = create.call_args.kwargs['tools'][0]
            first = await first_tool.handler({'queries': queries[:8]})
            create_web_server(base_url='https://provider.test', api_key='secret',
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
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen',
                              run_state=run_state)
        tool = create.call_args.kwargs['tools'][0]
        calls = []

        async def search(query, **kwargs):
            calls.append(query)
            await asyncio.sleep(0)
            return {'summary': query, 'sources': [{'url': f'https://example.org/{query}'}],
                    'searchRequests': 1}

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
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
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
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        invalid = [{'queries':['q'],'thinking':value} for value in ('false', 0, 1, None, {}, [])]
        invalid += [{'queries':['q'],'thinking':True,'max_tokens':999999}, {'thinking':True}]
        for arguments in invalid:
            with self.subTest(arguments=arguments), patch('tools.web_search.httpx.AsyncClient') as client:
                result = await tool.handler(arguments)
                self.assertTrue(result.get('isError'))
                client.assert_not_called()

    async def test_native_search_uses_client_marker_and_only_returns_verified_sources(self):
        requests = []
        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={'content': [
                {'type': 'server_tool_use', 'id': 'search-1', 'name': 'web_search'},
                {'type': 'web_search_tool_result', 'tool_use_id': 'search-1', 'content': [
                    {'type': 'web_search_result', 'title': '官方文档', 'url': 'https://help.aliyun.com/zh/model-studio/web-search',
                     'encrypted_content': 'omit-this'},
                    {'type': 'web_search_result', 'title': '重复', 'url': 'https://help.aliyun.com/zh/model-studio/web-search'}]},
                {'type': 'thinking', 'thinking': 'private-reasoning'},
                {'type': 'text', 'text': '服务支持联网搜索。'},
            ], 'usage': {'server_tool_use': {'web_search_requests': 1}}})
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch('tools.web_search.httpx.AsyncClient', return_value=client):
            result = await search_web('百炼联网搜索', base_url='https://provider.test/apps/anthropic',
                                      api_key='model-secret', model='deepseek-v4.1-flash')
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.url.path, '/apps/anthropic/v1/messages')
        self.assertEqual(request.headers['Authorization'], 'Bearer model-secret')
        body = json.loads(request.content)
        self.assertEqual(body['model'], 'deepseek-v4.1-flash')
        self.assertEqual(body['system'][0]['text'], 'x-anthropic-billing-header: cc_entrypoint=cli;')
        self.assertEqual(body['tools'][0]['name'], 'web_search')
        self.assertEqual(body['tools'][0]['max_uses'], 1)
        self.assertEqual(body['thinking'], {'type': 'disabled'})
        self.assertEqual(result['searchRequests'], 1)
        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(result['summary'], '服务支持联网搜索。')
        for private in ('omit-this', 'private-reasoning', 'model-secret'):
            self.assertNotIn(private, json.dumps(result))

    async def test_placeholder_only_results_are_reported_as_unverified_to_agent(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        for url in ('https://dashscope.aliyuncs.com/', 'https://dashscope.aliyuncs.com'):
            with self.subTest(url=url):
                client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
                    'content': [
                        {'type': 'server_tool_use', 'id': 'search-1', 'name': 'web_search'},
                        {'type': 'web_search_tool_result', 'tool_use_id': 'search-1', 'content': [
                            {'type': 'web_search_result', 'title': 'Search result', 'url': url}]},
                        {'type': 'text', 'text': '没有找到可靠来源。'},
                    ]})))
                with patch('tools.web_search.httpx.AsyncClient', return_value=client):
                    result = await tool.handler({'queries': ['公开政策原文']})
                self.assertFalse(result.get('isError'))
                payload = json.loads(result['content'][0]['text'])
                self.assertIn('不能声称已经查证', payload['results'][0]['error'])
                self.assertNotIn(url, result['content'][0]['text'])

    async def test_mixed_results_keep_real_sources_and_available_page_dates(self):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'content': [
                {'type': 'server_tool_use', 'id': 'search-1', 'name': 'web_search'},
                {'type': 'web_search_tool_result', 'tool_use_id': 'search-1', 'content': [
                    {'type': 'web_search_result', 'title': 'Search result', 'url': 'https://dashscope.aliyuncs.com/'},
                    {'type': 'web_search_result', 'title': '政策原文', 'url': 'https://example.gov.cn/policy',
                     'page_age': '2025-09-22', 'encrypted_content': 'private-content'},
                    {'type': 'web_search_result', 'title': 'Search result', 'url': 'https://example.org/article',
                     'page_age': None},
                ]},
            ]})))
        with patch('tools.web_search.httpx.AsyncClient', return_value=client):
            result = await search_web('公开政策', base_url='https://provider.test', api_key='secret', model='qwen')
        self.assertEqual(result['sources'], [
            {'title': '政策原文', 'url': 'https://example.gov.cn/policy', 'page_age': '2025-09-22'},
            {'title': 'Search result', 'url': 'https://example.org/article'},
        ])

    async def test_plain_text_or_unmatched_sources_are_not_successful_searches(self):
        for content in ([{'type': 'text', 'text': '<tool_call>web_search</tool_call>'}],
                        [{'type': 'web_search_tool_result', 'tool_use_id': 'unknown', 'content': [
                            {'type': 'web_search_result', 'url': 'https://fake.test'}]}]):
            with self.subTest(content=content):
                client = httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, json={'content': content})))
                with patch('tools.web_search.httpx.AsyncClient', return_value=client), self.assertRaisesRegex(RuntimeError, '来源'):
                    await search_web('query', base_url='https://provider.test', api_key='secret', model='qwen')

    async def test_errors_are_sanitized_and_not_retried(self):
        for response in (httpx.Response(401, text='private-key'), httpx.Response(200, text='private-invalid-json')):
            calls = []
            def respond(request):
                calls.append(request)
                return response
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            with patch('tools.web_search.httpx.AsyncClient', return_value=client), self.assertRaises(RuntimeError) as caught:
                await search_web('query', base_url='https://provider.test', api_key='secret', model='qwen')
            self.assertNotIn('private', str(caught.exception))
            self.assertEqual(len(calls), 1)

    async def test_mcp_rejects_credentials_or_endpoint_in_tool_arguments(self):
        with patch('tools.web_search.create_sdk_mcp_server') as create:
            create_web_server(base_url='https://provider.test', api_key='secret', model='qwen')
        tool = create.call_args.kwargs['tools'][0]
        with patch('tools.web_search.httpx.AsyncClient') as client:
            result = await tool.handler({'queries': ['query'], 'base_url': 'https://attacker.test'})
        self.assertTrue(result['isError'])
        client.assert_not_called()
