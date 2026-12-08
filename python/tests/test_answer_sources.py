import asyncio
import unittest
from unittest.mock import patch

import server
from runtime.run_store import RunStore
from runtime.session_actor import SessionActor
from tests.test_session_actor import FakeClientWorker


KNOWLEDGE = {
    'ref': 'k1', 'libraryName': '手册', 'documentTitle': '操作说明', 'excerpt': '操作步骤',
    'excerptTruncated': False, 'sources': [], 'moreLocations': 0,
}
WEB = {'ref': 'w1', 'kind': 'web', 'title': '公告', 'url': 'https://example.org/news',
       'siteName': '示例新闻', 'icon': 'https://example.org/favicon.svg', 'index': 2, 'pageAge': '2026-12-01'}


def sources(kind, *items):
    return {'type': kind + '.sources', 'payload': {'items': list(items)}}


class AnswerSourcesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = self.enterContext(RunStore(':memory:'))
        self.enterContext(patch.object(server, 'RUN_STORE', self.store))
        self.enterContext(patch.object(server, 'pending_terminals', {}))
        self.enterContext(patch.object(server, 'citation_streams', {}))

    async def complete(self, run_id):
        await server._handle_agent_event(run_id, {'type': 'result', 'ok': True, 'outputTokens': 7})
        await server._finish_run(run_id, server.pending_terminals.pop(run_id))
        sequence = self.store.get_run(run_id)['lastSequence']
        return self.store.events_after(run_id, sequence - 1)[0]

    async def test_live_and_replayed_citations_follow_punctuation_across_deltas(self):
        run_id = 'citation-position'
        self.store.create_run(run_id, status='running')
        await server._handle_agent_event(run_id, sources('knowledge', KNOWLEDGE))
        await server._handle_agent_event(run_id, sources('web', WEB))
        subscriber = asyncio.Queue()
        with patch.dict(server.internal_subscribers, {run_id: {subscriber}}):
            for chunk in ('他说：“查到公告[', '^k1][^w', '1]', '。', '”', '下一句。[^w1] ',
                          '未知[^k9]。末尾[^k1]'):
                await server._handle_agent_event(run_id, {'type': 'text', 'text': chunk})
            live = ''.join(subscriber.get_nowait()['payload']['textDelta'] for _ in range(subscriber.qsize()))
            self.assertTrue(live.startswith('他说：“查到公告。”[^k1][^w1]下一句。'))
            terminal = await self.complete(run_id)
        replay = ''.join(e['payload']['textDelta'] for e in self.store.events_after(run_id, event_types=('message.delta',)))
        tail = [subscriber.get_nowait() for _ in range(subscriber.qsize())]
        self.assertEqual(live + ''.join(e['payload']['textDelta'] for e in tail[:-1]), replay)
        self.assertEqual(replay, '他说：“查到公告。”[^k1][^w1]下一句。[^w1] 未知[^k9]。末尾[^k1]')
        self.assertEqual(tail[-1], terminal)
        self.assertEqual([i['ref'] for i in terminal['payload']['retrieverResources']['items']], ['k1', 'w1'])

    async def test_only_prose_citations_move_even_when_markdown_is_split_between_deltas(self):
        run_id = 'markdown-position'
        self.store.create_run(run_id, status='running')
        await server._handle_agent_event(run_id, sources('knowledge', KNOWLEDGE))
        examples = ('```text\n示例[^k1]。\n\n仍是代码[^k1]。\n```\n\n'
                    '    缩进代码[^k1]。\n\n'
                    '行内 `代码[^k1]。`，跨行 ``代码\n[^k1]。``，转义 \\[^k1]。\n'
                    '内联 <code>[^k1]。</code>，显式链接 [^k1](https://example.org)。\n'
                    '[链接](https://example.org/[^k1].html) 和 ![图[^k1]。](a.png)。\n\n'
                    '[^k1]: https://example.org/ref\n\n')
        body = '| 代码 | 正文 |\n| --- | --- |\n| `[^k1]。` | **结论**[^k1]；其余 |\n'
        for char in examples + body:
            await server._handle_agent_event(run_id, {'type': 'text', 'text': char})
        await self.complete(run_id)
        replay = self.store.events_after(run_id, event_types=('message.delta',))
        self.assertEqual(''.join(e['payload']['textDelta'] for e in replay),
                         examples + body.replace('**结论**[^k1]；', '**结论**；[^k1]'))

    async def test_indented_code_in_quote_and_markdown_after_citation_keep_their_meaning(self):
        run_id = 'quote-and-links'
        self.store.create_run(run_id, status='running')
        await server._handle_agent_event(run_id, sources('knowledge', KNOWLEDGE))
        for chunk in ('>     示例[^k1]。下一行\n\n', '正文[^k1]。[', '说明](guide.md)\n\n',
                      '[指南][^k1]。\n\n', '[^k1]: https://example.org/guide\n'):
            await server._handle_agent_event(run_id, {'type': 'text', 'text': chunk})
        terminal = await self.complete(run_id)
        deltas = self.store.events_after(run_id, event_types=('message.delta',))
        self.assertEqual(''.join(e['payload']['textDelta'] for e in deltas),
                         '>     示例[^k1]。下一行\n\n正文。[^k1] [说明](guide.md)\n\n'
                         '[指南][^k1]。\n\n[^k1]: https://example.org/guide\n')
        self.assertEqual([i['ref'] for i in terminal['payload']['retrieverResources']['items']], ['k1'])

    async def test_completed_snapshot_uses_prose_order_and_latest_candidates_across_replay_pages(self):
        run_id = 'streamed-answer'
        self.store.create_run(run_id, status='running')
        second = {**KNOWLEDGE, 'ref': 'k2'}
        await server._handle_agent_event(run_id, sources('knowledge', KNOWLEDGE, second))
        for _ in range(503):
            self.store.append_event(run_id, {'type': 'message.delta', 'payload': {'textDelta': '文'}})
        await server._handle_agent_event(run_id, {'type': 'text', 'text': '\n\n## 公告 [^w'})
        latest = {**KNOWLEDGE, 'documentTitle': '补全后的操作说明'}
        await server._handle_agent_event(run_id, sources('web', WEB))
        await server._handle_agent_event(run_id, sources('knowledge', latest))
        for text in ('1]\n\n- 条款 **正文**[^k', '2][^w1]\n\n',
                     '| 条目 | 依据 |\n| --- | --- |\n| 步骤 | [^k1] |\n\n', '无对应来源 [^w9]'):
            await server._handle_agent_event(run_id, {'type': 'text', 'text': text})

        subscriber = asyncio.Queue()
        with patch.dict(server.internal_subscribers, {run_id: {subscriber}}):
            replayed = await self.complete(run_id)
        self.assertEqual(replayed, subscriber.get_nowait())
        self.assertEqual(replayed['payload'].get('retrieverResources'), {
            'version': 1, 'items': [WEB, {**second, 'kind': 'knowledge'}, {**latest, 'kind': 'knowledge'}],
        })
        self.assertEqual(replayed['payload']['outputTokens'], 7)

    async def test_only_unescaped_prose_counts_including_across_split_markdown_delimiters(self):
        run_id = 'examples'
        self.store.create_run(run_id, status='running')
        await server._handle_agent_event(run_id, sources('knowledge', KNOWLEDGE))
        await server._handle_agent_event(run_id, {'type': 'thinking', 'text': '[^k1]'})
        for text in ('```py\n[^k', '1]\n``', '`\n\n~~~\n[^k1]\n~~~\n\n',
                     '    代码 [^k1]\n\n', '行内 `` ` [^k', '1] ``，转义 \\', '[^k1]。\n\n',
                     '[链接](https://example.org/[^k1] "提示 [^k1]") ![图 [^k1]](photo.png)\n\n',
                     '内联示例 <code>[^k1]</code> 和 <script>[^k1]</script>。\n\n',
                     '自动链接 <https://example.org/[^k1]>\n\n',
                     '<!-- [^k1] -->\n\n', '[ref]: https://example.org/[^k1]\n'):
            await server._handle_agent_event(run_id, {'type': 'text', 'text': text})

        self.assertEqual((await self.complete(run_id))['payload'].get('retrieverResources'),
                         {'version': 1, 'items': []})

    async def test_unregistered_ref_cannot_resolve_from_another_run(self):
        self.store.create_run('other', status='running')
        await server._handle_agent_event('other', sources('knowledge', KNOWLEDGE))
        self.store.create_run('no-retrieval', status='running')
        await server._handle_agent_event('no-retrieval', {'type': 'text', 'text': '[^k1]'})
        self.assertEqual((await self.complete('no-retrieval'))['payload'].get('retrieverResources'),
                         {'version': 1, 'items': []})

    async def test_failed_and_cancelled_runs_omit_success_snapshot(self):
        for status in ('failed', 'cancelled'):
            self.store.create_run(status, status='running')
            await server._handle_agent_event(status, sources('knowledge', KNOWLEDGE))
            await server._handle_agent_event(status, {'type': 'text', 'text': '未完成的内容 [^k1]'})
            await server._finish_run(status, {'type': 'run.' + status, 'runId': status, 'payload': {}})
            deltas = self.store.events_after(status, event_types=('message.delta',))
            self.assertEqual(''.join(e['payload']['textDelta'] for e in deltas), '未完成的内容 [^k1]')
            self.assertNotIn('retrieverResources', self.store.events_after(status)[-1]['payload'])

    async def test_client_worker_forwards_both_candidate_types_to_live_subscriber_and_replay(self):
        run_id = 'client-answer'
        self.store.create_run(run_id, status='running')
        worker = FakeClientWorker([lambda _: [
            sources('web', WEB), sources('knowledge', KNOWLEDGE),
            {'type': 'text', 'text': '两类依据 [^k1][^w1]'}, {'type': 'client_run_completed', 'run_id': run_id},
        ]], worker_id=1)
        actor = SessionActor('session', {}, worker_factory=lambda **_: worker,
                             on_public_event=server._handle_client_public_event)
        subscriber = asyncio.Queue()
        try:
            with patch.dict(server.internal_subscribers, {run_id: {subscriber}}):
                outcome = await actor.submit(run_id, {})
                self.assertEqual(outcome['status'], 'succeeded')
                await server._finish_run(run_id, {'type': 'run.completed', 'runId': run_id, 'payload': {}})
        finally:
            await actor.close()
        events = self.store.events_after(run_id)
        self.assertEqual([subscriber.get_nowait() for _ in range(subscriber.qsize())], events)
        self.assertEqual([event['type'] for event in events[:2]], ['web.sources', 'knowledge.sources'])
        self.assertTrue(all(event['type'] == 'message.delta' for event in events[2:-1]))
        self.assertEqual(''.join(event['payload']['textDelta'] for event in events[2:-1]), '两类依据 [^k1][^w1]')
        self.assertEqual(events[-1]['type'], 'run.completed')
        self.assertEqual(events[0]['payload']['items'], [WEB])
        self.assertEqual(events[-1]['payload']['retrieverResources'], {
            'version': 1, 'items': [{**KNOWLEDGE, 'kind': 'knowledge'}, WEB]})
