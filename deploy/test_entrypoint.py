"""部署维护命令复用启动 YAML 中的 MySQL 账号。"""
import io
import hashlib
import json
import os
import tarfile
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import entrypoint
import image_startup


class DeploymentMaintenanceTests(unittest.TestCase):
    def setUp(self):
        # 这组测试使用源码模式的目录，镜像模式由 ImageStartupTests 覆盖。
        self.enterContext(patch('runtime.application_config.IN_RUNTIME_IMAGE', False))
        self.database = {
            'host': 'mysql.example', 'port': 3306, 'database': 'ccsdk',
            'username': 'existing-account', 'password': 'existing-password',
        }

    def test_upgrade_uses_application_database_account_without_maintenance_input(self):
        application = {'config-database': self.database, 'server': {'run-db': '.scribe-runs/runs.sqlite'}}
        store = object()
        with patch('runtime.application_config.load_application', return_value=application), \
             patch('runtime.config_store.configure_store', return_value=store) as configure_store, \
             patch('image_startup.upgrade_config_database', return_value='rev-1'), \
             patch('image_startup.initialize_configuration') as initialize, \
             patch('image_startup.upgrade_run_database', return_value=4), \
             patch.object(sys, 'stdin', io.StringIO('')):
            entrypoint.maintain(SimpleNamespace(action='upgrade', application=None))

        configure_store.assert_called_once_with(self.database)
        initialize.assert_called_once_with(store, None)

    def test_backup_and_restore_use_application_database_account_without_extra_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.scribe-runs').mkdir()
            application = {'config-database': self.database,
                           'server': {'run-db': str(root / '.scribe-runs' / 'runs.sqlite')}}
            original_cwd = Path.cwd()
            try:
                os.chdir(root)
                with patch('runtime.application_config.load_application', return_value=application), \
                     patch('storage_backup.backup_storage') as backup, \
                     patch('storage_backup.restore_storage') as restore, \
                     patch.object(sys, 'stdin', io.StringIO('')):
                    for action in ('backup', 'restore'):
                        args = SimpleNamespace(action=action, application=None, directory=str(root / action),
                                               volume_name='runs-volume')
                        entrypoint.maintain(args)
            finally:
                os.chdir(original_cwd)

        backup.assert_called_once_with(self.database, root / '.scribe-runs', root / 'backup',
                                       volume_name='runs-volume')
        restore.assert_called_once_with(self.database, root / '.scribe-runs', root / 'restore',
                                        volume_name='runs-volume', run_db=root / '.scribe-runs' / 'runs.sqlite')

    def test_migration_status_cli_reports_combined_mysql_and_sqlite_state(self):
        application = {'config-database': self.database,
                       'server': {'run-db': '.scribe-runs/runs.sqlite'}}
        store = object()
        for config_needed, run_needed, expected in (
                (False, False, 'up-to-date'), (True, False, 'upgrade-required'),
                (False, True, 'upgrade-required')):
            output = io.StringIO()
            with self.subTest(expected=expected), \
                 patch.object(sys, 'argv', ['entrypoint.py', '--migration-status']), \
                 patch('runtime.application_config.load_application', return_value=application), \
                 patch('runtime.config_store.configure_store', return_value=store) as configure_store, \
                 patch('runtime.config_schema.config_upgrade_required', return_value=config_needed) as config_status, \
                 patch('runtime.run_schema.run_upgrade_required', return_value=run_needed) as run_status, \
                 redirect_stdout(output):
                entrypoint.main()
                configure_store.assert_called_once_with(self.database)
                config_status.assert_called_once_with(store)
                run_status.assert_called_once_with('.scribe-runs/runs.sqlite')
            self.assertEqual(output.getvalue(), expected + '\n')



@unittest.skipUnless(sys.platform.startswith('linux'), '镜像入口使用 Linux 卷锁')
class ImageStartupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.volume = root / '.scribe-runs'
        self.volume.mkdir()
        self.document = {'config-database': {}, 'server': {'run-db': str(self.volume / 'runs.sqlite')}}
        self.store = object()
        self.mounts = self.enterContext(patch('image_startup._mounts', return_value={self.volume: None}))
        self.enterContext(patch('image_startup.FAILED_START', root / 'failed-container'))
        self.config_status = self.enterContext(patch('image_startup.config_upgrade_required', return_value=True))
        self.run_status = self.enterContext(patch('image_startup.run_upgrade_required', return_value=False))

    def _snapshot(self, name, timestamp, *, format=1):
        backup = image_startup.pending_marker(self.volume).parent / name
        storage = backup / 'storage'
        storage.mkdir(parents=True)
        (storage / 'database.sql').touch()
        archive = storage / 'volume.tar'
        if format == 1:
            archive.write_bytes(b'run data')
        else:
            with tarfile.open(archive, 'w') as tar:
                tar.addfile(tarfile.TarInfo('runs.sqlite'))
        tables = []
        manifest = {'format': format, 'target': '0' * 64, 'tables': tables}
        if format == 2:
            manifest['run_db'] = 'runs.sqlite'
            manifest_fields = [tables, manifest['run_db']]
        else:
            manifest_fields = tables
        digest = hashlib.sha256(json.dumps(manifest_fields).encode())
        for payload in ('database.sql', 'volume.tar'):
            digest.update(hashlib.sha256((storage / payload).read_bytes()).digest())
        manifest['sha256'] = digest.hexdigest()
        (storage / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        os.utime(storage, (timestamp, timestamp))
        return backup

    def test_check_without_data_mount_validates_available_configuration_and_leaves_storage_untouched(self):
        self.mounts.return_value = {}
        with patch.object(sys, 'argv', ['entrypoint.py', '--check']), \
             patch('runtime.application_config.IN_RUNTIME_IMAGE', True), \
             patch('runtime.application_config.load_application', return_value=self.document), \
             patch('runtime.config_store.configure_store', return_value=self.store), \
             patch('image_startup.VOLUME', self.volume), \
             patch('image_startup.install_application'), patch('image_startup.initialize_deployment') as validate:
            entrypoint.main()
            self.config_status.assert_called_once_with(self.store, allow_empty=False)
            self.config_status.return_value = False
            validate.side_effect = ValueError('invalid deployment config')
            with self.assertRaisesRegex(ValueError, 'invalid deployment config'):
                entrypoint.main()
        self.run_status.assert_not_called()
        self.assertEqual(list(self.volume.iterdir()), [])

    def test_mounted_check_rejects_unrecognized_runstore_before_migration(self):
        self.run_status.side_effect = RuntimeError('unsupported RunStore SQLite version')
        with self.assertRaisesRegex(RuntimeError, 'unsupported RunStore'):
            image_startup.preflight(self.document, self.store, self.volume)
        self.assertEqual(list(self.volume.iterdir()), [])

    def test_pending_snapshot_blocks_even_when_versions_are_current(self):
        marker = image_startup.pending_marker(self.volume)
        snapshot = self._snapshot('auto.zzzzzzzz', 1)
        self._snapshot('auto.aaaaaaaa', 2)
        self._snapshot('auto.bbbbbbbb', 3)
        marker.symlink_to(snapshot.name)
        self.config_status.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'migration_interrupted'):
            with image_startup.startup_storage(self.document, self.store, self.volume):
                self.fail('accepted a partially completed deployment')
        self.assertEqual(marker.readlink(), Path(snapshot.name))
        self.assertEqual((marker / 'storage' / 'volume.tar').read_bytes(), b'run data')

    def test_current_schema_prunes_old_and_interrupted_automatic_backups(self):
        newest = self._snapshot('auto.aaaaaaaa', 3)
        recent = self._snapshot('auto.mmmmmmmm', 2)
        oldest = self._snapshot('auto.zzzzzzzz', 1)
        root = newest.parent
        staged = root / 'auto.dddddddd' / '.storage-12345678'
        staged.mkdir(parents=True)
        (staged / 'volume.tar').write_bytes(b'partial data')
        (staged / 'tar.index').touch()
        retired = root / 'auto.rrrrrrrr' / '.pruning'
        retired.mkdir(parents=True)
        (retired / 'volume.tar').write_bytes(b'partially removed backup')
        manual = self._snapshot('manual', 1)
        linked = root / 'auto.llllllll'
        linked.symlink_to(manual)
        unknown = self._snapshot('auto.uuuuuuuu', 1)
        (unknown / 'storage' / 'notes.txt').touch()
        self.config_status.return_value = False

        with image_startup.startup_storage(self.document, self.store, self.volume) as ready:
            self.assertTrue(callable(ready))

        self.assertEqual(set(root.iterdir()), {newest, recent, oldest, manual, linked, unknown})
        self.assertTrue(linked.is_symlink())
        self.assertTrue((unknown / 'storage' / 'notes.txt').is_file())
        self.assertEqual((manual / 'storage' / 'volume.tar').read_bytes(), b'run data')

    def test_invalid_newer_snapshots_do_not_displace_complete_ones(self):
        recent = self._snapshot('auto.aaaaaaaa', 2)
        previous = self._snapshot('auto.bbbbbbbb', 1)
        malformed = self._snapshot('auto.cccccccc', 3)
        (malformed / 'storage' / 'manifest.json').write_text('{}', encoding='utf-8')
        truncated = self._snapshot('auto.dddddddd', 4)
        (truncated / 'storage' / 'volume.tar').write_bytes(b'')
        corrupt_payload = self._snapshot('auto.eeeeeeee', 5, format=2)
        archive = corrupt_payload / 'storage' / 'volume.tar'
        contents = archive.read_bytes()
        archive.write_bytes(bytes([contents[0] ^ 1]) + contents[1:])
        self.config_status.return_value = False

        with image_startup.startup_storage(self.document, self.store, self.volume):
            pass

        self.assertEqual(set(recent.parent.iterdir()), {recent, previous, malformed, truncated, corrupt_payload})

    def test_rotation_does_not_read_or_prune_legacy_full_volume_payloads_before_readiness(self):
        old = self._snapshot('auto.aaaaaaaa', 1)
        latest = self._snapshot('auto.bbbbbbbb', 2)

        with patch('storage_backup._checksum', side_effect=AssertionError('read legacy payload')):
            image_startup.rotate_auto_backups(old.parent, keep=1, verify_legacy=False)

        self.assertTrue(old.is_dir())
        self.assertTrue(latest.is_dir())

    def test_post_ready_rotation_removes_corrupt_legacy_without_pruning_older_good_backup(self):
        old = self._snapshot('auto.aaaaaaaa', 1)
        corrupt = self._snapshot('auto.bbbbbbbb', 2)
        archive = corrupt / 'storage' / 'volume.tar'
        archive.write_bytes(b'bad data')

        image_startup.rotate_auto_backups(old.parent, keep=1, verify_legacy=True)

        self.assertTrue(old.is_dir())
        self.assertFalse(corrupt.exists())

    def test_runstore_cannot_be_in_the_reserved_backup_directory(self):
        snapshot = self._snapshot('auto.aaaaaaaa', 1)
        self.document['server']['run-db'] = str(snapshot / 'storage' / 'volume.tar')
        with self.assertRaisesRegex(ValueError, 'configured_run_database_inside_backup_root'):
            with image_startup.startup_storage(self.document, self.store, self.volume):
                self.fail('accepted a RunStore excluded from the backup')
        self.assertTrue((snapshot / 'storage' / 'volume.tar').is_file())

    def test_migration_keeps_legacy_backups_until_runtime_is_ready(self):
        oldest = self._snapshot('auto.zzzzzzzz', 1)
        recent = self._snapshot('auto.aaaaaaaa', 2)

        def write_backup(database, volume, directory, *, volume_name, run_db):
            self.assertEqual(run_db, self.volume / 'runs.sqlite')
            self.assertTrue(oldest.is_dir())
            self.assertTrue(recent.is_dir())
            self._snapshot(directory.name, 3)

        with patch('image_startup._schedule_auto_backup_rotation') as schedule, \
             patch('image_startup.backup_storage', side_effect=write_backup), \
             patch('image_startup.upgrade_storage', return_value=('new', 1)):
            with image_startup.startup_storage(self.document, self.store, self.volume) as ready:
                marker = image_startup.pending_marker(self.volume)
                new = marker.parent / marker.readlink()
                ready()

        self.assertEqual(set(recent.parent.iterdir()), {oldest, recent, new})
        schedule.assert_called_once_with(recent.parent)

    def test_current_schema_defers_legacy_snapshot_rotation_until_ready(self):
        first = self._snapshot('auto.aaaaaaaa', 1)
        second = self._snapshot('auto.bbbbbbbb', 2)
        third = self._snapshot('auto.cccccccc', 3)
        self.config_status.return_value = False

        with patch('image_startup._schedule_auto_backup_rotation') as schedule:
            with image_startup.startup_storage(self.document, self.store, self.volume) as ready:
                self.assertTrue(callable(ready))
                self.assertEqual(set(first.parent.iterdir()), {first, second, third})
                ready()

        schedule.assert_called_once_with(first.parent)

    def test_volume_lock_excludes_a_second_runtime_until_first_exits(self):
        self.config_status.return_value = False
        with image_startup.startup_storage(self.document, self.store, self.volume) as ready:
            self.assertTrue(callable(ready))
            with self.assertRaisesRegex(RuntimeError, 'volume_in_use'):
                with image_startup.startup_storage(self.document, self.store, self.volume):
                    self.fail('two Runtime processes acquired the same volume')
        with image_startup.lock_volume(self.volume):
            self.assertEqual(list(self.volume.iterdir()), [])

    def test_container_maintenance_cannot_write_while_runtime_owns_volume(self):
        self.config_status.return_value = False
        args = SimpleNamespace(action='upgrade', application=None)
        with patch('runtime.application_config.IN_RUNTIME_IMAGE', True), \
             patch('runtime.application_config.load_application', return_value=self.document), \
             patch('image_startup.VOLUME', self.volume), \
             patch('runtime.config_store.configure_store', return_value=self.store), \
             patch('image_startup.upgrade_config_database') as upgrade, \
             patch.object(sys, 'stdin', io.StringIO('')):
            with image_startup.startup_storage(self.document, self.store, self.volume):
                with self.assertRaisesRegex(RuntimeError, 'volume_in_use'):
                    entrypoint.maintain(args)
        upgrade.assert_not_called()

    def test_failure_before_readiness_restores_the_same_snapshot_and_stops_restart_loop(self):
        with patch('image_startup.backup_storage') as backup, \
             patch('image_startup.upgrade_storage', return_value=('new', 1)), \
             patch('image_startup.restore_storage') as restore:
            with self.assertRaisesRegex(SystemExit, 'bind failed'):
                with image_startup.startup_storage(self.document, self.store, self.volume):
                    self.assertTrue(image_startup.pending_marker(self.volume).is_symlink())
                    raise SystemExit('bind failed')
            restore.assert_called_once_with(*backup.call_args.args, volume_name=image_startup.VOLUME_NAME,
                                            run_db=self.volume / 'runs.sqlite')
            self.assertFalse(os.path.lexists(image_startup.pending_marker(self.volume)))
            with self.assertRaisesRegex(RuntimeError, 'rolled_back'):
                with image_startup.startup_storage(self.document, self.store, self.volume):
                    self.fail('the same failed container reran the migration')
            self.assertEqual(backup.call_count, 1)

    def test_error_after_readiness_keeps_new_data_and_the_original_backup(self):
        with patch('image_startup.backup_storage') as backup, \
             patch('image_startup.upgrade_storage', return_value=('new', 1)), \
             patch('image_startup.restore_storage') as restore:
            with self.assertRaisesRegex(RuntimeError, 'after serving'):
                with image_startup.startup_storage(self.document, self.store, self.volume) as ready:
                    ready()
                    raise RuntimeError('after serving')
        restore.assert_not_called()
        self.assertTrue(backup.call_args.args[2].is_dir())
        self.assertFalse(os.path.lexists(image_startup.pending_marker(self.volume)))


if __name__ == '__main__':
    unittest.main()
