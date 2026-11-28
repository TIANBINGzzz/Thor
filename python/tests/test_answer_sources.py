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
WEB = {'ref': 'w1', 'kind': 'web', 'title': '公告', 'url': 'https://example.org/news'}


def sources(kind, *items):
    return {'type': kind + '.sources', 'payload': {'items': list(items)}}


class AnswerSourcesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = self.enterContext(RunStore(':memory:'))
        self.enterContext(patch.object(server, 'RUN_STORE', self.store))
        self.enterContext(patch.object(server, 'pending_terminals', {}))

    async def complete(self, run_id):
        await server._handle_agent_event(run_id, {'type': 'result', 'ok': True, 'outputTokens': 7})
        await server._finish_run(run_id, server.pending_terminals.pop(run_id))
        sequence = self.store.get_run(run_id)['lastSequence']
        return self.store.events_after(run_id, sequence - 1)[0]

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
        self.assertEqual([event['type'] for event in events], [
            'web.sources', 'knowledge.sources', 'message.delta', 'run.completed'])
        self.assertEqual(events[0]['payload']['items'], [WEB])
        self.assertEqual(events[-1]['payload']['retrieverResources'], {
            'version': 1, 'items': [{**KNOWLEDGE, 'kind': 'knowledge'}, WEB]})
