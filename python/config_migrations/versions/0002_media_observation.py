"""将生图凭据移到模型连接，并将旧观测日志归入运行数据目录。"""
from contextlib import closing
from itertools import zip_longest
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from alembic import op
import sqlalchemy as sa

revision = '0002_media_observation'
down_revision = '0001_runtime_config'

settings = sa.table('runtime_setting', sa.column('ref'), sa.column('value', sa.JSON), sa.column('secrets'))
connections = sa.table('runtime_model_connection', sa.column('ref'), sa.column('name'), sa.column('base_url'),
                       sa.column('api_key'), sa.column('parameters', sa.JSON), sa.column('enabled', sa.Boolean))


def _image_provider(db, base_url, api_key, enabled, attrs):
    candidates = sa.select(connections).where(connections.c.base_url == base_url).order_by(
        connections.c.enabled.desc(), connections.c.ref)
    for row in db.execute(candidates).mappings():
        if (row['base_url'] == base_url and (row['enabled'] or not enabled)
                and attrs['decrypt'](row['api_key']) == api_key):
            return row['ref']
    ref = 'image-service'
    suffix = 1
    while db.scalar(sa.select(connections.c.ref).where(connections.c.ref == ref)) is not None:
        suffix += 1
        ref = f'image-service-{suffix}'
    db.execute(connections.insert().values(ref=ref, name='生图服务', base_url=base_url,
               api_key=attrs['encrypt'](api_key), parameters={}, enabled=True))
    return ref


def _upgrade_images(db, row, attrs):
    value, encrypted = row
    secrets = attrs['decrypt'](encrypted) if encrypted is not None else {}
    if (not isinstance(value, dict) or value.keys() - {'enabled', 'baseUrl', 'model'}
            or not isinstance(secrets, dict) or secrets.keys() - {'apiKey'}):
        raise RuntimeError('config_schema_data_incompatible: 请核对旧版生图设置')
    enabled = value.get('enabled', True)
    base_url, api_key = value.get('baseUrl'), secrets.get('apiKey')
    updated = {'enabled': enabled}
    if value.get('model'):
        updated['model'] = value['model']
    if base_url or api_key or enabled:
        if not base_url or not api_key:
            # 停用的旧草稿也可能含客户凭据，升级不能悄悄丢弃它。
            raise RuntimeError('image_connection_incomplete: 请先补齐旧生图地址和密钥，或清除停用的草稿')
        updated['connectionRef'] = _image_provider(db, base_url, api_key, enabled, attrs)
    db.execute(settings.update().where(settings.c.ref == 'images').values(value=updated, secrets=None))


def _copy_observations(storage, root, target):
    legacy_default = root / '.scribe-runs' / 'observation.sqlite'
    source = (root / storage).resolve()
    if source == target.resolve():
        return
    if not source.exists():
        if source == legacy_default.resolve():
            return  # 观测从未启用时，默认库尚未创建。
        raise RuntimeError('observation_source_missing: 请让升级进程能读取原观测库及其 WAL 后重试')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as old:
        if not old.execute("SELECT value FROM meta WHERE key='epoch'").fetchone():
            raise RuntimeError('observation_source_invalid')
        old.execute('SELECT seq, at, body FROM records LIMIT 0')
        if target.exists():
            # 文件复制和 MySQL 提交不能共用事务。只接管上次完整复制的同一份日志。
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as existing:
                if all(a == b for a, b in zip_longest(old.iterdump(), existing.iterdump())):
                    return
            raise RuntimeError('observation_target_conflict: 新旧观测库内容不同，请核对并保留两份文件')
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as directory:
            staged = Path(directory) / target.name
            with closing(sqlite3.connect(staged)) as new:
                old.backup(new)  # 包含已提交的 WAL、epoch 和 AUTOINCREMENT 游标。
            staged.replace(target)


def upgrade():
    db = op.get_bind()
    attrs = op.get_context().config.attributes
    images = db.execute(sa.select(settings.c.value, settings.c.secrets).where(settings.c.ref == 'images')).one_or_none()
    if images is not None:
        _upgrade_images(db, images, attrs)
    runtime = db.scalar(sa.select(settings.c.value).where(settings.c.ref == 'runtime'))
    if runtime is not None:
        observation = runtime.get('observability', {})
        storage = observation.pop('storage', None)
        if not isinstance(storage, str) or not storage.strip():
            raise RuntimeError('config_schema_data_incompatible: 请核对旧版观测库路径')
        _copy_observations(storage, attrs['project_root'], attrs['observation_path'])
        db.execute(settings.update().where(settings.c.ref == 'runtime').values(value=runtime))


def downgrade():
    raise RuntimeError('config_schema_restore_backup_required')
