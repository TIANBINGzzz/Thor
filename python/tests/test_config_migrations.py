"""在隔离库上核验配置迁移、无版本库接管和只读启动检查。"""
import sqlite3
import unittest
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest.mock import patch

from cryptography.fernet import Fernet
from sqlalchemy import ForeignKeyConstraint, MetaData, UniqueConstraint, create_engine, inspect, select

from runtime.config_store import ConfigStore, TABLES, metadata
from tests.deployment_fixtures import configuration_rows


class ConfigMigrationTests(unittest.TestCase):
    def setUp(self):
        from runtime.config_schema import check_config_database, upgrade_config_database
        self.check = check_config_database
        self.upgrade = upgrade_config_database
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        self.store = ConfigStore(self.engine, Fernet.generate_key().decode())

    def populate(self):
        rows = configuration_rows()
        for resource in ('model_connections', 'models', 'skills', 'database_connections',
                         'mcp_servers', 'settings', 'capabilities'):
            for ref, value in rows[resource].items():
                self.store.save(resource, ref, value)

    def test_fresh_install_and_repeat_preserve_unrelated_tables_and_rows(self):
        with self.engine.begin() as db:
            db.exec_driver_sql('CREATE TABLE ccsdk_customer_orders (id INTEGER PRIMARY KEY)')
            db.exec_driver_sql('INSERT INTO ccsdk_customer_orders VALUES (42)')
        with self.assertRaisesRegex(RuntimeError, 'config_schema'):
            self.check(self.engine)
        self.assertEqual(inspect(self.engine).get_table_names(), ['ccsdk_customer_orders'])
        self.assertEqual(self.upgrade(self.store), '0001_runtime_config')
        self.assertEqual(set(inspect(self.engine).get_table_names()),
                         {*metadata.tables, 'runtime_schema_version', 'ccsdk_customer_orders'})
        self.assertEqual(self.upgrade(self.store), '0001_runtime_config')
        with self.engine.begin() as db:
            db.exec_driver_sql('PRAGMA query_only = 1')
            self.assertEqual(db.exec_driver_sql('SELECT id FROM ccsdk_customer_orders').scalar_one(), 42)
            self.assertEqual(db.exec_driver_sql('SELECT version_num FROM runtime_schema_version').scalars().all(),
                             ['0001_runtime_config'])
        self.assertEqual(self.check(self.engine), '0001_runtime_config')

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
                self.assertEqual(self.check(self.engine), '0001_runtime_config')
            finally:
                raw.set_authorizer(None)

    def test_matching_unversioned_config_is_adopted_without_rewriting_private_values(self):
        metadata.create_all(self.engine)
        self.populate()
        ciphertext = select(TABLES['model_connections'].c.api_key)
        with self.engine.connect() as db:
            before = db.execute(ciphertext).scalars().all()
        self.assertTrue(before)
        self.assertEqual(self.upgrade(self.store), '0001_runtime_config')
        with self.engine.connect() as db:
            self.assertEqual(db.execute(ciphertext).scalars().all(), before)

    def test_invalid_legacy_json_is_rejected_before_any_version_is_written(self):
        metadata.create_all(self.engine)
        self.populate()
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
                metadata.create_all(self.engine)
                with self.engine.begin() as db:
                    for statement in ((statements,) if isinstance(statements, str) else statements):
                        db.exec_driver_sql(statement)
                with self.assertRaisesRegex(RuntimeError, 'config_schema'):
                    self.upgrade(self.store)
                self.assertNotIn('runtime_schema_version', inspect(self.engine).get_table_names())
                metadata.drop_all(self.engine)

    def test_missing_unique_or_foreign_key_prevents_adoption(self):
        for kind, part in ((UniqueConstraint, 'unique_constraints'), (ForeignKeyConstraint, 'foreign_keys')):
            with self.subTest(constraint=part):
                incomplete = MetaData()
                for item in metadata.sorted_tables:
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

    def test_next_revision_upgrades_ddl_and_json_once(self):
        self.upgrade(self.store)
        self.check_upgrade_to_new_contract()

    def test_backup_includes_table_names_retired_by_supported_revisions(self):
        from runtime import config_schema
        from types import SimpleNamespace
        with patch.object(config_schema.ScriptDirectory, 'walk_revisions',
                          return_value=[SimpleNamespace(module=SimpleNamespace(retired_tables=('runtime_old_resource',)))]):
            self.assertEqual(config_schema.backup_table_names(),
                             {*metadata.tables, config_schema.VERSION_TABLE, 'runtime_old_resource'})

    def test_unversioned_baseline_can_reach_a_new_required_json_contract(self):
        metadata.create_all(self.engine)
        self.check_upgrade_to_new_contract()

    def check_upgrade_to_new_contract(self):
        from runtime import config_schema
        from runtime.configuration import validate_stored_configuration
        self.populate()
        self.store.save('model_connections', 'probe', {
            'name': 'probe', 'base_url': 'https://example.test', 'api_key': 'private',
            'parameters': {'oldLimit': 17, 'custom': 'preserved'}, 'enabled': True})

        def require_new_contract(rows):
            validate_stored_configuration(rows)
            if type(rows['model_connections']['probe']['parameters'].get('newLimit')) is not int:
                raise ValueError('newLimit_required')

        with self.assertRaisesRegex(ValueError, 'newLimit_required'):
            require_new_contract(self.store.load())
        with TemporaryDirectory() as directory:
            scripts = Path(directory) / 'revisions'
            copytree(config_schema.MIGRATION_DIRECTORY, scripts)
            (scripts / 'versions' / 'test_next.py').write_text(dedent("""\
                from alembic import op
                import sqlalchemy as sa
                revision = '0002_test_change'
                down_revision = '0001_runtime_config'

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
            with patch.object(config_schema, 'MIGRATION_DIRECTORY', scripts):
                with self.assertRaisesRegex(RuntimeError, 'current=(0001_runtime_config|unversioned) target=0002_test_change'):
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
                    with self.assertRaisesRegex(RuntimeError, 'current=(unknown|empty) target=0001_runtime_config') as raised:
                        action(argument)
                    self.assertNotIn('other_release', str(raised.exception))
                    self.assertNotIn('untrusted_', str(raised.exception))
                with self.engine.connect() as db:
                    self.assertEqual(db.exec_driver_sql('SELECT version_num FROM runtime_schema_version').scalars().all(),
                                     expected)
