"""单副本镜像发布。预检允许支持的升级，写操作只在正式容器取得运行卷后执行。"""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import threading

from runtime.application_config import install_application
from runtime.config_schema import config_upgrade_required, upgrade_config_database
from runtime.deployment_config import initialize_deployment
from runtime.initial_config import initialize_configuration
from runtime.run_schema import run_upgrade_required, upgrade_run_database
from runtime.startup_handles import track_startup_database_handles
from storage_backup import BACKUP_ROOT, _mounts, _sync, backup_storage, restore_storage, rotate_auto_backups


VOLUME = Path('/app/.scribe-runs')
VOLUME_NAME = 'ccsdk-runtime-data'
AUTO_BACKUP_KEEP = 2
# Docker 自动重启沿用容器层；下一次部署的新容器可在配置修正后重试。
FAILED_START = Path('/tmp/ccsdk-startup-rolled-back')


def upgrade_storage(document, store, initial=None):
    run_db = document['server']['run-db']
    revision = upgrade_config_database(store, run_db=run_db)
    initialize_configuration(store, initial)
    return revision, upgrade_run_database(run_db)


def pending_marker(volume):
    root = volume / BACKUP_ROOT
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError('storage_backup_location_invalid')
    return root / 'pending'


def require_recovered(volume):
    marker = pending_marker(volume)
    if os.path.lexists(marker):
        raise RuntimeError(f'storage_migration_interrupted: 请停服并用迁移镜像恢复 {marker} 指向的备份')


def _run_database(document, volume):
    target = Path(document['server']['run-db']).resolve()
    if volume not in target.parents:
        raise ValueError('configured_run_database_outside_volume')
    if target.is_relative_to(volume / BACKUP_ROOT):
        raise ValueError('configured_run_database_inside_backup_root')
    return target


def _schedule_auto_backup_rotation(root):
    """HTTP 就绪后再校验和淘汰旧整卷快照，避免启动期读取大归档。"""
    def rotate():
        try:
            rotate_auto_backups(root, keep=AUTO_BACKUP_KEEP, verify_legacy=True)
        except Exception as error:
            print(f'storage_backup_rotation_failed: {type(error).__name__}', file=sys.stderr, flush=True)

    try:
        threading.Thread(target=rotate, daemon=True, name='storage-backup-rotation').start()
    except Exception as error:
        print(f'storage_backup_rotation_schedule_failed: {type(error).__name__}', file=sys.stderr, flush=True)


def preflight(document, store, volume):
    config_pending = config_upgrade_required(store, allow_empty=False)
    if not config_pending:
        install_application(document)
        initialize_deployment()
    run_db = _run_database(document, volume)
    run_pending = False
    if volume in _mounts():
        require_recovered(volume)
        run_pending = run_upgrade_required(run_db)
    else:
        print('RunStore will be checked on the mounted data volume at startup.')
    if config_pending or run_pending:
        print('Database migration is required and will run before Runtime startup.')
    else:
        print('Deployment preflight passed.')


@contextmanager
def lock_volume(volume):
    import fcntl

    if volume not in _mounts():
        raise ValueError('storage_volume_mount_invalid')
    # 锁住挂载目录本身。容器退出释放，与 tar 原位还原的卷内文件无关。
    descriptor = os.open(volume, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('storage_volume_in_use') from None
        yield
    finally:
        os.close(descriptor)


def restore_startup_backup(database, volume, backup, *, volume_name, run_db=None):
    marker = pending_marker(volume)
    if os.path.lexists(marker) or backup == marker:
        if not marker.is_symlink():
            raise RuntimeError('storage_migration_backup_mismatch')
        name = marker.readlink()
        if len(name.parts) != 1 or not name.name.startswith('auto.'):
            raise RuntimeError('storage_migration_backup_mismatch')
        pending = marker.parent / name
        if backup != marker and backup != pending:
            raise RuntimeError('storage_migration_backup_mismatch')
        backup = pending
    restore_storage(database, volume, backup, volume_name=volume_name, run_db=run_db)
    if marker.is_symlink():
        marker.unlink()
        _sync(marker.parent)


@contextmanager
def startup_storage(document, store, volume):
    """就绪前失败则同锁恢复，服务接收请求后保留快照供人工回滚。"""
    with lock_volume(volume):
        require_recovered(volume)
        if FAILED_START.exists():
            raise RuntimeError('storage_migration_rolled_back: 请修正启动错误后重新部署')
        run_db = _run_database(document, volume)
        config_pending = config_upgrade_required(store, allow_empty=False)
        run_pending = run_upgrade_required(run_db)
        needs_upgrade = config_pending or run_pending
        marker = pending_marker(volume)
        keep = AUTO_BACKUP_KEEP - 1 if needs_upgrade else AUTO_BACKUP_KEEP
        try:
            rotate_auto_backups(marker.parent, keep=keep, verify_legacy=False)
        except OSError as error:
            print(f'storage_backup_rotation_failed: {error.strerror}', file=sys.stderr, flush=True)
        serving = False

        def ready():
            nonlocal serving
            serving = True
            if os.path.lexists(marker):
                marker.unlink()
                _sync(marker.parent)
            _schedule_auto_backup_rotation(marker.parent)

        if not needs_upgrade:
            yield ready
            return

        marker.parent.mkdir(mode=0o700, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix='auto.', dir=marker.parent))
        database = document['config-database']
        print('Backing up MySQL configuration and SQLite before storage migration.', flush=True)
        try:
            backup_storage(database, volume, backup, volume_name=VOLUME_NAME, run_db=run_db)
        except Exception:
            if not any(backup.iterdir()):
                backup.rmdir()
            raise
        marker.symlink_to(backup.name, target_is_directory=True)
        _sync(marker.parent)
        _sync(volume)
        print(f'Paired storage backup ready: {backup}', flush=True)
        with track_startup_database_handles() as handles:
            try:
                revision, version = upgrade_storage(document, store)
                print(f'Storage migrated: MySQL {revision}, SQLite {version}', flush=True)
                yield ready
                if not serving:
                    raise RuntimeError('runtime_startup_failed')
            except BaseException:
                if not serving:
                    try:
                        # ASGI 导入失败也须关闭已登记的 SQLite，避免旧连接删掉恢复后的 WAL。
                        handles.close()
                        restore_startup_backup(database, volume, backup, volume_name=VOLUME_NAME, run_db=run_db)
                    except Exception:
                        raise RuntimeError(f'storage_migration_restore_failed: paired backup at {backup}') from None
                    FAILED_START.touch(mode=0o600)
                    print('Startup failed before serving. Paired storage backup restored.', flush=True)
                raise
