"""在临时卷上执行真实 GNU tar；模拟共享配置库的命令行客户端。"""
import json
import asyncio
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))


@unittest.skipUnless(sys.platform.startswith('linux'), '维护工具部署在 Linux 容器')
class StorageBackupTests(unittest.TestCase):
    def setUp(self):
        import storage_backup
        self.storage = storage_backup
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.volume = base / '.scribe-runs'
        self.backup = base / 'release'
        self.volume.mkdir()
        self.backup.mkdir()
        self.mounts = {Path('/'): ('root', Path('/')), self.volume: ('disk', Path('/volume'))}
        self.enterContext(patch.object(storage_backup, '_mounts', return_value=self.mounts))
        self.config = {'host': 'fixture', 'port': 3306, 'database': 'shared',
                       'username': 'maintenance', 'password': 'test\\pass"# with spaces',
                       'timeout-seconds': 3, 'tls-ca': '', 'encryption-key': 'root-key-fixture'}
        self.rows = {'runtime_invoice': ['foreign-before']}
        real_run = subprocess.run
        self.real_run = real_run

        def run(argv, **kw):
            if argv[0] == 'tar':
                return real_run(argv, **kw)
            self.assertNotIn(self.config['password'], ' '.join(map(str, argv)))
            options = Path(argv[1].split('=', 1)[1])
            self.assertEqual(options.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.config['encryption-key'], options.read_text())
            if argv[0] == 'mariadb-dump':
                names = argv[argv.index('shared') + 1:] or tuple(self.rows)
                kw['stdout'].write(json.dumps({t: self.rows[t] for t in names}).encode())
                return subprocess.CompletedProcess(argv, 0)
            self.assertEqual(argv[0], 'mariadb')
            if '--execute' not in argv:
                self.rows.update(json.load(kw['stdin']))
                return subprocess.CompletedProcess(argv, 0)
            sql = argv[argv.index('--execute') + 1]
            if 'information_schema.TABLES' in sql:
                names = set(re.findall("'([a-z_]+)'", sql)) & self.rows.keys()
                output = ''.join(n + '\tBASE TABLE\n' for n in sorted(names)).encode()
                return subprocess.CompletedProcess(argv, 0, stdout=output)
            self.assertIn('DROP TABLE', sql)
            for table in re.findall(r'`([a-z_]+)`', sql):
                self.rows.pop(table, None)
            return subprocess.CompletedProcess(argv, 0)

        self.enterContext(patch.object(storage_backup.subprocess, 'run', side_effect=run))

    def snapshot(self, backup=None):
        self.storage.backup_storage(self.config, self.volume, backup or self.backup, volume_name='fixture')

    def restore(self, name='fixture', backup=None):
        self.storage.restore_storage(self.config, self.volume, backup or self.backup, volume_name=name)

    @unittest.skipUnless(shutil.which('mariadb-dump') and shutil.which('mariadb'), '需要部署镜像的 MariaDB 客户端')
    def test_both_clients_can_parse_the_private_options_without_connecting(self):
        with self.storage._client_file(self.config) as option:
            for binary in ('mariadb', 'mariadb-dump'):
                result = self.real_run([binary, option, '--help'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                self.assertEqual(result.stderr, b'')

    def test_full_restore_preserves_foreign_table_and_external_symlink_target(self):
        self.rows['runtime_setting'] = ['encrypted-before']
        private = self.volume / '.hidden'
        private.mkdir()
        (private / '报告.docx').write_bytes(b'original report')
        (self.volume / 'runs.sqlite3-wal').write_bytes(b'original WAL')
        outside = self.volume.parent / 'foreign'
        outside.mkdir()
        (outside / 'unchanged').touch()
        self.snapshot()
        self.rows.update(runtime_setting=['after'], runtime_schema_version=[1], runtime_invoice=['foreign-after'])
        shutil.rmtree(private)
        private.symlink_to(outside, target_is_directory=True)
        (self.volume / 'runs.sqlite3-wal').unlink()
        (self.volume / 'new-output').touch()
        for _ in range(2):
            self.restore()
            self.assertEqual(self.rows, {'runtime_setting': ['encrypted-before'], 'runtime_invoice': ['foreign-after']})
            self.assertEqual((private / '报告.docx').read_bytes(), b'original report')
            self.assertEqual((self.volume / 'runs.sqlite3-wal').read_bytes(), b'original WAL')
            self.assertFalse((self.volume / 'new-output').exists())
            self.assertEqual([p.name for p in outside.iterdir()], ['unchanged'])

    def test_empty_baseline_and_failed_backup_retry(self):
        self.rows['runtime_model'] = ['row']
        with patch.object(self.storage.subprocess, 'run', side_effect=OSError('client unavailable')):
            with self.assertRaises((OSError, RuntimeError)):
                self.snapshot()
        self.assertFalse((self.backup / 'storage').exists())
        del self.rows['runtime_model']
        self.snapshot()
        with self.assertRaises((FileExistsError, ValueError, RuntimeError)):
            self.snapshot()
        self.rows.update(runtime_model=['new'], runtime_invoice=['preserved'])
        (self.volume / 'new').touch()
        self.restore()
        self.assertEqual(self.rows, {'runtime_invoice': ['preserved']})
        self.assertEqual(list(self.volume.iterdir()), [])

    def test_wrong_target_incomplete_or_corrupt_backup_never_starts_restoring(self):
        self.snapshot()
        self.rows['runtime_model'] = ['new']
        keep = self.volume / 'keep'
        keep.touch()
        for change in [{'volume': 'different'}, {'database': 'other'}, {'host': 'other'}]:
            with self.subTest(change=change), patch.dict(self.config, {k: v for k, v in change.items() if k != 'volume'}):
                with self.assertRaises((RuntimeError, ValueError)):
                    self.restore(change.get('volume', 'fixture'))
        (self.backup / 'storage' / 'volume.tar').write_bytes(b'incomplete')
        with self.assertRaises((RuntimeError, ValueError)):
            self.restore()
        self.assertTrue(keep.exists())
        self.assertEqual(self.rows['runtime_model'], ['new'])

    def test_corrupt_manifest_table_list_is_detected_before_sql_replay(self):
        self.rows['runtime_model'] = ['old']
        self.snapshot()
        self.rows['runtime_model'] = ['live']
        path = self.backup / 'storage' / 'manifest.json'
        manifest = json.loads(path.read_text())
        manifest['tables'] = ['runtime_skill']
        path.write_text(json.dumps(manifest))
        with self.assertRaises((RuntimeError, ValueError)):
            self.restore()
        for broken in ([], {}, {**manifest, 'tables': [{}]}):
            path.write_text(json.dumps(broken))
            with self.assertRaises(ValueError):
                self.restore()
        self.assertEqual(self.rows['runtime_model'], ['live'])

    def test_failed_volume_archive_cannot_publish_a_database_only_backup(self):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.volume / 'socket'))
            with self.assertRaises(RuntimeError):
                self.snapshot()
        self.assertFalse((self.backup / 'storage').exists())

    def test_overlapping_or_nested_mounts_are_rejected(self):
        self.mounts[self.backup] = ('disk', Path('/volume/archives'))
        with self.assertRaises((RuntimeError, ValueError)):
            self.snapshot()
        del self.mounts[self.backup]
        self.mounts[self.volume / 'foreign'] = ('external', Path('/'))
        with self.assertRaises((RuntimeError, ValueError)):
            self.snapshot()
        self.assertFalse((self.backup / 'storage').exists())

    def test_internal_paired_backup_excludes_itself_and_remains_restorable(self):
        backup_root = self.volume / '.migration-backups'
        backup_root.mkdir()
        backup = backup_root / 'auto.fixture'
        backup.mkdir()
        older_backup = backup_root / 'auto.older'
        older_backup.mkdir()
        (older_backup / 'keep').write_bytes(b'older paired backup')
        self.rows['runtime_model'] = ['before']
        (self.volume / 'runs.sqlite3').write_bytes(b'before')

        self.snapshot(backup)

        archive = backup / 'storage' / 'volume.tar'
        listed = self.real_run(['tar', '--list', '--file', str(archive), '--directory', str(self.volume)],
                               check=True, capture_output=True, text=True).stdout.splitlines()
        self.assertFalse(any('.migration-backups' in name for name in listed))
        (backup_root / 'pending').symlink_to(backup.name)
        inode = archive.stat().st_ino
        self.rows['runtime_model'] = ['after']
        (self.volume / 'runs.sqlite3').write_bytes(b'after')
        (self.volume / 'new-output').touch()

        self.restore(backup=backup)
        self.assertEqual(self.rows['runtime_model'], ['before'])
        self.assertEqual((self.volume / 'runs.sqlite3').read_bytes(), b'before')
        self.assertFalse((self.volume / 'new-output').exists())
        self.assertTrue((backup / 'storage' / 'manifest.json').is_file())
        self.assertEqual((older_backup / 'keep').read_bytes(), b'older paired backup')
        self.assertEqual((backup_root / 'pending').readlink(), Path(backup.name))
        self.assertEqual(archive.stat().st_ino, inode)

    def test_image_startup_restores_databases_without_archiving_workspaces(self):
        import image_startup

        data = self.volume / 'custom path'
        data.mkdir()
        run_db = data / 'runs.sqlite3'
        observation_db = data / 'observation.sqlite'
        sidecar = data / 'runs.sqlite3-wal'
        run_db.write_bytes(b'run data before')
        observation_db.write_bytes(b'observation data before')
        sidecar.write_bytes(b'committed WAL')
        workspace = self.volume / 'workspaces'
        workspace.mkdir()
        output = workspace / 'existing.docx'
        output.write_bytes(b'document before')
        self.rows['runtime_setting'] = ['before']
        document = {'config-database': self.config, 'server': {'run-db': str(run_db)}}

        def fail_startup(*args):
            self.rows['runtime_setting'] = ['after']
            run_db.write_bytes(b'run data after')
            observation_db.write_bytes(b'observation data after')
            sidecar.unlink()
            (data / 'observation.sqlite-journal').write_bytes(b'new journal')
            output.write_bytes(b'document during startup')
            raise RuntimeError('startup failure')

        with socket.socket(socket.AF_UNIX) as listener, \
             patch.object(image_startup, '_mounts', return_value=self.mounts), \
             patch.object(image_startup, 'FAILED_START', self.volume.parent / 'failed'), \
             patch.object(image_startup, 'config_upgrade_required', return_value=True), \
             patch.object(image_startup, 'run_upgrade_required', return_value=True), \
             patch.object(image_startup, 'upgrade_storage', side_effect=fail_startup):
            # GNU tar 对整个卷归档会报告这个 socket，数据库快照无需访问工作目录。
            listener.bind(str(workspace / 'socket'))
            with self.assertRaisesRegex(RuntimeError, 'startup failure'):
                with image_startup.startup_storage(document, object(), self.volume):
                    self.fail('started after a failed upgrade')

        marker = image_startup.pending_marker(self.volume)
        self.assertFalse(marker.is_symlink())
        self.assertEqual(self.rows['runtime_setting'], ['before'])
        self.assertEqual(run_db.read_bytes(), b'run data before')
        self.assertEqual(observation_db.read_bytes(), b'observation data before')
        self.assertEqual(sidecar.read_bytes(), b'committed WAL')
        self.assertFalse((data / 'observation.sqlite-journal').exists())
        self.assertEqual(output.read_bytes(), b'document during startup')
        self.assertTrue((workspace / 'socket').is_socket())
        archive, = marker.parent.glob('auto.*/storage/volume.tar')
        listed = self.real_run(['tar', '--list', '--file', str(archive)],
                               check=True, capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(set(listed), {'custom path/runs.sqlite3', 'custom path/observation.sqlite',
                                       'custom path/runs.sqlite3-wal'})

    def test_database_snapshot_removes_files_created_after_an_empty_baseline(self):
        data = self.volume / 'nested'
        run_db = data / 'runs.sqlite3'
        self.storage.backup_storage(self.config, self.volume, self.backup, volume_name='fixture', run_db=run_db)

        data.mkdir()
        run_db.touch()
        (data / 'observation.sqlite').touch()
        (data / 'runs.sqlite3-shm').touch()
        unrelated = data / 'artifact.docx'
        unrelated.touch()
        self.restore()

        self.assertEqual(list(data.iterdir()), [unrelated])

    def test_database_snapshot_validates_live_paths_before_restoring_mysql(self):
        run_db = self.volume / 'runs.sqlite3'
        run_db.write_bytes(b'original data')
        self.rows['runtime_setting'] = ['before']
        self.storage.backup_storage(self.config, self.volume, self.backup, volume_name='fixture', run_db=run_db)
        self.rows['runtime_setting'] = ['after']
        foreign = self.volume.parent / 'foreign'
        foreign.write_bytes(b'unrelated data')
        (self.volume / 'runs.sqlite3-wal').symlink_to(foreign)

        with self.assertRaisesRegex(ValueError, 'storage_sqlite_path_invalid'):
            self.restore()

        self.assertEqual(self.rows['runtime_setting'], ['after'])
        self.assertTrue((self.volume / 'runs.sqlite3-wal').is_symlink())
        self.assertEqual(foreign.read_bytes(), b'unrelated data')

    def test_scoped_restore_rejects_a_changed_configured_runstore_before_mysql(self):
        run_db = self.volume / 'runs.sqlite3'
        run_db.write_bytes(b'original data')
        self.storage.backup_storage(self.config, self.volume, self.backup, volume_name='fixture', run_db=run_db)
        self.rows['runtime_setting'] = ['after']

        with self.assertRaisesRegex(ValueError, 'storage_backup_run_database_mismatch'):
            self.storage.restore_storage(self.config, self.volume, self.backup, volume_name='fixture',
                                         run_db=self.volume / 'renamed.sqlite3')

        self.assertEqual(self.rows['runtime_setting'], ['after'])
        self.assertEqual(run_db.read_bytes(), b'original data')

    def test_scoped_restore_syncs_recovered_files_and_directories_before_returning(self):
        run_db = self.volume / 'nested' / 'runs.sqlite3'
        run_db.parent.mkdir()
        run_db.write_bytes(b'original data')
        self.storage.backup_storage(self.config, self.volume, self.backup, volume_name='fixture', run_db=run_db)
        run_db.write_bytes(b'changed data')
        synced = []

        with patch.object(self.storage, '_sync', side_effect=lambda path: synced.append(Path(path))):
            self.restore()

        self.assertEqual(run_db.read_bytes(), b'original data')
        self.assertIn(run_db, synced)
        self.assertIn(run_db.parent, synced)
        self.assertIn(self.volume, synced)

    def test_startup_rollback_closes_open_wal_connections_before_restoring_snapshot(self):
        import image_startup
        from runtime.observability import Observer
        from runtime.startup_handles import register_database_handle

        data = self.volume / 'nested'
        data.mkdir()
        run_db = data / 'runs.sqlite3'
        run_connection = sqlite3.connect(run_db, check_same_thread=False)
        run_connection.execute('PRAGMA journal_mode=WAL')
        run_connection.execute('CREATE TABLE state (value TEXT)')
        run_connection.execute("INSERT INTO state VALUES ('before')")
        run_connection.commit()
        observer = Observer(data / 'observation.sqlite', enabled=True)
        observer.store.append({'value': 'before'})
        self.assertTrue(Path(str(run_db) + '-wal').exists())
        self.assertTrue(Path(str(data / 'observation.sqlite') + '-wal').exists())
        self.rows['runtime_setting'] = ['before']

        class RunHandle:
            def __init__(self, connection):
                self.connection = connection

            def close(self):
                if self.connection is not None:
                    self.connection.close()
                    self.connection = None

        run_handle = RunHandle(run_connection)
        document = {'config-database': self.config, 'server': {'run-db': str(run_db)}}

        async def register_asgi_handles():
            register_database_handle(observer)
            register_database_handle(run_handle)

        def fail_after_writes(*_):
            self.rows['runtime_setting'] = ['after']
            run_connection.execute("INSERT INTO state VALUES ('after')")
            run_connection.commit()
            observer.store.append({'value': 'after'})
            # 模拟 Uvicorn 从 asyncio 任务导入 ASGI 模块，随后模块导入异常并从 sys.modules 移除。
            asyncio.run(register_asgi_handles())
            raise RuntimeError('fixture startup failure')

        with patch.object(image_startup, '_mounts', return_value=self.mounts), \
             patch.object(image_startup, 'FAILED_START', self.volume.parent / 'failed-start'), \
             patch.object(image_startup, 'config_upgrade_required', return_value=True), \
             patch.object(image_startup, 'run_upgrade_required', return_value=True), \
             patch.object(image_startup, 'upgrade_storage', side_effect=fail_after_writes), \
             patch.dict(sys.modules, {'server': None}):
            with self.assertRaisesRegex(RuntimeError, 'fixture startup failure'):
                with image_startup.startup_storage(document, object(), self.volume):
                    self.fail('started after fixture failure')

        self.assertIsNone(run_handle.connection)
        self.assertIsNone(observer.thread)
        self.assertFalse(image_startup.pending_marker(self.volume).is_symlink())
        self.assertEqual(self.rows['runtime_setting'], ['before'])
        with sqlite3.connect(run_db) as restored:
            self.assertEqual(restored.execute('SELECT value FROM state').fetchall(), [('before',)])
        with sqlite3.connect(data / 'observation.sqlite') as restored:
            self.assertEqual(restored.execute('SELECT count(*) FROM records').fetchone(), (1,))

    def test_internal_backup_stops_if_ownership_cannot_be_restored_by_the_runtime(self):
        backup = self.volume / '.migration-backups' / 'auto.fixture'
        backup.mkdir(parents=True)
        with patch.object(self.storage.os, 'geteuid', return_value=self.volume.stat().st_uid + 1):
            with self.assertRaisesRegex(RuntimeError, 'storage_volume_owner_mismatch'):
                self.snapshot(backup)
        self.assertFalse((backup / 'storage').exists())
