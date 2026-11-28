import asyncio
import json
import unittest
from unittest.mock import patch

import httpx


def result(index, *, locator=None):
    return {
        'id': f'chunk-{index}',
        'knowledge_id': f'doc-{index}',
        'chunk_index': index,
        'knowledge_title': f'标题 {index}',
        'knowledge_filename': f'doc-{index}.pdf',
        'content': f'依据正文 {index}',
        'score': 0.9 - index / 100,
        'source_locators': locator if isinstance(locator, list) else [locator] if locator else [],
    }


def knowledge_config(*, results=1):
    return {
        'purposes': [{'ref':'policy','name':'政策','description':'政策文件'}],
        'connections': {
            'school': {'provider':'weknora','baseUrl':'https://weknora.test',
                'credentials':{'api_key':'retrieve-key'},'config':{'workspace_id':51},
                'timeoutSeconds':10,'maxResults':results},
        },
        'libraries': [{'ref':'policy-lib','purposeRef':'policy','name':'政策库',
            'connectionRef':'school','externalId':'external-kb','config':{}}],
    }


class KnowledgeAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_emits_bounded_normalized_sources_and_deduplicates_chunks(self):
        from runtime.knowledge import KnowledgeSession

        locators = [
            {'type':'pdf','page':3,'bbox':[0.1,0.2,0.5,0.6], 'quote':'引文' + '界' * 310,
             'source_id':'private-source','source_hash':'private-hash'},
            {'type':'docx','block':8,'quote':'段落'},
            {'type':'slide','slide':2,'title':'目录','quote':'幻灯片'},
            {'type':'sheet','sheet':'招生','row_start':10,'row_end':12,'quote':'表格'},
            {'type':'text','start':25,'end':48,'quote':'文本'},
            {'type':'section','section':4,'partial':True,'title':'附录','quote':'部分'},
        ]
        data = [result(index, locator=locators if index == 1 else None) for index in range(1, 22)]
        data.append(result(1, locator=locators))
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={'data':data})

        transport = httpx.MockTransport(respond)
        client_factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)
        events = []
        session = KnowledgeSession(knowledge_config(results=30), 'run-knowledge', events.append,
                                   client_factory=client_factory)
        output = await session.search('政策的适用对象？', purpose='policy', limit=30)

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path,
                         '/api/v1/knowledge-bases/external-kb/hybrid-search')
        self.assertEqual(requests[0].headers['x-tenant-id'], '51')
        self.assertEqual(requests[0].headers['x-api-key'], 'retrieve-key')
        self.assertNotIn('authorization', requests[0].headers)
        self.assertEqual(json.loads(requests[0].content)['match_count'], 30)
        hits = output['libraries'][0]['results']
        self.assertEqual(len(hits), 21)
        self.assertEqual(hits[0]['ref'], 'k1')
        self.assertEqual(hits[-1]['ref'], 'k21')
        self.assertNotIn('external-kb', json.dumps(output))
        self.assertNotIn('chunk-1', json.dumps(output))
        self.assertEqual([len(event['payload']['items']) for event in events], [20, 1])
        snapshot = events[0]['payload']['items'][0]
        self.assertEqual(snapshot['kind'], 'knowledge')
        self.assertEqual(snapshot['documentTitle'], '标题 1')
        self.assertEqual(len(snapshot['sources']), 5)
        self.assertEqual(snapshot['moreLocations'], 1)
        self.assertTrue(snapshot['sources'][0]['quoteTruncated'])
        self.assertEqual(len(snapshot['sources'][0]['quote']), 300)
        self.assertNotIn('source_id', json.dumps(snapshot))
        self.assertNotIn('source_hash', json.dumps(snapshot))
        self.assertEqual(snapshot['sources'][0]['label'], '第 3 页')
        self.assertEqual(snapshot['sources'][4]['label'], '字符 25-48')
        for private_value in ('external-kb', 'chunk-1', 'doc-1', 'private-source', 'private-hash', 'retrieve-key'):
            self.assertNotIn(private_value, json.dumps(events))

    async def test_optional_weknora_locators_and_quotes_preserve_chunk_evidence(self):
        from runtime.knowledge import KnowledgeSession

        caption = result(2)
        del caption['source_locators']
        caption.update(chunk_type='image_caption', content='截图里显示停止按钮')
        located = result(3, locator={'type': 'pdf', 'page': 4})
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'data': [caption, located]}))
        events = []
        session = KnowledgeSession(knowledge_config(results=2), 'run-guide', events.append,
                                   client_factory=lambda **kw: httpx.AsyncClient(transport=transport, **kw))
        await session.search('怎么停止生成')

        first, second = events[0]['payload']['items']
        self.assertEqual((first['excerpt'], first['sources']), ('截图里显示停止按钮', []))
        self.assertEqual((second['sources'][0]['label'], second['sources'][0]['quote']), ('第 4 页', ''))

    async def test_search_uses_all_purposes_when_omitted_and_passes_library_tags(self):
        from runtime.knowledge import KnowledgeSession

        config = knowledge_config()
        config['libraries'][0]['config']['tag_ids'] = ['tag-policy']
        requests = []
        transport = httpx.MockTransport(lambda request: (
            requests.append(request) or httpx.Response(200, json={'data': []})))
        client_factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)
        session = KnowledgeSession(config, 'run-knowledge', lambda event: None,
                                   client_factory=client_factory)

        output = await session.search('政策问题')

        self.assertEqual(len(output['libraries']), 1)
        self.assertEqual(json.loads(requests[0].content)['tag_ids'], ['tag-policy'])

    async def test_appended_context_chunks_do_not_exceed_the_requested_library_limit(self):
        from runtime.knowledge import KnowledgeSession

        data = [result(index) for index in (1, 1, 2, 3, 4)]
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'data': data}))
        events = []
        session = KnowledgeSession(knowledge_config(results=3), 'guide', events.append,
                                   client_factory=lambda **kw: httpx.AsyncClient(transport=transport, **kw))
        hits = (await session.search('操作说明', limit=2))['libraries'][0]['results']
        self.assertEqual([hit['chunkIndex'] for hit in hits], [1, 2])
        self.assertEqual([x['ref'] for x in events[0]['payload']['items']], ['k1', 'k2'])

    async def test_inline_screenshot_keeps_its_caption_across_search_quote_and_read(self):
        from runtime.knowledge import KnowledgeSession

        text = '操作步骤。![图 9 停止生成](resource://internal-handle) 随后出现已停止。'
        row = result(1, locator={'type': 'docx', 'block': 9, 'quote': text})
        row['content'] = '文' * 285 + text
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={
            'data': [row] if req.method == 'POST' else {'content': row['content']}}))
        events = []
        session = KnowledgeSession(knowledge_config(), 'manual', events.append,
                                   client_factory=lambda **kw: httpx.AsyncClient(transport=transport, **kw))
        hits = (await session.search('停止生成'))['libraries'][0]['results']
        full = await session.read(hits[0]['ref'])
        rendered = '操作步骤。图 9 停止生成 随后出现已停止。'
        self.assertEqual(full['content'], '文' * 285 + rendered)
        self.assertEqual(hits[0]['sources'][0]['quote'], rendered)
        self.assertEqual(events[0]['payload']['items'][0]['excerpt'], full['content'][:300])

    async def test_retry_after_second_library_fails_preserves_both_public_references(self):
        from runtime.knowledge import KnowledgeSession

        config = knowledge_config()
        config['libraries'].append({**config['libraries'][0], 'externalId': 'manual', 'name': '手册库'})
        unavailable = True
        def respond(request):
            if '/manual/' in request.url.path and unavailable:
                return httpx.Response(503)
            return httpx.Response(200, json={'data': [result(1)]})
        events = []
        session = KnowledgeSession(config, 'school', events.append, client_factory=lambda **kw:
                                   httpx.AsyncClient(transport=httpx.MockTransport(respond), **kw))
        with self.assertRaises(httpx.HTTPStatusError):
            await session.search('怎么操作')
        unavailable = False
        output = await session.search('怎么操作')

        refs = [lib['results'][0]['ref'] for lib in output['libraries']]
        self.assertEqual(refs, ['k1', 'k2'])
        self.assertEqual([item['ref'] for event in events for item in event['payload']['items']], refs)

    def test_search_schema_only_offers_purposes_available_to_this_run(self):
        from runtime.knowledge import provide_tool
        from runtime.tool_registry import TOOL_CATALOG
        definition = TOOL_CATALOG.resolve('knowledge')
        config = knowledge_config()
        config['purposes'].append({'ref': 'manual', 'name': '使用指引', 'description': '操作手册'})
        context = {'run_id': 'school-run', 'source_sink': lambda _: None, 'knowledge': config}
        with patch('runtime.knowledge.create_sdk_mcp_server', side_effect=lambda name, **kw: kw['tools']):
            single = provide_tool(definition, context)[1][0].input_schema
            config['libraries'].append({**config['libraries'][0], 'purposeRef': 'manual'})
            multiple = provide_tool(definition, context)[1][0].input_schema
        self.assertNotIn('purpose', single['properties'])
        self.assertEqual(set(multiple['properties']['purpose']['enum']), {'manual', 'policy'})

    def test_partial_source_has_no_display_label_and_preserves_typed_fields(self):
        from runtime.knowledge import _normalize_locator

        source = _normalize_locator({'type':'audio','section':4,'startMs':100,'endMs':220,
                                     'partial':True,'quote':'原文'})

        self.assertEqual(source['label'], '')
        self.assertEqual(source['section'], 4)
        self.assertEqual(source['startMs'], 100)
        self.assertEqual(source['endMs'], 220)

    def test_knowledge_is_registered_as_a_trusted_tool_provider(self):
        from runtime.tool_registry import PROVIDERS, TOOL_CATALOG

        definition = TOOL_CATALOG.resolve('knowledge')

        self.assertEqual([item.ref for item in definition.operations],
                         ['knowledge_search', 'knowledge_read'])
        self.assertIsNotNone(PROVIDERS['knowledge'].create)

    async def test_read_uses_the_run_reference_and_returns_the_full_chunk(self):
        from runtime.knowledge import KnowledgeSession

        def respond(request):
            if request.method == 'POST':
                return httpx.Response(200, json={'data':[result(1)]})
            self.assertEqual(request.url.path, '/api/v1/chunks/by-id/chunk-1')
            self.assertEqual(request.headers['x-api-key'], 'retrieve-key')
            self.assertNotIn('authorization', request.headers)
            return httpx.Response(200, json={'success':True,
                'data':{'id':'chunk-1','content':'分块完整正文','knowledge_id':'doc-1'}})

        transport = httpx.MockTransport(respond)
        client_factory = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)
        events = []
        session = KnowledgeSession(knowledge_config(), 'run-read', events.append, client_factory=client_factory)
        for query in ('政策问题', '这条政策适用于谁'):
            output = await session.search(query, purpose='policy')
            self.assertEqual(output['libraries'][0]['results'][0]['ref'], 'k1')
        self.assertEqual(len(events), 1)
        content = await session.read('k1')
        self.assertEqual(content, {'ref':'k1','libraryName':'政策库','documentTitle':'标题 1',
                                   'content':'分块完整正文'})
        next_run = KnowledgeSession(knowledge_config(), 'next-run', events.append, client_factory=client_factory)
        with self.assertRaises(KeyError):
            await next_run.read('k1')

    async def test_agent_event_broadcasts_and_replays_public_snapshot(self):
        from runtime.run_store import RunStore
        import server

        snapshot = {'ref':'k1','kind':'knowledge','libraryName':'政策库','documentTitle':'政策.pdf',
                    'excerpt':'引用原文','excerptTruncated':False,'sources':[],'moreLocations':0}
        subscriber = asyncio.Queue()
        with (
            RunStore(':memory:') as store,
            patch.object(server, 'RUN_STORE', store),
            patch.dict(server.internal_subscribers, {'run-knowledge': {subscriber}}),
        ):
            store.create_run('run-knowledge', status='running', tenant_id='school')
            await server._handle_agent_event('run-knowledge', {'type':'knowledge.sources','payload':{'items':[snapshot]}})
            event = subscriber.get_nowait()
            self.assertEqual(event['type'], 'knowledge.sources')
            self.assertEqual(event['payload']['items'], [snapshot])
            self.assertEqual(store.events_after('run-knowledge'), [event])
