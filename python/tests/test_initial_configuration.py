"""首装是真实的加密配置写入，已有客户配置不参与重复播种。"""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select

from runtime.config_store import ConfigStore, TABLES, metadata
from runtime.configuration import execution_entry
from runtime.initial_config import initialize_configuration


class InitialConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        metadata.create_all(self.engine)
        self.store = ConfigStore(self.engine, Fernet.generate_key().decode())
        self.seed = {
            'model': {'name': 'customer-model', 'baseUrl': 'https://model.test', 'apiKey': 'private-test-model'},
            'security': {'runtimeJwtSecret': 'private-run', 'configurationJwtSecret': 'private-config',
                         'observationJwtSecret': 'private-observation'},
        }

    def test_first_install_boots_and_preserves_later_edits(self):
        initialize_configuration(self.store, self.seed)
        rows = self.store.load()
        entry = execution_entry('conversation', rows=rows)
        self.assertEqual(entry['_configuration']['model']['apiKey'], self.seed['model']['apiKey'])
        self.assertEqual(set(rows['settings']), {'runtime', 'security', 'images', 'files'})
        with self.engine.connect() as conn:
            ciphertext = conn.scalar(select(TABLES['model_connections'].c.api_key))
            self.assertNotIn(self.seed['model']['apiKey'], ciphertext)
        self.store.save('capabilities', 'conversation', {'prompt': '客户修改'}, partial=True)
        initialize_configuration(self.store, self.seed)
        self.assertEqual(self.store.get('capabilities', 'conversation')['prompt'], '客户修改')

    def test_installer_can_validate_before_a_runtime_exists(self):
        # 测试套件导入时已安装预算。独立安装进程必须能在尚无启动配置时完成首装。
        del self.seed['security']['observationJwtSecret']
        code = """
import json, sys
from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from runtime.config_store import ConfigStore, metadata
from runtime.initial_config import initialize_configuration
engine = create_engine('sqlite://')
metadata.create_all(engine)
initialize_configuration(ConfigStore(engine, Fernet.generate_key().decode()), json.load(sys.stdin))
"""
        result = subprocess.run([sys.executable, '-c', code], input=json.dumps(self.seed),
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_seed_rolls_back_all_rows_and_retry_succeeds(self):
        invalid = {**self.seed, 'model': {**self.seed['model'], 'baseUrl': 'invalid'}}
        with self.assertRaises(ValueError):
            initialize_configuration(self.store, invalid)
        self.assertFalse(any(self.store.load().values()))
        initialize_configuration(self.store, self.seed)
        self.assertIn('conversation', self.store.load()['capabilities'])

    def test_uninitialized_or_partial_configuration_is_reported(self):
        with self.assertRaisesRegex(ValueError, 'initial_config_required'):
            initialize_configuration(self.store, None)
        self.store.save('settings', 'files', {'value': {}, 'secrets': None})
        with self.assertRaises(ValueError):
            initialize_configuration(self.store, self.seed)
        self.assertEqual(set(self.store.load()['settings']), {'files'})
