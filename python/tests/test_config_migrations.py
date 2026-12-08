"""在隔离库上核验配置迁移、无版本库接管和只读启动检查。"""
import sqlite3
import unittest
from functools import partial
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest.mock import Mock, patch

from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from sqlalchemy import Column, ForeignKeyConstraint, Integer, MetaData, UniqueConstraint, create_engine, inspect, select

from runtime.config_store import ConfigStore, TABLES, metadata
from tests.deployment_fixtures import configuration_rows

HEAD = ScriptDirectory(str(Path(__file__).resolve().parents[1] / 'config_migrations')).get_current_head()


class ConfigMigrationTests(unittest.TestCase):
    def test_mysql_reflected_text_columns_match_the_unqualified_baseline(self):
        from sqlalchemy import String, Table, Text
        from sqlalchemy.dialects import mysql
        from runtime.config_schema import _check_structure

        schema = MetaData()
        table = Table('runtime_text_example', schema, Column('ref', String(96)), Column('body', Text))
        db = Mock(dialect=mysql.dialect())
        inspector = Mock()
        inspector.get_table_options.return_value = {'mysql_default charset': 'utf8mb4',
                                                   'mysql_collate': 'utf8mb4_general_ci'}
        inspector.get_pk_constraint.return_value = {'constrained_columns': []}
        for method in ('get_unique_constraints', 'get_foreign_keys', 'get_check_constraints', 'get_indexes'):
            getattr(inspector, method).return_value = []
        columns = [{'name': 'ref', 'nullable': True, 'type': mysql.VARCHAR(
                        96, charset='utf8mb4', collation='utf8mb4_general_ci')},
                   {'name': 'body', 'nullable': True, 'type': mysql.TEXT(collation='utf8mb4_general_ci')}]
        inspector.get_columns.return_value = columns
        with patch('runtime.config_schema.inspect', return_value=inspector):
            _check_structure(db, schema)
            for changed in (mysql.VARCHAR(95, collation='utf8mb4_general_ci'),
                            mysql.VARCHAR(96, collation='utf8mb4_bin'),
                            mysql.VARCHAR(96, charset='latin1', collation='latin1_general_ci')):
                with self.subTest(changed=changed.compile(dialect=db.dialect)):
                    columns[0]['type'] = changed
                    with self.assertRaisesRegex(RuntimeError, table.name + r'\.ref'):
                        _check_structure(db, schema)

    def setUp(self):
        from runtime.config_schema import BASELINE_REVISION, _alembic_config, check_config_database, upgrade_config_database
        self.baseline = ScriptDirectory.from_config(_alembic_config()).get_revision(BASELINE_REVISION).module.schema
        self.check = check_config_database
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch('runtime.config_schema.PROJECT_ROOT', self.directory))
        self.run_db = self.directory / 'volume' / 'runs.sqlite3'
        self.upgrade = partial(upgrade_config_database, run_db=self.run_db)
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.store = ConfigStore(self.engine, Fernet.generate_key().decode())

    def populate(self):
        rows = configuration_rows()
        for resource in ('model_connections', 'models', 'skills', 'database_connections',
                         'mcp_servers', 'settings', 'capabilities'):
            for ref, value in rows[resource].items():
                self.store.save(resource, ref, value)

    def install_baseline(self, *, storage='.scribe-runs/observation.sqlite', images=None, key=None, versioned=True):
        from runtime.config_schema import BASELINE_REVISION, _version
        self.baseline.create_all(self.engine)
        with patch.dict(TABLES, {k: self.baseline.tables[v.name] for k, v in TABLES.items()}):
            self.populate()
        settings = TABLES['settings']
        with self.engine.begin() as db:
            runtime = db.scalar(select(settings.c.value).where(settings.c.ref == 'runtime'))
            runtime['observability']['storage'] = str(storage)
            db.execute(settings.update().where(settings.c.ref == 'runtime').values(value=runtime))
            db.execute(settings.update().where(settings.c.ref == 'images').values(
                value=images if images is not None else {'enabled': False},
                secrets=self.store._encrypt({'apiKey': key}) if key else None))
            if versioned:
                _version.create(db)
                db.execute(_version.insert().values(version_num=BASELINE_REVISION))

    def test_upgrading_existing_school_config_preserves_allowlist_and_starts_unpinned(self):
        self.install_baseline()
        with self.engine.begin() as db:
            table = self.baseline.tables['runtime_database_connection']
            db.execute(table.update().where(table.c.ref == 'schoolDoubleHigh').values(tenant_ids=['self', 'demo']))
        self.assertEqual(self.upgrade(self.store), HEAD)
        row = self.store.get('database_connections', 'schoolDoubleHigh')
        self.assertIsNone(row['test_tenant_id'])
        self.assertEqual(row['tenant_ids'], ['self', 'demo'])
        self.store.save('database_connections', 'schoolDoubleHigh', {'test_tenant_id': 'demo'}, partial=True)
        self.assertEqual(self.upgrade(self.store), HEAD)
        self.assertEqual(self.store.get('database_connections', 'schoolDoubleHigh')['test_tenant_id'], 'demo')

    def test_brief_template_is_registered_only_for_the_existing_report_capability(self):
        self.install_baseline()
        row = configuration_rows()['capabilities']['document-writing']
        original = {**row['config'], 'templates': ['doublehigh-annual']}
        self.store.save('capabilities', 'doublehigh-report',
                        {**row, 'ref': 'doublehigh-report', 'config': original})
        other = self.store.get('capabilities', 'document-writing')['config']
        for _ in range(2):
            self.assertEqual(self.upgrade(self.store), HEAD)
            self.assertEqual(self.store.get('capabilities', 'doublehigh-report')['config'],
                             {**original, 'templates': ['doublehigh-annual', 'doublehigh-brief']})
            self.assertEqual(self.store.get('capabilities', 'document-writing')['config'], other)

    def test_previous_revision_with_missing_index_cannot_be_upgraded_to_head(self):
        from alembic import command
        from runtime.config_schema import _alembic_config
        self.install_baseline()
        with self.engine.begin() as db:
            config = _alembic_config()
            config.attributes.update(connection=db, encrypt=self.store._encrypt, decrypt=self.store._decrypt,
                                     project_root=self.directory, observation_path=self.directory / 'observation.sqlite')
            command.upgrade(config, '0002_media_observation')
            db.exec_driver_sql('DROP INDEX idx_runtime_knowledge_connection_tenant_enabled')
        with self.assertRaisesRegex(RuntimeError, 'config_schema_structure_mismatch'):
            self.upgrade(self.store)
        with self.engine.connect() as db:
            self.assertEqual(db.exec_driver_sql('SELECT version_num FROM runtime_schema_version').scalar_one(),
                             '0002_media_observation')

    def test_old_image_credentials_move_to_a_connection_without_overwriting_another(self):
        from runtime.configuration import deployment_document
        self.install_baseline(images={'baseUrl': 'https://old-image.test/v1', 'model': 'old-model'}, key='legacy-key')
        self.store.save('model_connections', 'image-service', {
            'name': '已占用', 'base_url': 'https://unrelated.test', 'api_key': 'keep-this',
            'parameters': {}, 'enabled': True})
        self.assertEqual(self.upgrade(self.store), HEAD)
        rows = self.store.load('image-generation')
        item = rows['settings']['images']
        self.assertEqual(set(item['value']), {'enabled', 'model', 'connectionRef'})
        self.assertIsNone(item['secrets'])
        ref = item['value']['connectionRef']
        self.assertNotEqual(ref, 'image-service')
        self.assertEqual(self.store.get('model_connections', 'image-service', public=False)['api_key'], 'keep-this')
        self.assertEqual(deployment_document(rows, 'image-generation')['images']['apiKey'], 'legacy-key')
        with self.engine.connect() as db:
            table = TABLES['model_connections']
            ciphertext = db.scalar(select(table.c.api_key).where(table.c.ref == ref))
            self.assertNotIn('legacy-key', ciphertext)
            self.assertEqual(self.store._decrypt(ciphertext), 'legacy-key')
        self.assertEqual(self.upgrade(self.store), HEAD)
        self.assertEqual(self.store.get('settings', 'images')['value']['connectionRef'], ref)

    def test_disabled_legacy_image_reuses_matching_connection_without_enabling_images(self):
        conn = configuration_rows()['model_connections']['default']
        self.install_baseline(versioned=False, images={'enabled': False, 'model': 'future', 'baseUrl': conn['base_url']},
                              key=conn['api_key'])
        before = self.store.list('model_connections')
        self.upgrade(self.store)
        self.assertEqual(self.store.list('model_connections'), before)
        self.assertEqual(self.store.get('settings', 'images')['value'],
                         {'enabled': False, 'connectionRef': 'default', 'model': 'future'})

    def test_journal_copy_preserves_wal_epoch_cursor_and_retries_after_sql_rollback(self):
        from runtime.observability import ObservationStore
        old = self.directory / 'custom' / 'old.sqlite'
        self.install_baseline(storage=old)
        source = ObservationStore(old)
        self.addCleanup(source.close)
        source.append({'step': 1})
        source.append({'step': 2})
        with patch('runtime.config_schema.validate_stored_configuration', side_effect=ValueError()):
            with self.assertRaisesRegex(RuntimeError, 'config_schema_data_incompatible'):
                self.upgrade(self.store)
        self.assertEqual(self.store.get('settings', 'runtime')['value']['observability']['storage'], str(old))
        self.upgrade(self.store)
        self.assertNotIn('storage', self.store.get('settings', 'runtime')['value']['observability'])
        target = ObservationStore(self.run_db.with_name('observation.sqlite'))
        self.addCleanup(target.close)
        self.assertEqual(target.read(1, 10), source.read(1, 10))
        self.assertEqual(target.read(1, 10)['records'], [{'step': 2, 'sequence': 2}])
        target.append({'step': 3})
        self.upgrade(self.store)
        self.assertEqual((target.read(2, 10)['latestCursor'], source.read(2, 10)['latestCursor']), (3, 2))

    def test_unavailable_custom_source_or_conflicting_destination_preserves_old_setting(self):
        from runtime.observability import ObservationStore
        old = self.directory / 'custom' / 'old.sqlite'
        self.install_baseline(storage=old)
        with self.assertRaisesRegex(RuntimeError, 'observation_source_missing'):
            self.upgrade(self.store)
        source = ObservationStore(old)
        source.close()
        target = ObservationStore(self.run_db.with_name('observation.sqlite'))
        self.addCleanup(target.close)
        target.append({'keep': True})
        with self.assertRaisesRegex(RuntimeError, 'observation_target_conflict'):
            self.upgrade(self.store)
        self.assertEqual(target.read(0, 1)['records'][0]['keep'], True)
        self.assertEqual(self.store.get('settings', 'runtime')['value']['observability']['storage'], str(old))

    def test_fresh_install_and_repeat_preserve_unrelated_tables_and_rows(self):
        with self.engine.begin() as db:
            db.exec_driver_sql('CREATE TABLE ccsdk_customer_orders (id INTEGER PRIMARY KEY)')
            db.exec_driver_sql('INSERT INTO ccsdk_customer_orders VALUES (42)')
        with self.assertRaisesRegex(RuntimeError, 'config_schema'):
            self.check(self.engine)
        self.assertEqual(inspect(self.engine).get_table_names(), ['ccsdk_customer_orders'])
        self.assertEqual(self.upgrade(self.store), HEAD)
        self.assertEqual(set(inspect(self.engine).get_table_names()),
                         {*metadata.tables, 'runtime_schema_version', 'ccsdk_customer_orders'})
        self.assertEqual(self.upgrade(self.store), HEAD)
        with self.engine.begin() as db:
            db.exec_driver_sql('PRAGMA query_only = 1')
            self.assertEqual(db.exec_driver_sql('SELECT id FROM ccsdk_customer_orders').scalar_one(), 42)
            self.assertEqual(db.exec_driver_sql('SELECT version_num FROM runtime_schema_version').scalars().all(),
                             [HEAD])
        self.assertEqual(self.check(self.engine), HEAD)

    def test_startup_only_requires_select_on_version_table(self):
        self.upgrade(self.store)
        with self.engine.connect() as db:
            raw = db.connection.driver_connection

            def authorize(operation, table, column, database, source):
                if operation == sqlite3.SQLITE_SELECT or (
                        operation == sqlite3.SQLITE_READ and table == 'runtime_schema_version'):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY

            raw.set_authorizer(authorize)
            try:
                self.assertEqual(self.check(self.engine), HEAD)
            finally:
                raw.set_authorizer(None)

    def test_upgrade_status_is_read_only_and_rejects_unknown_revision(self):
        from runtime.config_schema import config_upgrade_required, _version

        self.assertTrue(config_upgrade_required(self.store))
        with self.assertRaisesRegex(RuntimeError, 'initial_config_required'):
            config_upgrade_required(self.store, allow_empty=False)
        self.assertEqual(inspect(self.engine).get_table_names(), [])

        self.install_baseline()
        self.assertTrue(config_upgrade_required(self.store))
        with self.engine.connect() as db:
            self.assertEqual(db.scalar(select(_version.c.version_num)), '0001_runtime_config')

        self.assertEqual(self.upgrade(self.store), HEAD)
        self.assertFalse(config_upgrade_required(self.store))
        with self.engine.begin() as db:
            db.execute(_version.update().values(version_num='9999_future'))
        with self.assertRaisesRegex(RuntimeError, 'config_schema_revision_unknown'):
            config_upgrade_required(self.store)

    def test_matching_unversioned_config_is_adopted_without_rewriting_private_values(self):
        self.install_baseline(versioned=False)
        ciphertext = select(TABLES['model_connections'].c.api_key)
        with self.engine.connect() as db:
            before = db.execute(ciphertext).scalars().all()
        self.assertTrue(before)
        self.assertEqual(self.upgrade(self.store), HEAD)
        with self.engine.connect() as db:
            self.assertEqual(db.execute(ciphertext).scalars().all(), before)

    def test_status_rejects_a_versioned_baseline_missing_a_table(self):
        from runtime.config_schema import config_upgrade_required

        self.install_baseline()
        with self.engine.begin() as db:
            db.exec_driver_sql('DROP TABLE runtime_mcp_server')
        with self.assertRaisesRegex(RuntimeError, 'config_schema_partial'):
            config_upgrade_required(self.store)

    def test_invalid_legacy_json_is_rejected_before_any_version_is_written(self):
        self.install_baseline(versioned=False)
        settings = TABLES['settings']
        with self.engine.begin() as db:
            db.execute(settings.update().where(settings.c.ref == 'runtime').values(value={'oldLimits': {}}))
        with self.assertRaisesRegex(RuntimeError, 'config_schema_data'):
            self.upgrade(self.store)
        self.assertNotIn('runtime_schema_version', inspect(self.engine).get_table_names())
        with self.engine.connect() as db:
            self.assertEqual(db.scalar(select(settings.c.value).where(settings.c.ref == 'runtime')), {'oldLimits': {}})

    def test_partial_tables_and_known_historical_tables_never_start_a_fresh_schema(self):
        for name in ('runtime_skill', 'ccsdk_model_connection', 'scribe_capability', 'runtime_capability_knowledge'):
            with self.subTest(name=name):
                with self.engine.begin() as db:
                    db.exec_driver_sql(f'CREATE TABLE {name} (old_data TEXT)')
                    db.exec_driver_sql(f"INSERT INTO {name} VALUES ('kept')")
                with self.assertRaisesRegex(RuntimeError, 'config_schema'):
                    self.upgrade(self.store)
                self.assertEqual(inspect(self.engine).get_table_names(), [name])
                with self.engine.begin() as db:
                    self.assertEqual(db.exec_driver_sql(f'SELECT old_data FROM {name}').scalar_one(), 'kept')
                    db.exec_driver_sql(f'DROP TABLE {name}')

    def test_table_shape_or_missing_index_prevents_adoption_even_with_no_rows(self):
        mutations = (
            'ALTER TABLE runtime_skill ADD COLUMN legacy_payload JSON',
            'DROP INDEX idx_runtime_knowledge_connection_tenant_enabled',
            ('DROP TABLE runtime_knowledge_purpose',
             'CREATE TABLE runtime_knowledge_purpose '
             '(ref VARCHAR(96) NOT NULL, name VARCHAR(160) NOT NULL, description TEXT NOT NULL)'),
        )
        for statements in mutations:
            with self.subTest(statements=statements):
                self.baseline.create_all(self.engine)
                with self.engine.begin() as db:
                    for statement in ((statements,) if isinstance(statements, str) else statements):
                        db.exec_driver_sql(statement)
                with self.assertRaisesRegex(RuntimeError, 'config_schema'):
                    self.upgrade(self.store)
                self.assertNotIn('runtime_schema_version', inspect(self.engine).get_table_names())
                self.baseline.drop_all(self.engine)

    def test_missing_unique_or_foreign_key_prevents_adoption(self):
        for kind, part in ((UniqueConstraint, 'unique_constraints'), (ForeignKeyConstraint, 'foreign_keys')):
            with self.subTest(constraint=part):
                incomplete = MetaData()
                for item in self.baseline.sorted_tables:
                    item.to_metadata(incomplete)
                model = incomplete.tables['runtime_model']
                model.constraints.remove(next(c for c in model.constraints if isinstance(c, kind)))
                incomplete.create_all(self.engine)
                with self.assertRaisesRegex(RuntimeError, f'runtime_model.{part}'):
                    self.upgrade(self.store)
                self.assertNotIn('runtime_schema_version', inspect(self.engine).get_table_names())
                incomplete.drop_all(self.engine)

    def test_version_marker_on_partial_schema_requires_repair(self):
        self.upgrade(self.store)
        with self.engine.begin() as db:
            db.exec_driver_sql('DROP TABLE runtime_skill')
        with self.assertRaisesRegex(RuntimeError, 'config_schema_partial'):
            self.upgrade(self.store)
        self.assertNotIn('runtime_skill', inspect(self.engine).get_table_names())

    def test_current_marker_keeps_structural_checks_on_repeat_upgrade(self):
        self.upgrade(self.store)
        with self.engine.begin() as db:
            db.exec_driver_sql('DROP INDEX idx_runtime_knowledge_connection_tenant_enabled')
        with self.assertRaisesRegex(RuntimeError, 'config_schema_structure_mismatch'):
            self.upgrade(self.store)

    def test_next_revision_upgrades_ddl_and_json_once(self):
        self.upgrade(self.store)
        self.populate()
        self.check_upgrade_to_new_contract()

    def test_backup_includes_table_names_retired_by_supported_revisions(self):
        from runtime import config_schema
        from types import SimpleNamespace
        with patch.object(config_schema.ScriptDirectory, 'walk_revisions',
                          return_value=[SimpleNamespace(module=SimpleNamespace(retired_tables=('runtime_old_resource',)))]):
            self.assertEqual(config_schema.backup_table_names(),
                             {*metadata.tables, config_schema.VERSION_TABLE, 'runtime_old_resource'})

    def test_unversioned_baseline_can_reach_a_new_required_json_contract(self):
        self.install_baseline(versioned=False)
        self.check_upgrade_to_new_contract()

    def check_upgrade_to_new_contract(self):
        from runtime import config_schema
        from runtime.configuration import validate_stored_configuration
        self.store.save('model_connections', 'probe', {
            'name': 'probe', 'base_url': 'https://example.test', 'api_key': 'private',
            'parameters': {'oldLimit': 17, 'custom': 'preserved'}, 'enabled': True})

        def require_new_contract(rows):
            if type(rows['model_connections']['probe']['parameters'].get('newLimit')) is not int:
                raise ValueError('newLimit_required')
            validate_stored_configuration(rows)

        with self.assertRaisesRegex(ValueError, 'newLimit_required'):
            require_new_contract({'model_connections': {'probe': self.store.get('model_connections', 'probe')}})
        with TemporaryDirectory() as directory:
            scripts = Path(directory) / 'revisions'
            copytree(config_schema.MIGRATION_DIRECTORY, scripts)
            (scripts / 'versions' / 'test_next.py').write_text(dedent(f"""\
                from alembic import op
                import sqlalchemy as sa
                revision = '0002_test_change'
                down_revision = '{HEAD}'

                def upgrade():
                    op.add_column('runtime_model_connection', sa.Column('migrated_limit', sa.Integer()))
                    table = sa.table('runtime_model_connection', sa.column('ref'), sa.column('parameters', sa.JSON()),
                                     sa.column('migrated_limit', sa.Integer()))
                    db = op.get_bind()
                    query = sa.select(table.c.ref, table.c.parameters).where(table.c.ref == 'probe')
                    for ref, data in db.execute(query).all():
                        limit = data.pop('oldLimit')
                        data['newLimit'] = limit
                        db.execute(table.update().where(table.c.ref == ref).values(parameters=data, migrated_limit=limit))
                """), encoding='utf-8')
            future_metadata = MetaData()
            for table in metadata.sorted_tables:
                table.to_metadata(future_metadata)
            future_metadata.tables['runtime_model_connection'].append_column(Column('migrated_limit', Integer))
            with patch.object(config_schema, 'MIGRATION_DIRECTORY', scripts), patch('runtime.config_store.metadata', future_metadata):
                with self.assertRaisesRegex(RuntimeError, f'current=({HEAD}|unversioned) target=0002_test_change'):
                    self.check(self.engine)
                with patch.object(config_schema, 'validate_stored_configuration', side_effect=ValueError('v2_invalid')):
                    with self.assertRaisesRegex(RuntimeError, 'config_schema_data_incompatible'):
                        self.upgrade(self.store)
                self.assertNotIn('migrated_limit', [c['name'] for c in inspect(self.engine).get_columns(
                    'runtime_model_connection')])
                self.assertIn('oldLimit', self.store.get('model_connections', 'probe')['parameters'])
                with patch.object(config_schema, 'validate_stored_configuration', require_new_contract):
                    self.assertEqual(self.upgrade(self.store), '0002_test_change')
                    self.assertEqual(self.upgrade(self.store), '0002_test_change')
                self.assertEqual(self.check(self.engine), '0002_test_change')
        with self.engine.connect() as db:
            self.assertEqual(db.exec_driver_sql(
                "SELECT migrated_limit FROM runtime_model_connection WHERE ref='probe'").scalar_one(), 17)
        self.assertEqual(self.store.get('model_connections', 'probe')['parameters'], {'newLimit': 17, 'custom': 'preserved'})

    def test_unknown_or_empty_revision_is_never_overwritten(self):
        self.upgrade(self.store)
        oversized = 'untrusted_' * 64
        for statement, expected in (
                ("UPDATE runtime_schema_version SET version_num='other_release'", ['other_release']),
                (f"UPDATE runtime_schema_version SET version_num='{oversized}'", [oversized]),
                ('DELETE FROM runtime_schema_version', [])):
            with self.subTest(statement=statement):
                with self.engine.begin() as db:
                    db.exec_driver_sql(statement)
                for action, argument in ((self.check, self.engine), (self.upgrade, self.store)):
                    with self.assertRaisesRegex(RuntimeError, f'current=(unknown|empty) target={HEAD}') as raised:
                        action(argument)
                    self.assertNotIn('other_release', str(raised.exception))
                    self.assertNotIn('untrusted_', str(raised.exception))
                with self.engine.connect() as db:
                    self.assertEqual(db.exec_driver_sql('SELECT version_num FROM runtime_schema_version').scalars().all(),
                                     expected)
