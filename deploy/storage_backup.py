"""维护窗口内成对保存/恢复自有 MySQL 表和运行数据。调用方须持部署锁并停止写入者。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile

from runtime.config_schema import backup_table_names
from runtime.observability import observation_database_path


OWNED_TABLES = backup_table_names()
PAYLOADS = ('database.sql', 'volume.tar')
BACKUP_ROOT = '.migration-backups'
_SQLITE_SIDECARS = ('-wal', '-shm', '-journal')
# 仅识别 mkdtemp 生成的自动目录和备份暂存目录。
_AUTO_BACKUP_DIRECTORY = re.compile(r'auto\.[a-z0-9_]{8}')
_STAGED_BACKUP_DIRECTORY = re.compile(r'\.storage-[a-z0-9_]{8}')
_SNAPSHOT_FILES = {*PAYLOADS, 'manifest.json'}
_STAGING_FILES = _SNAPSHOT_FILES | {'tar.index'}


def _mounts():
    # mountinfo 同时识别 bind mount 和命名卷，根路径可揭示从另一入口重复挂载的同一目录。
    def path(field):
        return Path(os.fsdecode(re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), field)))

    mounts = {}
    for line in Path('/proc/self/mountinfo').read_bytes().splitlines():
        fields = line.split()
        mounts[path(fields[4])] = (fields[2], path(fields[3]))
    return mounts


def _locations(volume_dir, backup_dir, volume_name):
    volume, backup = Path(volume_dir), Path(backup_dir)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', volume_name or ''):
        raise ValueError('storage_volume_name_invalid')
    for directory in (volume, backup):
        if directory != directory.resolve(strict=True) or not directory.is_dir() or directory == directory.parent:
            raise ValueError('storage_directory_invalid')
    mounts = _mounts()
    if (volume.name != '.scribe-runs' or volume not in mounts
            or any(volume in mount.parents for mount in mounts)):
        raise ValueError('storage_volume_mount_invalid')
    internal = backup.is_relative_to(volume)
    if internal:
        relative = backup.relative_to(volume)
        if (len(relative.parts) != 2 or relative.parts[0] != BACKUP_ROOT
                or not relative.parts[1].startswith('auto.')):
            raise ValueError('storage_backup_location_invalid')
    backup_mount = next(p for p in (backup, *backup.parents) if p in mounts)
    dev, source = mounts[volume]
    other_dev, other_root = mounts[backup_mount]
    other = other_root / backup.relative_to(backup_mount)
    if (not internal and (volume.is_relative_to(backup)
                          or dev == other_dev and (source.is_relative_to(other) or other.is_relative_to(source)))):
        raise ValueError('storage_backup_overlaps_volume')
    return volume, backup / 'storage', internal


@contextmanager
def _client_file(config):
    # 第一个客户端选项指定独占的 0600 文件；密码及 CA 路径均不出现在命令行、快照或日志。
    settings = {'protocol': 'tcp', 'host': config['host'], 'port': config['port'],
                'user': config['username'], 'password': config['password'],
                'default-character-set': 'utf8mb4'}
    if config['tls-ca']:
        ca = Path(__file__).resolve().parents[1] / 'config' / config['tls-ca']
        settings.update({'ssl-ca': str(ca), 'ssl-verify-server-cert': 1})
    else:
        settings['ssl'] = 0
    with tempfile.TemporaryDirectory() as tmp:
        with tempfile.NamedTemporaryFile(dir=tmp, mode='w', encoding='utf-8', delete=False) as stream:
            stream.write('[client]\n')
            for key, value in settings.items():
                value = str(value)
                if any(c in value for c in '\r\n\0'):
                    raise ValueError('storage_database_option_invalid')
                escaped = value.replace('\\', '\\\\').replace('"', '\\"')
                stream.write(f'{key}="{escaped}"\n')
            # dump 客户端不支持 connect-timeout；公共分组只能放两个工具都接受的参数。
            stream.write(f'[mariadb-client]\nconnect-timeout={int(config["timeout-seconds"])}\n')
        yield '--defaults-file=' + stream.name


def _run(args, *, stdin=None, stdout=subprocess.DEVNULL):
    # SQL 错误会包含值，tar 错误会包含客户文件名。只对外返回失败步骤；拒绝 tar 静默遗漏 socket 等文件。
    tar = args[0] == 'tar'
    result = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE if tar else subprocess.DEVNULL)
    if result.returncode or (tar and result.stderr):
        raise RuntimeError(f'storage_{args[0]}_failed')
    return result.stdout


def _client(option, database):
    return ['mariadb', option, '--batch', '--skip-column-names', '--binary-mode',
            '--local-infile=0', '--database=' + database]


def _tables(client):
    names = ','.join(f"'{name}'" for name in sorted(OWNED_TABLES))
    query = ('SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES '
             f'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ({names})')
    output = _run([*client, '--execute', query], stdout=subprocess.PIPE)
    tables = set()
    for line in output.decode('utf-8').splitlines():
        name, kind = line.split('\t')
        if name not in OWNED_TABLES or kind != 'BASE TABLE':
            raise ValueError('storage_table_type_or_name_unexpected')
        tables.add(name)
    return tables


def _target(config, volume_name):
    fields = [config['host'].lower(), config['port'], config['database'], volume_name]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()


def _checksum(directory, manifest):
    # 表清单和 SQLite 路径决定恢复范围。保留整卷快照原有的校验格式。
    fields = manifest['tables']
    if manifest['format'] == 2:
        fields = [fields, manifest['run_db']]
    digest = hashlib.sha256(json.dumps(fields).encode())
    for name in PAYLOADS:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('storage_backup_incomplete')
        with path.open('rb') as stream:
            digest.update(hashlib.file_digest(stream, 'sha256').digest())
    return digest.hexdigest()


def _read_manifest(storage):
    manifest_path = storage / 'manifest.json'
    if storage.is_symlink() or manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError('storage_backup_incomplete')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or type(manifest.get('format')) is not int or manifest['format'] not in (1, 2):
        raise ValueError('storage_backup_invalid')
    if manifest['format'] == 2:
        _sqlite_relative_path(manifest.get('run_db'))
    for field in ('target', 'sha256'):
        digest = manifest.get(field)
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('storage_backup_invalid')
    tables = manifest.get('tables')
    if (not isinstance(tables, list) or any(type(name) is not str or name not in OWNED_TABLES for name in tables)
            or tables != sorted(set(tables))):
        raise ValueError('storage_backup_invalid')
    return manifest


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_auto_backup(storage, names):
    for name in names:
        (storage / name).unlink()
    storage.rmdir()
    storage.parent.rmdir()


def rotate_auto_backups(root, *, keep, verify_legacy=True):
    """持卷锁且无待恢复标记时，只清理镜像生成的快照和未发布归档。"""
    if root.is_symlink() or not root.is_dir() or any(mount.is_relative_to(root) for mount in _mounts()):
        return

    completed = []
    corrupt_legacy = []
    for backup in root.iterdir():
        if not _AUTO_BACKUP_DIRECTORY.fullmatch(backup.name) or backup.is_symlink() or not backup.is_dir():
            continue
        children = list(backup.iterdir())
        if not children:
            backup.rmdir()
            continue
        if len(children) != 1:
            continue
        storage = children[0]
        if storage.is_symlink() or not storage.is_dir():
            continue
        files = list(storage.iterdir())
        if any(path.is_symlink() or not path.is_file() for path in files):
            continue
        names = {path.name for path in files}
        if storage.name == 'storage' and names == _SNAPSHOT_FILES:
            try:
                manifest = _read_manifest(storage)
                archive = storage / 'volume.tar'
                sql = storage / 'database.sql'
                if manifest['format'] == 1:
                    if not verify_legacy:
                        continue
                    if not archive.stat().st_size or bool(manifest['tables']) != bool(sql.stat().st_size):
                        corrupt_legacy.append(storage)
                        continue
                    if manifest['sha256'] != _checksum(storage, manifest):
                        corrupt_legacy.append(storage)
                        continue
                else:
                    if (not archive.stat().st_size
                            or bool(manifest['tables']) != bool(sql.stat().st_size)
                            or manifest['sha256'] != _checksum(storage, manifest)):
                        continue
                    allowed = {manifest['run_db'] + suffix
                               for suffix in ('', *_SQLITE_SIDECARS)}
                    observation = Path(manifest['run_db']).with_name('observation.sqlite').as_posix()
                    allowed.update(observation + suffix for suffix in ('', *_SQLITE_SIDECARS))
                    _sqlite_archive_members(archive, allowed)
            except (OSError, ValueError, tarfile.TarError, RuntimeError):
                continue
            completed.append((storage.stat().st_mtime_ns, storage))
        elif (storage.name == '.pruning' and names <= _SNAPSHOT_FILES
              or _STAGED_BACKUP_DIRECTORY.fullmatch(storage.name) and names <= _STAGING_FILES):
            _remove_auto_backup(storage, names)

    for storage in corrupt_legacy:
        discarded = storage.rename(storage.parent / '.pruning')
        _sync(discarded.parent)
        _remove_auto_backup(discarded, _SNAPSHOT_FILES)

    for _, storage in sorted(completed, reverse=True)[keep:]:
        # 先取消发布。清理中断后，下次启动可移除余下文件。
        discarded = storage.rename(storage.parent / '.pruning')
        _sync(discarded.parent)
        _remove_auto_backup(discarded, _SNAPSHOT_FILES)


def _tar(action, volume, archive, *options):
    _run(['tar', action, '--acls', '--xattrs', '--numeric-owner', '--force-local',
          '--file', str(archive), '--directory', str(volume), *options])


def _sqlite_relative_path(name):
    if not isinstance(name, str) or '\0' in name:
        raise ValueError('storage_sqlite_path_invalid')
    path = Path(name)
    if (not path.parts or path.is_absolute() or path.as_posix() != name
            or '..' in path.parts or path.parts[0] == BACKUP_ROOT):
        raise ValueError('storage_sqlite_path_invalid')
    return path


def _sqlite_files(volume, relative):
    """只查两份 SQLite 及其日志。拒绝可能把备份或恢复引到其他文件的路径。"""
    run_db = volume / relative
    for parent in reversed(relative.parents):
        try:
            mode = (volume / parent).lstat().st_mode
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(mode):
            raise ValueError('storage_sqlite_path_invalid')
    if run_db.is_symlink():
        raise ValueError('storage_sqlite_path_invalid')
    databases = (relative, observation_database_path(run_db).relative_to(volume))
    names = {path.as_posix() + suffix for path in databases for suffix in ('', *_SQLITE_SIDECARS)}
    if len(names) != len(databases) * (1 + len(_SQLITE_SIDECARS)):
        raise ValueError('storage_sqlite_path_invalid')
    present = set()
    for name in names:
        try:
            info = (volume / name).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('storage_sqlite_path_invalid')
        present.add(name)
    return names, present


def _sqlite_archive_members(archive, allowed):
    archived = set()
    with tarfile.open(archive, mode='r:') as stream:
        for member in stream:
            if not member.isfile() or member.name not in allowed or member.name in archived:
                raise ValueError('storage_sqlite_archive_invalid')
            archived.add(member.name)
    return archived


def _sync_sqlite_paths(volume, names):
    directories = {volume}
    for name in names:
        path = volume / name
        if path.is_file():
            _sync(path)
        parent = path.parent
        while parent.is_relative_to(volume):
            directories.add(parent)
            if parent == volume:
                break
            parent = parent.parent
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        _sync(directory)


def _check_archive_ownership(volume, *, files=None):
    uid = os.geteuid()
    if uid == 0:
        return
    groups = {os.getegid(), *os.getgroups()}

    def check(path):
        owner = path.lstat()
        if owner.st_uid != uid or owner.st_gid not in groups:
            raise RuntimeError('storage_volume_owner_mismatch: 运行账号无法恢复卷中原有文件的所有权')

    if files is not None:
        for name in files:
            check(volume / name)
        return

    check(volume)
    for directory, folders, files in volume.walk():
        if directory == volume and BACKUP_ROOT in folders:
            folders.remove(BACKUP_ROOT)
        for name in (*folders, *files):
            check(directory / name)


def backup_storage(database_config, volume_dir, backup_dir, *, volume_name, run_db=None):
    """原子发布 storage/。指定 RunStore 时仅保存受升级影响的 SQLite 文件。"""
    config = database_config
    volume, storage, internal = _locations(volume_dir, backup_dir, volume_name)
    if os.path.lexists(storage):
        raise FileExistsError('storage_backup_exists')
    relative = None
    files = None
    if run_db is not None:
        relative = _sqlite_relative_path(Path(run_db).relative_to(volume).as_posix())
        _, files = _sqlite_files(volume, relative)
    if internal:
        _check_archive_ownership(volume, files=files)
    with tempfile.TemporaryDirectory(prefix='.storage-', dir=storage.parent) as tmp:
        staged = Path(tmp)
        with _client_file(config) as option, (staged / 'database.sql').open('xb') as sql:
            tables = sorted(_tables(_client(option, config['database'])))
            # 未传表名的 mariadb-dump 会导出整库。空基线以零字节 SQL 单独表示。
            if tables:
                _run(['mariadb-dump', option, '--single-transaction', '--quick', '--skip-lock-tables',
                      '--skip-add-locks', '--no-tablespaces', '--hex-blob', '--', config['database'], *tables],
                     stdout=sql)
        archive = staged / 'volume.tar'
        manifest = {'format': 1, 'target': _target(config, volume_name), 'tables': tables}
        if relative is None:
            # 0 级归档的目录清单可在整卷恢复时清除备份后新增的内容。
            index = staged / 'tar.index'
            exclusions = ('--exclude=./' + BACKUP_ROOT,) if internal else ()
            _tar('--create', volume, archive, '--sparse', '--one-file-system', *exclusions,
                 '--listed-incremental=' + str(index), '--level=0', '.')
            index.unlink()
        else:
            # 没有 SQLite 文件时仍写入有效的空归档，恢复时才能区分缺失基线和损坏备份。
            _tar('--create', volume, archive, '--files-from=' + os.devnull, '--', *sorted(files))
            manifest.update(format=2, run_db=relative.as_posix())
        if tables and not (staged / 'database.sql').stat().st_size:
            raise ValueError('storage_backup_incomplete')
        manifest['sha256'] = _checksum(staged, manifest)
        (staged / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        for path in (*staged.iterdir(), staged):
            _sync(path)
        staged.rename(storage)
        _sync(storage.parent)


def restore_storage(database_config, volume_dir, backup_dir, *, volume_name, run_db=None):
    """恢复同库同卷。发生 I/O 或 DDL 故障时保持停机，可从同一完整快照重新执行。"""
    config = database_config
    volume, storage, internal = _locations(volume_dir, backup_dir, volume_name)
    manifest = _read_manifest(storage)
    if manifest['target'] != _target(config, volume_name):
        raise ValueError('storage_backup_target_mismatch')
    tables = manifest['tables']
    sql = storage / 'database.sql'
    if manifest['sha256'] != _checksum(storage, manifest) or bool(tables) != bool(sql.stat().st_size):
        raise ValueError('storage_backup_invalid')
    archive = storage / 'volume.tar'
    _tar('--list', volume, archive)
    scoped = manifest['format'] == 2
    if scoped:
        relative = _sqlite_relative_path(manifest['run_db'])
        if run_db is not None:
            try:
                expected = Path(run_db).resolve().relative_to(volume).as_posix()
            except ValueError:
                expected = None
            if expected != relative.as_posix():
                raise ValueError('storage_backup_run_database_mismatch')
        allowed, present = _sqlite_files(volume, relative)
        archived = _sqlite_archive_members(archive, allowed)
    with _client_file(config) as option:
        client = _client(option, config['database'])
        extra = _tables(client) - set(tables)
        if tables:
            with sql.open('rb') as stream:
                _run(client, stdin=stream)
        if extra:
            names = ','.join(f'`{name}`' for name in sorted(extra))
            _run([*client, '--execute', 'SET SESSION FOREIGN_KEY_CHECKS=0; DROP TABLE ' + names])
    if scoped:
        _tar('--extract', volume, archive, '--unlink-first', '--same-owner', '--same-permissions')
        for name in present - archived:
            (volume / name).unlink()
        _sync_sqlite_paths(volume, archived | (present - archived))
        return

    # 内置备份目录在打包时已存在且被排除。GNU tar 的目录清单保留它，恢复期间快照一直可读。
    exclusions = ('--exclude=./' + BACKUP_ROOT,) if internal else ()
    _tar('--extract', volume, archive, '--listed-incremental=' + os.devnull,
         '--same-owner', '--same-permissions', *exclusions)
