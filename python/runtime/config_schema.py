"""配置库只由维护入口升级。启动检查只读本产品的 Alembic 版本。"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import re

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Column, MetaData, String, Table, UniqueConstraint, func, inspect, select
from sqlalchemy.exc import DBAPIError

from runtime.configuration import validate_stored_configuration
from runtime.observability import observation_database_path


MIGRATION_DIRECTORY = Path(__file__).resolve().parents[1] / 'config_migrations'
PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASELINE_REVISION = '0001_runtime_config'
VERSION_TABLE = 'runtime_schema_version'
_version = Table(VERSION_TABLE, MetaData(), Column('version_num', String(32), primary_key=True))

# 只识别本项目真实使用过的名称，共享库中的其他表不会参与校验或迁移。
_old_suffixes = ('model_connection', 'skill', 'database_connection', 'mcp_server', 'setting', 'capability',
                 'capability_skill', 'capability_database', 'capability_mcp')
_legacy_names = {prefix + suffix for prefix in ('scribe_', 'ccsdk_') for suffix in _old_suffixes}
_legacy_names.update({'ccsdk_model', 'runtime_capability_knowledge'})


def _alembic_config():
    config = Config()
    config.set_main_option('script_location', str(MIGRATION_DIRECTORY).replace('%', '%%'))
    return config


def backup_table_names():
    """新镜像也要能备份其升级步骤即将删除或改名的旧表。"""
    from runtime.config_store import metadata
    names = {*metadata.tables, VERSION_TABLE}
    for revision in ScriptDirectory.from_config(_alembic_config()).walk_revisions():
        names.update(getattr(revision.module, 'retired_tables', ()))
    return names


def _type_name(column_type, dialect):
    name = column_type.compile(dialect=dialect).upper()
    if dialect.name == 'mysql':
        # MySQL 将 BOOL 回显为 TINYINT(1)，旧版还会回显普通整数的展示宽度。
        if name == 'TINYINT(1)':
            return 'BOOL'
        return re.sub(r'^INTEGER\(\d+\)', 'INTEGER', name)
    return name


def _action(value):
    return 'RESTRICT' if value in (None, 'NO ACTION') else value


def _matches_column_type(actual, expected, dialect, table_options):
    # MySQL 有时把继承自表的字符集和排序规则也回显到列。只消去与表默认值相同的属性。
    if table_options and isinstance(actual, String) and isinstance(expected, String):
        actual = actual.copy()
        for attr, option in (('charset', 'mysql_default charset'), ('collation', 'mysql_collate')):
            value = getattr(actual, attr, None)
            if value and not getattr(expected, attr, None) and value.lower() == table_options.get(option, '').lower():
                setattr(actual, attr, None)
    return _type_name(actual, dialect) == _type_name(expected, dialect)


def _check_structure(db, expected):
    """基线与版本表无列默认值、生成列或 CHECK；按表核对，不沿外键反射其他表。"""
    inspector = inspect(db)
    for table in expected.tables.values():
        def mismatch(part):
            raise RuntimeError(f'config_schema_structure_mismatch: {table.name}.{part}')

        columns = {column['name']: column for column in inspector.get_columns(table.name)}
        options = inspector.get_table_options(table.name) if db.dialect.name == 'mysql' else {}
        if set(columns) != set(table.c.keys()):
            mismatch('columns')
        for column in table.c:
            actual = columns[column.name]
            if (actual['nullable'] != column.nullable
                    or not _matches_column_type(actual['type'], column.type, db.dialect, options)
                    or actual.get('default') is not None or actual.get('computed') or actual.get('identity')
                    or actual.get('autoincrement') is True):
                mismatch(column.name)
        primary_columns = inspector.get_pk_constraint(table.name)['constrained_columns']
        if list(primary_columns) != list(table.primary_key.columns.keys()):
            mismatch('primary_key')
        uniques = inspector.get_unique_constraints(table.name)
        expected_unique = {tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)}
        if {tuple(c['column_names']) for c in uniques} != expected_unique:
            mismatch('unique_constraints')
        foreign = inspector.get_foreign_keys(table.name)
        actual_foreign = set()
        for fk in foreign:
            options = fk['options']
            if options.keys() - {'ondelete', 'onupdate'}:
                mismatch('foreign_keys')
            schema = fk['referred_schema']
            if schema == db.dialect.default_schema_name:
                schema = None
            actual_foreign.add((tuple(fk['constrained_columns']), schema, fk['referred_table'],
                                tuple(fk['referred_columns']), _action(options.get('ondelete')),
                                _action(options.get('onupdate'))))
        expected_foreign = {
            (tuple(fk.column_keys), fk.referred_table.schema, fk.referred_table.name,
             tuple(element.column.name for element in fk.elements), _action(fk.ondelete), _action(fk.onupdate))
            for fk in table.foreign_key_constraints}
        if actual_foreign != expected_foreign:
            mismatch('foreign_keys')
        if inspector.get_check_constraints(table.name):
            mismatch('check_constraints')

        indexes = set()
        duplicates = {uc['duplicates_index'] for uc in uniques if uc.get('duplicates_index')}
        implicit = {(name, tuple(fk['constrained_columns'])) for fk in foreign
                    for name in (fk['name'], fk['constrained_columns'][0])}
        for idx in inspector.get_indexes(table.name):
            name, keys = idx['name'], tuple(idx['column_names'])
            if idx.get('dialect_options') or idx.get('column_sorting'):
                mismatch('indexes')
            if name in duplicates or (db.dialect.name == 'mysql' and not idx['unique'] and (name, keys) in implicit):
                continue
            indexes.add((name, keys, bool(idx['unique'])))
        if indexes != {(idx.name, tuple(idx.columns.keys()), idx.unique) for idx in table.indexes}:
            mismatch('indexes')


def _head(scripts):
    revision = scripts.get_current_head()
    if not revision or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', revision):
        raise RuntimeError('config_schema_package_invalid')
    return revision


def _known_revision(scripts, revision):
    return (isinstance(revision, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,32}', revision) is not None
            and any(script.revision == revision for script in scripts.walk_revisions()))


def _read_revision(db, head):
    try:
        versions = db.execute(select(_version.c.version_num).limit(2)).scalars().all()
    except DBAPIError as error:
        cause = error.orig.args[0] if error.orig.args else None
        if cause in (1146, 'no such table: ' + VERSION_TABLE):
            raise RuntimeError(f'config_schema_unversioned: current=unversioned target={head}，请先运行配置库升级') from None
        raise RuntimeError(f'config_schema_unreadable: current=unreadable target={head}，请核对版本表和读取权限') from None
    if len(versions) != 1:
        state = 'multiple' if versions else 'empty'
        raise RuntimeError(f'config_schema_revision_invalid: current={state} target={head}，请核对备份')
    return versions[0]


def check_config_database(engine):
    """启动只需版本表的 SELECT 权限；外部或过长的标记不进入错误信息。"""
    scripts = ScriptDirectory.from_config(_alembic_config())
    head = _head(scripts)
    with engine.connect() as db:
        current = _read_revision(db, head)
        if current != head:
            label = current if _known_revision(scripts, current) else 'unknown'
            raise RuntimeError(f'config_schema_revision_mismatch: current={label} target={head}，请核对镜像并运行配置库升级')
    return head


def config_upgrade_required(store):
    """只读判断已知配置库是否落后于当前制品；不接管未知结构或 revision。"""
    scripts = ScriptDirectory.from_config(_alembic_config())
    head = _head(scripts)
    baseline_revision = scripts.get_revision(BASELINE_REVISION).module
    baseline = baseline_revision.schema
    head_path = {revision.revision for revision in scripts.iterate_revisions(head, 'base')}
    with store.engine.connect() as db:
        inspector = inspect(db)
        tables = set(inspector.get_table_names())
        views = set(inspector.get_view_names())
        if VERSION_TABLE not in tables:
            if (tables | views) & _legacy_names:
                raise RuntimeError('config_schema_legacy_unsupported: 请先核对旧配置库结构')
            if views & (baseline.tables.keys() | {VERSION_TABLE}):
                raise RuntimeError('config_schema_table_conflict: 配置表名称已被视图占用')
            product_tables = tables & baseline.tables.keys()
            if not product_tables:
                return True
            if baseline.tables.keys() - tables:
                raise RuntimeError('config_schema_partial: 配置表不完整，请先核对备份')
            _check_structure(db, baseline)
            _check_existing_data(store, db, baseline_revision)
            return True

        _check_structure(db, _version.metadata)
        current = _read_revision(db, head)
        if not _known_revision(scripts, current) or current not in head_path:
            raise RuntimeError(f'config_schema_revision_unknown: current=unknown target={head}，请核对镜像或备份')
        return current != head


@contextmanager
def _migration_lock(db):
    if db.dialect.name != 'mysql':
        yield
        return
    # MySQL DDL 会隐式提交；连接级锁覆盖所有 revision 及最终版本记录的提交。
    name = 'ccsdk.config.' + sha256(db.engine.url.database.lower().encode()).hexdigest()[:48]
    acquired = db.scalar(select(func.get_lock(name, 30)))
    db.commit()
    if acquired != 1:
        raise RuntimeError('config_schema_upgrade_busy')
    try:
        yield
    finally:
        try:
            if db.scalar(select(func.release_lock(name))) != 1:
                raise RuntimeError('config_schema_lock_lost')
        except Exception:
            db.invalidate()
            raise


def _check_existing_data(store, db, legacy_revision=None):
    try:
        if legacy_revision is not None:
            legacy_revision.check_unversioned_data(db, store._decrypt)
            return
        rows = store._load(db)
        if any(rows.values()):
            validate_stored_configuration(rows)
    except Exception:
        # 旧 JSON、加密密钥或关联不匹配时，异常可能含租户值，不能透传。
        raise RuntimeError('config_schema_data_incompatible: 请核对加密密钥、JSON 配置和关联后重试') from None


def _prepare_revision(store, db, config, scripts, head):
    baseline_revision = scripts.get_revision(BASELINE_REVISION).module
    baseline = baseline_revision.schema
    inspector = inspect(db)
    tables = set(inspector.get_table_names())
    views = set(inspector.get_view_names())
    if (tables | views) & _legacy_names:
        raise RuntimeError('config_schema_legacy_unsupported: 存在已知旧配置表，请先核对备份和旧版本迁移方案')
    if views & (baseline.tables.keys() | {VERSION_TABLE}):
        raise RuntimeError('config_schema_table_conflict: 配置表名称已被视图占用')
    current = None
    if VERSION_TABLE in tables:
        _check_structure(db, _version.metadata)
        current = _read_revision(db, head)
        if not _known_revision(scripts, current):
            raise RuntimeError(f'config_schema_revision_unknown: current=unknown target={head}，请核对镜像或备份')
    if current == head:
        from runtime.config_store import metadata as expected
    elif current == BASELINE_REVISION or (current is None and tables & baseline.tables.keys()):
        expected = baseline
    else:
        return current
    if expected.tables.keys() - tables:
        raise RuntimeError('config_schema_partial: 配置表不完整，请核对备份后恢复')
    _check_structure(db, expected)
    if current is None:
        _check_existing_data(store, db, baseline_revision if head != BASELINE_REVISION else None)
        command.stamp(config, BASELINE_REVISION)
        return BASELINE_REVISION
    return current


def upgrade_config_database(store, *, run_db):
    """初始化或逐 revision 升级；只有完整且可验证的无版本基线可以接管。"""
    config = _alembic_config()
    scripts = ScriptDirectory.from_config(config)
    head = _head(scripts)
    observation_path = observation_database_path(run_db)
    if observation_path == ':memory:':
        raise ValueError('配置升级需要持久的运行库路径')
    with store.engine.connect() as db, _migration_lock(db):
        config.attributes.update(connection=db, encrypt=store._encrypt, decrypt=store._decrypt,
                                 project_root=PROJECT_ROOT, observation_path=observation_path)
        with db.begin():
            if db.dialect.name == 'sqlite':
                db.exec_driver_sql('BEGIN IMMEDIATE')
            current = _prepare_revision(store, db, config, scripts, head)
        # MySQL 建版本表会隐式提交。先提交已验收的基线标记，转换失败后仍可从基线重试。
        if current == head:
            return head
        with db.begin():
            if db.dialect.name == 'sqlite':
                db.exec_driver_sql('BEGIN IMMEDIATE')
            command.upgrade(config, 'head')
            if head != BASELINE_REVISION:
                # 结构和新字段都按目标版本核对，防止中间版本的表结构漂移带入新版本。
                from runtime.config_store import metadata
                _check_structure(db, metadata)
                _check_existing_data(store, db)
            if _read_revision(db, head) != head:
                raise RuntimeError(f'config_schema_upgrade_incomplete: target={head}')
    return head
