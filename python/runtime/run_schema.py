"""本地 RunStore 的 SQLite 版本契约；只有显式升级负责持久化 DDL。"""
from contextlib import closing
from pathlib import Path
import sqlite3


_V1_TABLES = {
    'runs': '''run_id TEXT PRIMARY KEY,
        status TEXT NOT NULL, tenant_id TEXT, user_id TEXT, business_session_id TEXT, capability_ref TEXT,
        runtime_session_ref TEXT, request_hash TEXT, last_sequence INTEGER NOT NULL DEFAULT 0,
        error TEXT, metadata_json TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL''',
    'run_events': '''run_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL,
        occurred_at INTEGER NOT NULL, event_json TEXT NOT NULL, PRIMARY KEY (run_id, sequence),
        UNIQUE (run_id, event_id), FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE''',
    'run_results': '''run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
        result_json TEXT NOT NULL''',
    'artifacts': '''artifact_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        status TEXT NOT NULL, record_json TEXT NOT NULL''',
    'run_steering': '''run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        message_id TEXT NOT NULL, request_hash TEXT NOT NULL, status TEXT NOT NULL, code TEXT,
        PRIMARY KEY (run_id, message_id)''',
    'session_workspaces': '''tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
        session_kind TEXT NOT NULL CHECK (session_kind IN ('session', 'run')), session_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,
        PRIMARY KEY (tenant_id, user_id, session_kind, session_id)''',
}
_V1_INDEXES = {
    'idx_run_events_after': 'run_events(run_id, sequence)',
    'idx_runs_retention': 'runs(status, updated_at)',
    'idx_artifacts_run': 'artifacts(run_id)',
    'idx_run_steering_status': 'run_steering(status)',
    'idx_runs_session_created': 'runs(tenant_id, user_id, business_session_id, created_at DESC, run_id DESC)',
}
_V1_ADDED_RUN_COLUMNS = {
    'runtime_session_ref': 'TEXT', 'request_hash': 'TEXT', 'last_sequence': 'INTEGER NOT NULL DEFAULT 0',
}
# 已交付的附属表以主键字段开头；产物和工作区按这个列序写入。
_V1_TABLE_LAYOUTS = {
    'run_events': ('run_id sequence', 'event_id occurred_at event_json'),
    'run_results': ('run_id', 'result_json'),
    'artifacts': ('artifact_id', 'run_id status record_json'),
    'run_steering': ('run_id message_id', 'request_hash status code'),
    'session_workspaces': ('tenant_id user_id session_kind session_id', 'workspace_id created_at'),
}


def _check_v1_layout(db: sqlite3.Connection, *, legacy: bool = False) -> set[str]:
    """核对表集合、Run 旧字段和附属表主键，避免将同名的其他表登记为当前版本。"""
    if db.execute('PRAGMA application_id').fetchone()[0] != 0:
        raise RuntimeError('unrecognized RunStore SQLite database schema')
    objects = dict(db.execute("SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
                              "AND name NOT GLOB 'sqlite_*'"))
    if legacy and not objects:
        return set()
    names = set(objects)
    core = {'runs', 'run_events'}
    required = core if legacy else set(_V1_TABLES)
    # 早期 RunStore 的私有跟踪表原位保留；新库无需创建，业务事件接口也不读取它。
    allowed = set(_V1_TABLES) | {'run_traces'}
    if legacy:
        allowed.add('run_knowledge_sources')
    if not required <= names <= allowed or 'view' in objects.values():
        raise RuntimeError('unrecognized RunStore SQLite database schema')
    if 'run_traces' in names:
        fields = [row[1:] for row in db.execute('PRAGMA table_xinfo(run_traces)')]
        foreign = [row[2:] for row in db.execute('PRAGMA foreign_key_list(run_traces)')]
        if (fields != [('run_id', 'TEXT', 1, None, 1, 0), ('sequence', 'INTEGER', 1, None, 2, 0),
                       ('event_json', 'TEXT', 1, None, 0, 0)]
                or foreign != [('runs', 'run_id', 'run_id', 'NO ACTION', 'CASCADE', 'NONE')]):
            raise RuntimeError('unrecognized RunStore SQLite schema for run_traces')

    def columns(table):
        return {row[1]: row[5] for row in db.execute(f'PRAGMA table_info({table})')}

    runs = columns('runs')
    base = {'run_id', 'status', 'tenant_id', 'user_id', 'business_session_id', 'capability_ref',
            'error', 'metadata_json', 'created_at', 'updated_at'}
    current = base | _V1_ADDED_RUN_COLUMNS.keys()
    if legacy:
        valid = base <= runs.keys() <= current | {'turn_id'}
    else:
        valid = runs.keys() == current
    if not valid or {name: pk for name, pk in runs.items() if pk} != {'run_id': 1}:
        raise RuntimeError('unrecognized RunStore SQLite database schema')
    for table, (primary, other) in _V1_TABLE_LAYOUTS.items():
        if table in names:
            expected = {field: i for i, field in enumerate(primary.split(), 1)}
            expected.update(dict.fromkeys(other.split(), 0))
            if list(columns(table).items()) != list(expected.items()):
                raise RuntimeError(f'unrecognized RunStore SQLite schema for {table}')
    if 'run_knowledge_sources' in names and not {'run_id', 'ref', 'chunk_id'} <= columns('run_knowledge_sources').keys():
        raise RuntimeError('unrecognized RunStore SQLite schema for run_knowledge_sources')
    return set(runs)


def _upgrade_to_v1(db: sqlite3.Connection) -> None:
    columns = _check_v1_layout(db, legacy=True)
    for name, definition in _V1_TABLES.items():
        db.execute(f'CREATE TABLE IF NOT EXISTS {name} ({definition})')
    if columns:
        for name, definition in _V1_ADDED_RUN_COLUMNS.items():
            if name not in columns:
                db.execute(f'ALTER TABLE runs ADD COLUMN {name} {definition}')
        if 'turn_id' in columns:
            db.execute('ALTER TABLE runs DROP COLUMN turn_id')
        # 历史事件可能已清理，只补低估的游标，不能让已发出的序号回退。
        db.execute('''UPDATE runs SET last_sequence = latest.sequence
            FROM (SELECT run_id, MAX(sequence) AS sequence FROM run_events GROUP BY run_id) AS latest
            WHERE runs.run_id = latest.run_id AND runs.last_sequence < latest.sequence''')
        # 旧私有映射的公开出处已经保存在 run_events。
        db.execute('DROP TABLE IF EXISTS run_knowledge_sources')
    for name, target in _V1_INDEXES.items():
        db.execute(f'CREATE INDEX IF NOT EXISTS {name} ON {target}')


# 每个目标版本追加一对升级与结构检查函数，已交付版本的结构定义随该步骤保留。
_MIGRATIONS = ((_upgrade_to_v1, _check_v1_layout),)
RUN_DATABASE_VERSION = len(_MIGRATIONS)


def _version(db: sqlite3.Connection) -> int:
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if not 0 <= version <= RUN_DATABASE_VERSION:
        raise RuntimeError(f'unsupported RunStore SQLite version {version} (expected {RUN_DATABASE_VERSION})')
    return version


def _require_current(db: sqlite3.Connection) -> int:
    version = _version(db)
    if version != RUN_DATABASE_VERSION:
        raise RuntimeError(f'RunStore SQLite version {version} requires an explicit upgrade to {RUN_DATABASE_VERSION}')
    _, check = _MIGRATIONS[version - 1]
    check(db)
    return version


def _upgrade(db: sqlite3.Connection) -> int:
    # IMMEDIATE 将版本判定、DDL、回填和版本标记置于同一写事务，并串行化并发升级。
    with db:
        db.execute('BEGIN IMMEDIATE')
        version = _version(db)
        if version:
            _, check = _MIGRATIONS[version - 1]
            check(db)
        for target in range(version + 1, RUN_DATABASE_VERSION + 1):
            upgrade, check = _MIGRATIONS[target - 1]
            upgrade(db)
            check(db)
        if version < RUN_DATABASE_VERSION:
            db.execute(f'PRAGMA user_version = {RUN_DATABASE_VERSION}')
    return RUN_DATABASE_VERSION


def _file_path(path: str | Path) -> Path:
    if str(path) == ':memory:':
        raise RuntimeError('RunStore schema management requires a persistent SQLite database path')
    return Path(path).resolve()


def check_run_database(path: str | Path) -> int:
    """以只读方式检查持久库，缺库或版本不匹配时拒绝启动。"""
    target = _file_path(path)
    if not target.is_file():
        raise RuntimeError('RunStore SQLite database is missing and requires an explicit upgrade')
    with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        return _require_current(db)


def run_upgrade_required(path: str | Path) -> bool:
    """只读判断 RunStore 是否缺失或处于可升级的已知版本。"""
    target = _file_path(path)
    if not target.exists():
        return True
    if not target.is_file():
        raise RuntimeError('RunStore SQLite database path is not a file')
    with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        version = _version(db)
        if version == RUN_DATABASE_VERSION:
            _require_current(db)
            return False
        if version == 0:
            _check_v1_layout(db, legacy=True)
        else:
            _, check = _MIGRATIONS[version - 1]
            check(db)
        return True


def upgrade_run_database(path: str | Path) -> int:
    """显式建立新库，或将已知无版本运行库原子升级。返回已提交的版本。"""
    target = _file_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target, timeout=10)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        version = _upgrade(db)
        # WAL 是持久的连接并发设置，SQLite 要求在事务外切换。升级成功后设置，重试仍可补做。
        db.execute('PRAGMA journal_mode=WAL')
        return version


def open_run_connection(path: str | Path) -> sqlite3.Connection:
    """持久库仅打开已就绪的版本；内存模式在当前连接建立空结构。"""
    memory = str(path) == ':memory:'
    if memory:
        db = sqlite3.connect(':memory:', check_same_thread=False, timeout=10)
    else:
        check_run_database(path)
        db = sqlite3.connect(_file_path(path).as_uri() + '?mode=rw', uri=True, check_same_thread=False, timeout=10)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        if memory:
            _upgrade(db)
        else:
            # 实际工作连接也核对版本，防止两次打开之间文件已被替换。
            _require_current(db)
        return db
    except BaseException:
        db.close()
        raise
