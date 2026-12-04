import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from runtime.run_schema import upgrade_run_database
from runtime.run_store import RunStore


SOURCE_EVENT = {'type': 'knowledge.sources', 'payload': {'items': [{
    'ref': 'k1', 'libraryName': '政策库', 'documentTitle': '政策.pdf', 'excerpt': '引用原文',
    'excerptTruncated': False, 'sources': [], 'moreLocations': 0,
}]}}


class KnowledgeRunStoreTests(unittest.TestCase):
    def test_upgrading_existing_database_drops_private_table_and_preserves_replay(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'runs.sqlite3'
            upgrade_run_database(path)
            with RunStore(path) as store:
                store.create_run('knowledge-run', status='running')
                source = store.append_event('knowledge-run', SOURCE_EVENT)
                store.update_status('knowledge-run', 'succeeded')
                completed = store.append_event('knowledge-run', {'type': 'run.completed'})
                store._connection.execute("""
                    CREATE TABLE IF NOT EXISTS run_knowledge_sources AS
                    SELECT run_id, 'k1' AS ref, 'private-chunk' AS chunk_id FROM runs
                """)
                store._connection.execute('PRAGMA user_version = 0')
            upgrade_run_database(path)
            with RunStore(path) as reopened:
                table = reopened._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='run_knowledge_sources'"
                ).fetchone()
                self.assertIsNone(table)
                self.assertEqual(reopened.get_run('knowledge-run')['status'], 'succeeded')
                self.assertEqual(reopened.events_after('knowledge-run'), [source, completed])

    def test_24h_retention_clears_terminal_replay_and_keeps_active_replay(self):
        start = 3_000_000_000
        with RunStore(':memory:') as store:
            with patch('runtime.run_store._now_ms', return_value=start):
                store.create_run('knowledge-run', status='running')
                source = store.append_event('knowledge-run', SOURCE_EVENT)
                completed, = store.finish_run('knowledge-run', {'type': 'run.completed', 'payload': {}})
                store.create_run('active-run', status='running')
                active_source = store.append_event('active-run', SOURCE_EVENT)

            store.cleanup_expired(now_ms=start + 86_400_000 - 1)
            self.assertEqual(store.events_after('knowledge-run'), [source, completed])
            store.cleanup_expired(now_ms=start + 86_400_000)
            self.assertEqual(store.events_after('knowledge-run'), [])
            self.assertEqual(store.get_run('knowledge-run')['status'], 'succeeded')
            self.assertEqual(store.events_after('active-run'), [active_source])
