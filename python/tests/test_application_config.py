"""最小启动 YAML、显式覆盖与私有凭据校验。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from runtime import bootstrap


from tests.deployment_fixtures import application_document

class ApplicationConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('runtime.application_config._APPLICATION', None))

    def test_required_database_credentials_and_strict_overrides(self):
        from runtime.application_config import validate_application
        document = application_document()
        self.assertEqual(validate_application(document), document)
        required = ('host', 'database', 'username', 'password', 'encryption-key')
        credentials = {field: document['config-database'][field] for field in required}
        self.assertEqual(validate_application({'config-database': credentials})['config-database'],
                         document['config-database'])
        for field in required:
            invalid = credentials.copy()
            del invalid[field]
            with self.subTest(missing=field), self.assertRaisesRegex(ValueError, 'application_config_invalid'):
                validate_application({'config-database': invalid})
        for invalid in (document | {'typo': {}}, document | {'server': document['server'] | {'port': True}},
                        document | {'server': None}, document | {'network': {'https_proxy': 'private-secret'}},
                        document | {'config-database': document['config-database'] | {'encryption-key': 'private-secret'}},
                        document | {'network': document['network'] | {'https-proxy': 'bad-proxy'}},
                        document | {'config-database': document['config-database'] | {'timeout-seconds': 0}}):
            with self.assertRaises(ValueError) as error:
                validate_application(invalid)
            self.assertNotIn('private-secret', str(error.exception))

    def test_only_selected_yaml_supplies_process_settings(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            document = application_document()
            document['tools'] = {'officecli': '${LOCALAPPDATA}/OfficeCLI/officecli.exe'}
            document['network'] = {'no-proxy': 'private.test'}
            document['diagnostics'] = {'timing-enabled': True}
            path = root/'application.yml'
            path.write_text(yaml.safe_dump(document), encoding='utf-8')
            (root/'.env').write_text('CCSDK_NACOS_URL=http://old-env.test\n', encoding='utf-8')
            (root/'application.local.yml').write_text('nacos: {server-addr: http://old-local.test}', encoding='utf-8')
            with patch.dict(os.environ, {'LOCALAPPDATA': str(root), 'CCSDK_NACOS_URL': 'http://process.test',
                                         'HTTP_PROXY': 'http://old-proxy.test', 'ALL_PROXY': 'http://old-proxy.test'}, clear=True), \
                    patch('runtime.bootstrap.initialize_deployment', return_value={}) as initialize, \
                    patch('runtime.bootstrap.configure_store') as configure, \
                    patch('runtime.bootstrap.check_config_database') as mysql_version, \
                    patch('runtime.bootstrap.check_run_database') as sqlite_version:
                bootstrap.initialize_runtime(config_path=path)
                self.assertEqual(configure.call_args.args[0], document['config-database'])
                mysql_version.assert_called_once_with(configure.return_value.engine)
                sqlite_version.assert_called_once_with(document['server']['run-db'])
                initialize.assert_called_once_with()
                self.assertNotIn('HTTP_PROXY', os.environ)
                self.assertNotIn('ALL_PROXY', os.environ)
                self.assertEqual(os.environ['NO_PROXY'], 'private.test')
                self.assertEqual(os.environ['CCSDK_ENABLE_TIMING'], '1')
                self.assertEqual(Path(os.environ['CCSDK_OFFICECLI_PATH']), root/'OfficeCLI/officecli.exe')
                self.assertNotIn('CCSDK_NACOS_PASSWORD', os.environ)

    def test_image_defaults_match_the_volume_listener_and_bundled_tools(self):
        from runtime.application_config import application_settings, install_application, validate_application
        document = {'config-database': application_document()['config-database']}
        with patch('runtime.application_config.IN_RUNTIME_IMAGE', True), patch.dict(os.environ, {}, clear=True):
            install_application(document)
            settings = application_settings()
            self.assertEqual(settings['server'], {'host': '0.0.0.0', 'port': 4310,
                                                  'run-db': '/app/.scribe-runs/runs.sqlite3'})
            self.assertEqual(os.environ['CCSDK_OFFICECLI_PATH'], '/usr/local/bin/officecli')
            self.assertEqual(os.environ['CCSDK_LIBREOFFICE_PATH'], '/usr/bin/soffice')
            self.assertEqual(os.environ['CCSDK_UNO_PYTHON'], '/usr/bin/python3')
            self.assertNotIn('CCSDK_RENDER_IMAGE', os.environ)
            self.assertEqual(settings['diagnostics'], {'timing-enabled': False, 'disable-observability': False})
            override = validate_application(document | {'server': {'port': 4311}})
            self.assertEqual(override['server'], settings['server'] | {'port': 4311})
        with patch('runtime.application_config.IN_RUNTIME_IMAGE', False):
            self.assertEqual(validate_application(document)['server'],
                             {'host': '127.0.0.1', 'port': 4310, 'run-db': '.scribe-runs/runs.sqlite3'})

    def test_duplicate_keys_and_unresolved_path_variables_are_rejected(self):
        from runtime.application_config import load_application
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'application.yml'
            path.write_text(yaml.safe_dump(application_document()) + '\nserver: {}\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'application_config_invalid'):
                load_application(path)
            document = application_document()
            document['tools']['officecli'] = '${UNKNOWN_PRIVATE_VARIABLE}/officecli'
            path.write_text(yaml.safe_dump(document), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'application_config_invalid'):
                load_application(path)

    def test_unfilled_production_bootstrap_is_rejected_before_network_access(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'application.yml'
            document = application_document()
            document['config-database'].update(username='replace-config-reader', password='replace-config-password')
            path.write_text(yaml.safe_dump(document), encoding='utf-8')
            with patch('runtime.bootstrap.initialize_deployment') as initialize:
                with self.assertRaisesRegex(ValueError, '^application_config_invalid$'):
                    bootstrap.initialize_runtime(config_path=path)
                initialize.assert_not_called()

    def test_developer_and_production_templates_load_with_realistic_database_fields(self):
        from runtime.application_config import load_application
        root = Path(__file__).resolve().parents[2]/'config'
        fixture = application_document()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'application.yml'
            for name in ('example', 'production'):
                with self.subTest(name=name):
                    doc = yaml.safe_load((root/f'application.{name}.yml').read_text(encoding='utf-8'))
                    if name == 'production':
                        self.assertEqual(set(doc), {'config-database'})
                        self.assertEqual(doc['config-database'].keys(), fixture['config-database'].keys())
                    else:
                        self.assertEqual({s: set(fields) for s, fields in doc.items()},
                                         {s: set(fields) for s, fields in fixture.items()})
                    for field in ('host', 'username', 'password', 'encryption-key'):
                        doc['config-database'][field] = fixture['config-database'][field]
                    path.write_text(yaml.safe_dump(doc), encoding='utf-8')
                    self.assertEqual(load_application(path)['server']['port'], 4310)
