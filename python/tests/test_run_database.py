"""SQLite RunStore 只在显式升级时创建或变更数据库。"""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from runtime.run_store import RunStore


class RunDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'runs.sqlite3'

    def create_legacy(self):
        # 早期 Run 缺少恢复字段和事件游标；真实序号可能不连续。
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''
                CREATE TABLE runs (run_id TEXT PRIMARY KEY, status TEXT NOT NULL, tenant_id TEXT,
                    user_id TEXT, business_session_id TEXT, capability_ref TEXT, turn_id TEXT,
                    error TEXT, metadata_json TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
                CREATE TABLE run_events (run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL, event_id TEXT NOT NULL, occurred_at INTEGER NOT NULL,
                    event_json TEXT NOT NULL, PRIMARY KEY (run_id, sequence), UNIQUE (run_id, event_id));
                CREATE TABLE session_workspaces (tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    session_kind TEXT NOT NULL CHECK (session_kind IN ('session', 'run')), session_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
                    PRIMARY KEY (tenant_id, user_id, session_kind, session_id));
                INSERT INTO runs VALUES ('old', 'running', 'tenant', 'user', 's', 'conversation', 'turn',
                                         NULL, '{"messageId":"m"}', 10, 20);
                INSERT INTO run_events VALUES ('old', 3, 'first', 12, '{"type":"run.started"}'),
                                              ('old', 9, 'ninth', 18, '{"type":"run.progress"}');
                INSERT INTO session_workspaces VALUES ('tenant', 'user', 'session', 's', 'stored-workspace', 7);
            ''')

    def test_startup_refuses_missing_empty_legacy_and_future_without_writing(self):
        missing = self.path.parent / 'missing' / 'runs.db'
        with self.assertRaisesRegex(RuntimeError, 'upgrade'):
            with RunStore(missing):
                pass
        self.assertFalse(missing.parent.exists())
        self.path.touch()
        with self.assertRaisesRegex(RuntimeError, 'upgrade'):
            with RunStore(self.path):
                pass
        self.assertEqual(self.path.read_bytes(), b'')
        self.create_legacy()
        for version, reason in ((0, 'upgrade'), (41, '41')):
            with self.subTest(version=version):
                with closing(sqlite3.connect(self.path)) as db:
                    db.execute(f'PRAGMA user_version = {version}')
                before = self.path.read_bytes()
                with self.assertRaisesRegex(RuntimeError, reason):
                    with RunStore(self.path):
                        pass
                self.assertEqual(self.path.read_bytes(), before)

    def test_check_and_repeated_upgrade_keep_schema_and_data_intact(self):
        from runtime.run_schema import check_run_database, upgrade_run_database
        missing = self.path.parent / 'missing' / 'runs.db'
        with self.assertRaisesRegex(RuntimeError, 'upgrade'):
            check_run_database(missing)
        self.assertFalse(missing.parent.exists())
        self.assertEqual(upgrade_run_database(missing), 1)
        with RunStore(missing) as store:
            store.create_run('new')
            store.append_event('new', {'type': 'run.started', 'eventId': 'first'})
        before = missing.read_bytes()
        self.assertEqual(check_run_database(missing), 1)
        self.assertEqual(upgrade_run_database(missing), 1)
        self.assertEqual(missing.read_bytes(), before)

    def test_upgrade_status_is_read_only_for_missing_legacy_current_and_future(self):
        from runtime.run_schema import run_upgrade_required, upgrade_run_database

        self.assertTrue(run_upgrade_required(self.path))
        self.assertFalse(self.path.exists())
        self.create_legacy()
        before = self.path.read_bytes()
        self.assertTrue(run_upgrade_required(self.path))
        self.assertEqual(self.path.read_bytes(), before)

        self.assertEqual(upgrade_run_database(self.path), 1)
        self.assertFalse(run_upgrade_required(self.path))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA user_version = 41')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'unsupported RunStore SQLite version 41'):
            run_upgrade_required(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_upgrade_preserves_legacy_run_events_and_workspace(self):
        from runtime.run_schema import check_run_database, upgrade_run_database
        self.create_legacy()
        self.assertEqual(upgrade_run_database(self.path), 1)
        self.assertEqual(check_run_database(self.path), 1)
        with RunStore(self.path) as store:
            run = store.get_run('old')
            self.assertEqual((run['status'], run['lastSequence'], run['updatedAt'], run['metadata']),
                             ('running', 9, 20, {'messageId': 'm'}))
            self.assertEqual([(e['sequence'], e['eventId']) for e in store.events_after('old')],
                             [(3, 'first'), (9, 'ninth')])
            self.assertEqual(store.find_workspace('tenant', 'user', 'session', 's'), 'stored-workspace')
            self.assertEqual(store.append_event('old', {'type': 'run.progress'})['sequence'], 10)

    def test_first_runtime_writer_can_serve_while_an_existing_reader_holds_a_snapshot(self):
        from runtime.run_schema import upgrade_run_database
        upgrade_run_database(self.path)
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute('BEGIN')
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 0)
            with RunStore(self.path) as store:
                store.create_run('new')
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 0)
            reader.commit()
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM runs').fetchone()[0], 1)

    def test_historical_run_traces_remain_private_and_survive_upgrade_and_restart(self):
        from runtime.run_schema import check_run_database, upgrade_run_database
        self.create_legacy()
        trace = ('old', 5, '{"private":"historical trace"}')
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('''CREATE TABLE run_traces (
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL, event_json TEXT NOT NULL, PRIMARY KEY (run_id, sequence))''')
            db.execute('INSERT INTO run_traces VALUES (?,?,?)', trace)
            db.commit()
        self.assertEqual(upgrade_run_database(self.path), 1)
        self.assertEqual(check_run_database(self.path), 1)
        self.assertEqual(upgrade_run_database(self.path), 1)
        with RunStore(self.path) as store:
            self.assertEqual([e['sequence'] for e in store.events_after('old')], [3, 9])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT * FROM run_traces').fetchall(), [trace])

    def test_wrong_historical_trace_foreign_key_is_rejected_before_adoption(self):
        from runtime.run_schema import upgrade_run_database
        self.create_legacy()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('''CREATE TABLE run_traces (
                run_id TEXT NOT NULL REFERENCES runs(run_id), sequence INTEGER NOT NULL,
                event_json TEXT NOT NULL, PRIMARY KEY (run_id, sequence))''')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'schema'):
            upgrade_run_database(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_concurrent_upgrades_adopt_one_version_and_readers_see_committed_wal(self):
        from runtime.run_schema import check_run_database, upgrade_run_database
        self.create_legacy()
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            with ThreadPoolExecutor(max_workers=4) as executor:
                versions = list(executor.map(upgrade_run_database, [self.path] * 4))
            self.assertEqual(versions, [1] * 4)
            self.assertEqual(check_run_database(self.path), 1)
            writer.execute('PRAGMA user_version=42')
            with self.assertRaisesRegex(RuntimeError, '42'):
                check_run_database(self.path)

    def test_failed_upgrade_rolls_back_schema_data_and_version_then_allows_retry(self):
        from runtime.run_schema import upgrade_run_database
        self.create_legacy()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER stop_update BEFORE UPDATE ON runs BEGIN SELECT RAISE(ABORT,'stop'); END")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'stop'):
            upgrade_run_database(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 0)
            db.execute('DROP TRIGGER stop_update')
        self.assertEqual(upgrade_run_database(self.path), 1)

    def test_next_migration_runs_after_legacy_adoption_and_from_an_existing_version(self):
        from runtime import run_schema
        self.create_legacy()
        version_one = self.path.with_name('version-one.sqlite3')
        run_schema.upgrade_run_database(version_one)
        with RunStore(version_one) as store:
            store.create_run('existing')

        def upgrade_to_v2(db):
            db.execute('CREATE TABLE second_step AS SELECT run_id, last_sequence FROM runs')

        def check_v2(db):
            db.execute('SELECT run_id, last_sequence FROM second_step LIMIT 0')

        steps = (*run_schema._MIGRATIONS, (upgrade_to_v2, check_v2))
        with patch.multiple(run_schema, _MIGRATIONS=steps, RUN_DATABASE_VERSION=len(steps)):
            for path, expected in ((self.path, ('old', 9)), (version_one, ('existing', 0))):
                with self.subTest(path=path.name):
                    with self.assertRaisesRegex(RuntimeError, 'upgrade'):
                        run_schema.check_run_database(path)
                    self.assertEqual(run_schema.upgrade_run_database(path), 2)
                    self.assertEqual(run_schema.check_run_database(path), 2)
                    self.assertEqual(run_schema.upgrade_run_database(path), 2)
                    with closing(sqlite3.connect(path)) as db:
                        self.assertEqual(db.execute('SELECT * FROM second_step').fetchall(), [expected])

    def test_upgrade_recovers_existing_zero_cursor_and_keeps_pruned_history_cursor(self):
        from runtime.run_schema import upgrade_run_database
        self.create_legacy()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''
                ALTER TABLE runs ADD COLUMN last_sequence INTEGER NOT NULL DEFAULT 0;
                INSERT INTO runs (run_id, status, metadata_json, created_at, updated_at, last_sequence)
                    VALUES ('pruned', 'succeeded', '{}', 10, 20, 17);
                INSERT INTO run_events VALUES ('pruned', 4, 'older', 15, '{}');
            ''')
        upgrade_run_database(self.path)
        with RunStore(self.path) as store:
            self.assertEqual(store.get_run('old')['lastSequence'], 9)
            self.assertEqual(store.get_run('pruned')['lastSequence'], 17)

    def test_upgrade_rejects_a_conflicting_table_without_stamping_the_database(self):
        from runtime.run_schema import upgrade_run_database
        self.create_legacy()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('CREATE TABLE artifacts(run_id TEXT, name TEXT)')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'schema'):
            upgrade_run_database(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unrelated_database_and_unknown_versions_are_never_adopted(self):
        from runtime.run_schema import check_run_database, upgrade_run_database
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("CREATE TABLE unrelated(id INTEGER PRIMARY KEY); INSERT INTO unrelated VALUES (5);")
        for version in (0, 1, 41):
            with closing(sqlite3.connect(self.path)) as db:
                db.execute(f'PRAGMA user_version = {version}')
            before = self.path.read_bytes()
            for operation in (check_run_database, upgrade_run_database):
                with self.subTest(version=version, operation=operation.__name__), self.assertRaises(RuntimeError):
                    operation(self.path)
            self.assertEqual(self.path.read_bytes(), before)

    def test_empty_schema_marked_for_another_application_is_never_adopted(self):
        from runtime.run_schema import upgrade_run_database
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('PRAGMA application_id=12345')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'schema'):
            upgrade_run_database(self.path)
        self.assertEqual(self.path.read_bytes(), before)
