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
    maintenance = json.load(sys.stdin)
    if (not isinstance(maintenance, dict) or maintenance.keys() - {'username', 'password', 'initial'}
            or not all(isinstance(maintenance.get(k), str) and maintenance[k] for k in ('username', 'password'))
            or maintenance['username'] == database['username']):
        raise ValueError('separate_maintenance_credentials_required')
    database = {**database, 'username': maintenance['username'], 'password': maintenance['password']}
    if args.action == 'upgrade':
        from runtime.config_schema import upgrade_config_database
        from runtime.initial_config import initialize_configuration
        from runtime.run_schema import upgrade_run_database

        store = configure_store(database)
        revision = upgrade_config_database(store)
        initialize_configuration(store, maintenance.get('initial'))
        version = upgrade_run_database(document['server']['run-db'])
        print(f'MySQL {revision}, SQLite {version}')
    else:
        from storage_backup import backup_storage, restore_storage

        volume = Path('.scribe-runs').resolve()
        if not Path(document['server']['run-db']).resolve().is_relative_to(volume):
            raise ValueError('configured_run_database_outside_volume')
        operation = backup_storage if args.action == 'backup' else restore_storage
        operation(database, volume, Path(args.directory), volume_name=args.volume_name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只读核对数据库版本和启动配置')
    commands = parser.add_subparsers(dest='action')
    for name in ('upgrade', 'backup', 'restore'):
        action = commands.add_parser(name)
        action.add_argument('--application', type=Path, help='私有启动 YAML 路径')
        if name != 'upgrade':
            action.add_argument('directory', help='维护窗口备份目录')
            action.add_argument('--volume-name', required=True)
    args = parser.parse_args()
    if args.action:
        if args.check:
            parser.error('--check cannot be combined with a maintenance operation')
        maintain(args)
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
