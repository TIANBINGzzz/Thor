"""部署维护命令复用启动 YAML 中的 MySQL 账号。"""
import io
import os
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import entrypoint


class DeploymentMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.database = {
            'host': 'mysql.example', 'port': 3306, 'database': 'ccsdk',
            'username': 'existing-account', 'password': 'existing-password',
        }

    def test_upgrade_uses_application_database_account_without_maintenance_input(self):
        application = {'config-database': self.database, 'server': {'run-db': '.scribe-runs/runs.sqlite'}}
        store = object()
        with patch('runtime.application_config.load_application', return_value=application), \
             patch('runtime.config_store.configure_store', return_value=store) as configure_store, \
             patch('runtime.config_schema.upgrade_config_database', return_value='rev-1'), \
             patch('runtime.initial_config.initialize_configuration') as initialize, \
             patch('runtime.run_schema.upgrade_run_database', return_value=4), \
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
                                        volume_name='runs-volume')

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


if __name__ == '__main__':
    unittest.main()
