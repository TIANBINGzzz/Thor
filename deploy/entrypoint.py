"""交付镜像的预检、存储维护和单副本 Runtime 启动入口。"""

import argparse
from contextlib import nullcontext
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))


def maintain(args):
    from image_startup import VOLUME, _run_database, lock_volume, require_recovered, restore_startup_backup, upgrade_storage
    from runtime.application_config import IN_RUNTIME_IMAGE, load_application
    from runtime.config_store import configure_store
    from storage_backup import BACKUP_ROOT, backup_storage, restore_storage

    document = load_application(args.application)
    database = document['config-database']
    volume = VOLUME if IN_RUNTIME_IMAGE else Path('.scribe-runs').resolve()
    if IN_RUNTIME_IMAGE or args.action != 'upgrade':
        if volume not in Path(document['server']['run-db']).resolve().parents:
            raise ValueError('configured_run_database_outside_volume')
    run_db = _run_database(document, volume) if IN_RUNTIME_IMAGE else Path(document['server']['run-db']).resolve()
    with lock_volume(volume) if IN_RUNTIME_IMAGE else nullcontext():
        if args.action == 'restore' and Path(args.directory).parent == volume / BACKUP_ROOT:
            restore_startup_backup(database, volume, Path(args.directory), volume_name=args.volume_name,
                                   run_db=run_db)
            return
        if IN_RUNTIME_IMAGE:
            require_recovered(volume)
        if args.action == 'upgrade':
            payload = sys.stdin.read()
            initial = None
            if payload.strip():
                maintenance = json.loads(payload)
                if not isinstance(maintenance, dict) or maintenance.keys() - {'initial'}:
                    raise ValueError('upgrade_input_fields_invalid')
                initial = maintenance.get('initial')
            revision, version = upgrade_storage(document, configure_store(database), initial)
            print(f'MySQL {revision}, SQLite {version}')
        else:
            operation = backup_storage if args.action == 'backup' else restore_storage
            if args.action == 'restore':
                operation(database, volume, Path(args.directory), volume_name=args.volume_name, run_db=run_db)
            else:
                operation(database, volume, Path(args.directory), volume_name=args.volume_name)


def serve(ready=None):
    import uvicorn
    from runtime.application_config import application_settings

    settings = application_settings()['server']
    options = {'host': settings['host'], 'port': settings['port'], 'workers': 1}
    if ready is None:
        uvicorn.run('server:app', **options)
        return

    class MigratedServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started and not self.should_exit:
                ready()  # ASGI 启动和 HTTP 端口绑定均已成功。

    MigratedServer(uvicorn.Config('server:app', **options)).run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--check', action='store_true', help='只读检查本次部署可用的配置和存储')
    checks.add_argument('--migration-status', action='store_true', help='只读判定数据库是否需要升级')
    commands = parser.add_subparsers(dest='action')
    for name in ('upgrade', 'backup', 'restore'):
        action = commands.add_parser(name)
        action.add_argument('--application', type=Path, help='私有启动 YAML 路径')
        if name != 'upgrade':
            action.add_argument('directory', help='维护窗口备份目录')
            action.add_argument('--volume-name', required=True)
    args = parser.parse_args()
    if args.action:
        if args.check or args.migration_status:
            parser.error('read-only checks cannot be combined with a maintenance operation')
        maintain(args)
        return

    from runtime.application_config import IN_RUNTIME_IMAGE, load_application
    from runtime.config_store import configure_store
    from runtime.bootstrap import initialize_runtime, initialize_runtime_from_store

    if args.migration_status or IN_RUNTIME_IMAGE:
        from image_startup import VOLUME, preflight, require_recovered, startup_storage
        from runtime.config_schema import config_upgrade_required
        from runtime.run_schema import run_upgrade_required

        document = load_application()
        store = configure_store(document['config-database'])
        if args.migration_status:
            if IN_RUNTIME_IMAGE:
                require_recovered(VOLUME)
            config_pending = config_upgrade_required(store)
            run_pending = run_upgrade_required(document['server']['run-db'])
            print('upgrade-required' if config_pending or run_pending else 'up-to-date')
        elif args.check:
            preflight(document, store, VOLUME)
        else:
            with startup_storage(document, store, VOLUME) as ready:
                initialize_runtime_from_store(document, store)
                serve(ready)
        return

    initialize_runtime()
    if args.check:
        print('Deployment environment check passed.')
    else:
        serve()


if __name__ == '__main__':
    from sqlalchemy.exc import SQLAlchemyError
    from cryptography.fernet import InvalidToken
    try:
        main()
    except (SQLAlchemyError, InvalidToken, sqlite3.Error) as error:
        # 驱动异常可能包含连接细节或参数，只显示错误类型和数据库错误号。
        origin = getattr(error, 'orig', None)
        code = origin.args[0] if origin and origin.args and isinstance(origin.args[0], int) else ''
        raise SystemExit(f'Storage operation failed: {type(error).__name__} {code}') from None
    except (ValueError, RuntimeError, OSError) as error:
        raise SystemExit(str(error)) from None
