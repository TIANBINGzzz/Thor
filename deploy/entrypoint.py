"""启动或校验 Runtime；显式维护命令在读取运行配置之前分派。"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))


def maintain(args):
    from runtime.application_config import load_application
    from runtime.config_store import configure_store

    document = load_application(args.application)
    database = document['config-database']
    if args.action == 'upgrade':
        payload = sys.stdin.read()
        initial = None
        if payload.strip():
            maintenance = json.loads(payload)
            if not isinstance(maintenance, dict) or maintenance.keys() - {'initial'}:
                raise ValueError('upgrade_input_fields_invalid')
            initial = maintenance.get('initial')
        from runtime.config_schema import upgrade_config_database
        from runtime.initial_config import initialize_configuration
        from runtime.run_schema import upgrade_run_database

        store = configure_store(database)
        revision = upgrade_config_database(store, run_db=document['server']['run-db'])
        initialize_configuration(store, initial)
        version = upgrade_run_database(document['server']['run-db'])
        print(f'MySQL {revision}, SQLite {version}')
    else:
        from storage_backup import backup_storage, restore_storage

        volume = Path('.scribe-runs').resolve()
        if not Path(document['server']['run-db']).resolve().is_relative_to(volume):
            raise ValueError('configured_run_database_outside_volume')
        operation = backup_storage if args.action == 'backup' else restore_storage
        operation(database, volume, Path(args.directory), volume_name=args.volume_name)


def report_migration_status():
    """为部署器提供不暴露数据库地址、凭据或 revision 的只读迁移判定。"""
    from runtime.application_config import load_application
    from runtime.config_store import configure_store
    from runtime.config_schema import config_upgrade_required
    from runtime.run_schema import run_upgrade_required

    document = load_application(None)
    store = configure_store(document['config-database'])
    config_pending = config_upgrade_required(store)
    run_pending = run_upgrade_required(document['server']['run-db'])
    pending = config_pending or run_pending
    print('upgrade-required' if pending else 'up-to-date')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--check', action='store_true', help='只读核对数据库版本和启动配置')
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
    if args.migration_status:
        report_migration_status()
        return
    from runtime.bootstrap import initialize_runtime
    initialize_runtime()
    if args.check:
        print('Deployment environment check passed.')
        return
    import uvicorn
    from runtime.application_config import application_settings
    settings = application_settings()['server']
    uvicorn.run('server:app', host=settings['host'], port=settings['port'], workers=1)


if __name__ == '__main__':
    from sqlalchemy.exc import SQLAlchemyError
    from cryptography.fernet import InvalidToken
    try:
        main()
    except (SQLAlchemyError, InvalidToken, sqlite3.Error) as error:
        # 驱动异常可能包含连接细节或参数，客户只需要错误类型和数据库错误号。
        origin = getattr(error, 'orig', None)
        code = origin.args[0] if origin and origin.args and isinstance(origin.args[0], int) else ''
        raise SystemExit(f'Storage operation failed: {type(error).__name__} {code}') from None
    except (ValueError, RuntimeError, OSError) as error:
        raise SystemExit(str(error)) from None
