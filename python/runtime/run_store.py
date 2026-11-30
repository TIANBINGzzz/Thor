"""Minimal single-process SQLite Run and event store.

The store is intentionally thin: Java remains the production system of record
for business conversations, while this component provides enough local state
for a Runtime process to keep Run status and replayable events.  Credentials
are stripped from metadata and events before persistence.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from runtime.event_display import with_display_name
from runtime.run_schemas import RUN_SCHEMA_FIELDS


RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,255}$")
STATUSES = {"queued", "running", "waiting", "succeeded", "failed", "cancelled"}
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
NO_RESULT = object()  # JSON null 也是一个已验收的结果。
SECRET_KEYS = {
    "authorization",
    "apikey",
    "api_key",
    "password",
    "platformbearer",
    "platform_bearer",
    "secret",
    "token",
}


def _now_ms() -> int:
    """返回持久化记录使用的当前 Unix 毫秒时间戳。"""
    return int(time.time() * 1000)


def _validate_run_id(value: Any) -> str:
    """校验存储标识格式，拒绝空值及非法字符。"""
    if not isinstance(value, str) or not RUN_ID.fullmatch(value):
        raise ValueError("run_id must be a non-empty opaque identifier")
    return value


def _redact(value: Any) -> Any:
    """递归移除已登记敏感键并复制容器，不扫描普通字符串中的凭据。"""
    if isinstance(value, Mapping):
        return {
            str(key): _redact(item)
            for key, item in value.items()
            if str(key).lower().replace("-", "_") not in SECRET_KEYS
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, tuple):
        return [_redact(item) for item in value]
    return value


def _json(value: Any) -> str:
    """过滤敏感字段后生成紧凑 JSON，未知类型按字符串序列化。"""
    return json.dumps(_redact(value), ensure_ascii=False, separators=(",", ":"), default=str)


def _metadata_json(metadata: Mapping[str, Any]) -> str:
    """凭据仍从元数据剔除；可信 Schema 的属性名和定义原样保留，否则重派契约会改变。"""
    safe = _redact(metadata)
    effective = metadata.get('effectiveConfiguration')
    if isinstance(effective, Mapping):
        safe['effectiveConfiguration'].update({key: effective[key] for key in RUN_SCHEMA_FIELDS if key in effective})
    return json.dumps(safe, ensure_ascii=False, separators=(',', ':'), default=str)


def _request_hash(request: Any) -> str | None:
    if request is None:
        return None
    # 业务正文完整参与幂等；传输凭据不参与。递归脱敏会让不同正文产生相同摘要。
    wire = request.to_dict() if hasattr(request, 'to_dict') else {
        key: value for key, value in request.items() if key != 'credentials'}
    digest = hashlib.sha256(json.dumps(wire, ensure_ascii=False, sort_keys=True,
                                       separators=(',', ':'), default=str).encode('utf-8')).hexdigest()
    # 旧版 payload 摘要会漏掉部分键，不能据此证明重投相同；纯文本/附件的旧摘要仍是完整的。
    return 'v2:' + digest if 'payload' in wire else digest


class RunStore:
    """SQLite-backed Run metadata and ordered event storage."""

    def __init__(self, path: str | Path = ".scribe-runs/runs.sqlite3") -> None:
        """打开 SQLite 存储并初始化表、索引和必要字段，支持内存数据库。"""
        self.path = str(path)
        self._memory = self.path == ":memory:"
        if not self._memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    tenant_id TEXT,
                    user_id TEXT,
                    business_session_id TEXT,
                    capability_ref TEXT,
                    runtime_session_ref TEXT,
                    request_hash TEXT,
                    last_sequence INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    metadata_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS run_events (
                    run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    occurred_at INTEGER NOT NULL,
                    event_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, sequence),
                    UNIQUE (run_id, event_id),
                    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_run_events_after
                    ON run_events(run_id, sequence);
                CREATE INDEX IF NOT EXISTS idx_runs_retention
                    ON runs(status, updated_at);
                CREATE TABLE IF NOT EXISTS run_results (
                    run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
                    result_json TEXT NOT NULL
                );
                -- 旧版另存了分块映射，公开出处已保存在 run_events。
                DROP TABLE IF EXISTS run_knowledge_sources;
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    record_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
                CREATE TABLE IF NOT EXISTS run_steering (
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    message_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    code TEXT,
                    PRIMARY KEY (run_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_run_steering_status ON run_steering(status);
                CREATE INDEX IF NOT EXISTS idx_runs_session_created
                    ON runs(tenant_id, user_id, business_session_id, created_at DESC, run_id DESC);
                CREATE TABLE IF NOT EXISTS session_workspaces (
                    tenant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_kind TEXT NOT NULL CHECK (session_kind IN ('session', 'run')),
                    session_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL UNIQUE,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (tenant_id, user_id, session_kind, session_id)
                );
                """
            )
            columns = {
                row["name"]
                for row in self._connection.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "runtime_session_ref" not in columns:
                self._connection.execute("ALTER TABLE runs ADD COLUMN runtime_session_ref TEXT")
            if "request_hash" not in columns:
                self._connection.execute("ALTER TABLE runs ADD COLUMN request_hash TEXT")
            if "last_sequence" not in columns:
                self._connection.execute("ALTER TABLE runs ADD COLUMN last_sequence INTEGER NOT NULL DEFAULT 0")
            if "turn_id" in columns:
                self._connection.execute("ALTER TABLE runs DROP COLUMN turn_id")
            self._connection.commit()

    def artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """按产物标识读取内部记录，不存在时返回 None；授权由调用方负责。"""
        with self._lock:
            row = self._connection.execute('SELECT record_json FROM artifacts WHERE artifact_id = ?',
                                           (artifact_id,)).fetchone()
            return json.loads(row['record_json']) if row else None

    def artifacts(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """按插入顺序读取全部或指定 Run 的产物，授权由调用方负责。"""
        with self._lock:
            rows = self._connection.execute(
                'SELECT record_json FROM artifacts' + (' WHERE run_id = ?' if run_id is not None else '') + ' ORDER BY rowid',
                (run_id,) if run_id is not None else (),
            ).fetchall()
            return [json.loads(row['record_json']) for row in rows]

    def save_artifact(self, record: Mapping[str, Any], event: Mapping[str, Any]) -> dict[str, Any]:
        """同一事务保存产物状态和对应事件；外部通知失败后仍可查询和回放。"""
        run_id = _validate_run_id(record['runId'])
        artifact_id = _validate_run_id(record['artifactId'])
        with self._lock, self._connection:
            existing = self.artifact(artifact_id)
            if existing and existing['runId'] != run_id:
                raise ValueError('artifact owner mismatch')
            self._connection.execute(
                'INSERT INTO artifacts VALUES (?,?,?,?) ON CONFLICT(artifact_id) DO UPDATE SET status=excluded.status, record_json=excluded.record_json',
                (artifact_id, run_id, record['status'], _json(record)),
            )
            return self._insert_event(run_id, event)

    def find_workspace(self, tenant_id: str, user_id: str, session_kind: str, session_id: str) -> str | None:
        """只查可信会话绑定，避免已有会话消耗空白池。"""
        with self._lock:
            row = self._connection.execute(
                'SELECT workspace_id FROM session_workspaces '
                'WHERE tenant_id=? AND user_id=? AND session_kind=? AND session_id=?',
                (tenant_id, user_id, session_kind, session_id),
            ).fetchone()
        return row['workspace_id'] if row else None

    def get_or_create_workspace(
        self, tenant_id: str, user_id: str, session_kind: str, session_id: str, *,
        workspace_id: str | None = None,
    ) -> str:
        """按可信身份原子领取稳定工作区；已绑定会话不可换目录，能力不参与归属。

        workspace_id 仅接受服务端登记已有目录，不接受业务输入。
        唯一约束阻止同一工作区跨身份绑定；SDK 历史引用仍以 runs 表为准。
        """
        if any(not isinstance(value, str) or not value.strip() for value in (tenant_id, user_id, session_id)):
            raise ValueError('session identity is required')
        if session_kind not in ('session', 'run'):
            raise ValueError('invalid session kind')
        if workspace_id is not None and (not isinstance(workspace_id, str) or not re.fullmatch(r'[0-9a-f]{32}', workspace_id)):
            raise ValueError('invalid workspace identifier')
        scope = (tenant_id, user_id, session_kind, session_id)
        with self._lock, self._connection:
            row = self._connection.execute(
                'SELECT workspace_id FROM session_workspaces '
                'WHERE tenant_id=? AND user_id=? AND session_kind=? AND session_id=?', scope,
            ).fetchone()
            if row is not None:
                return row['workspace_id']
            self._connection.execute(
                'INSERT INTO session_workspaces VALUES (?,?,?,?,?,?) '
                'ON CONFLICT(tenant_id,user_id,session_kind,session_id) DO NOTHING',
                (*scope, workspace_id if workspace_id is not None else uuid.uuid4().hex, _now_ms()),
            )
            row = self._connection.execute(
                'SELECT workspace_id FROM session_workspaces '
                'WHERE tenant_id=? AND user_id=? AND session_kind=? AND session_id=?', scope,
            ).fetchone()
        return row['workspace_id']

    def latest_runtime_session(self, tenant_id: str, user_id: str, business_session_id: str) -> str | None:
        """恢复同一身份和业务会话最近的 SDK 历史；能力变化不另开历史，旧 Run 状态更新不改顺序。"""
        with self._lock:
            row = self._connection.execute(
                "SELECT runtime_session_ref FROM runs "
                "WHERE tenant_id = ? AND user_id = ? AND business_session_id = ? "
                "AND runtime_session_ref IS NOT NULL "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (tenant_id, user_id, business_session_id),
            ).fetchone()
        return row['runtime_session_ref'] if row else None

    def latest_client_runtime(self, tenant_id: str, user_id: str, business_session_id: str) -> dict:
        """只恢复非秘密执行偏好；身份和凭据必须由新请求重新授权。"""
        with self._lock:
            row = self._connection.execute(
                "SELECT metadata_json FROM runs WHERE tenant_id=? AND user_id=? AND business_session_id=? "
                "AND json_type(metadata_json, '$.clientRuntime')='object' "
                "ORDER BY CAST(json_extract(metadata_json, '$.clientRuntimeAppliedAt') AS INTEGER) DESC, "
                "created_at DESC, rowid DESC LIMIT 1", (tenant_id, user_id, business_session_id)).fetchone()
        return json.loads(row['metadata_json'])['clientRuntime'] if row else {}

    def save_client_runtime(self, run_id: str, runtime: Mapping[str, Any]) -> None:
        """保存已生效的会话参数，复用现有 Run 元数据，不写模型连接或业务 Token。"""
        values = {name: runtime[name] for name in ('thinking', 'effort', 'max_turns', 'system_prompt_snapshot') if name in runtime}
        with self._lock:
            row = self._connection.execute(
                'SELECT metadata_json,tenant_id,user_id,business_session_id FROM runs WHERE run_id=?', (run_id,)
            ).fetchone()
            if row is None:
                return
            metadata = json.loads(row['metadata_json'])
            latest = self._connection.execute(
                "SELECT MAX(CAST(json_extract(metadata_json, '$.clientRuntimeAppliedAt') AS INTEGER)) "
                "FROM runs WHERE tenant_id=? AND user_id=? AND business_session_id=?",
                (row['tenant_id'], row['user_id'], row['business_session_id']),
            ).fetchone()[0]
            applied_at = max(_now_ms(), int(latest or 0) + 1)
            metadata['clientRuntime'] = values
            metadata['clientRuntimeAppliedAt'] = applied_at
            self._connection.execute('UPDATE runs SET metadata_json=?, updated_at=? WHERE run_id=?',
                                      (_metadata_json(metadata), applied_at, run_id))
            self._connection.commit()

    def list_runs_by_session(
        self, tenant_id: str, user_id: str, business_session_id: str, *,
        limit: int = 50, cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """按身份和业务会话倒序分页；游标只定位记录，不携带访问权限。"""
        if any(not isinstance(v, str) or not v.strip() for v in (tenant_id, user_id, business_session_id)):
            raise ValueError("session identity is required")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        scope = (tenant_id, user_id, business_session_id)
        condition = "tenant_id = ? AND user_id = ? AND business_session_id = ?"
        with self._lock:
            values: tuple = scope
            if cursor is not None:
                try:
                    if not re.fullmatch(r"v1\.[A-Za-z0-9_-]{1,342}", cursor):
                        raise ValueError()
                    encoded = cursor[3:]
                    run_id = _validate_run_id(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)).decode('ascii'))
                    if cursor != self._session_cursor(run_id):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    raise ValueError("invalid cursor") from None
                anchor = self._connection.execute(
                    f"SELECT created_at, run_id FROM runs WHERE {condition} AND run_id = ?",
                    (*scope, run_id),
                ).fetchone()
                if anchor is None:
                    raise ValueError("invalid cursor")
                condition += " AND (created_at, run_id) < (?, ?)"
                values += (anchor['created_at'], anchor['run_id'])
            rows = self._connection.execute(
                f"SELECT * FROM runs WHERE {condition} ORDER BY created_at DESC, run_id DESC LIMIT ?",
                (*values, limit + 1),
            ).fetchall()
        page = rows[:limit]
        next_cursor = self._session_cursor(page[-1]['run_id']) if len(rows) > limit else None
        return [self._run_row(row) for row in page], next_cursor

    @staticmethod
    def _session_cursor(run_id: str) -> str:
        """将 Run 标识编码为版本化分页游标，不附加访问权限。"""
        return 'v1.' + base64.urlsafe_b64encode(run_id.encode('ascii')).rstrip(b'=').decode('ascii')

    def close(self) -> None:
        """在锁内关闭数据库连接，重复关闭时直接返回。"""
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None  # type: ignore[assignment]

    def __enter__(self) -> "RunStore":
        """进入同步上下文并返回当前存储实例。"""
        return self

    def __exit__(self, *_: Any) -> None:
        """退出上下文时关闭存储，不抑制上下文异常。"""
        self.close()

    def create_run(
        self,
        run_id: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        status: str = "queued",
        tenant_id: str | None = None,
        user_id: str | None = None,
        business_session_id: str | None = None,
        capability_ref: str | None = None,
        runtime_session_ref: str | None = None,
        request: Any | None = None,
    ) -> dict[str, Any]:
        """接收 Run 标识、已验证身份及请求信息，返回新建或幂等复用的内部记录。

        重试的归属或非密钥请求内容不匹配时抛出异常。
        """
        run_id = _validate_run_id(run_id)
        if status not in STATUSES:
            raise ValueError(f"unsupported run status: {status}")
        if request is not None:
            metadata = metadata or {}
            business_session_id = business_session_id or getattr(request, "business_session_id", None)
            capability_ref = capability_ref or getattr(request, "capability_ref", None)
        request_hash = _request_hash(request)
        created = _now_ms()
        with self._lock:
            row = self._connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                self._connection.execute(
                    """INSERT INTO runs
                    (run_id,status,tenant_id,user_id,business_session_id,capability_ref,runtime_session_ref,request_hash,last_sequence,error,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id,
                        status,
                        tenant_id,
                        user_id,
                        business_session_id,
                        capability_ref,
                        runtime_session_ref,
                        request_hash,
                        0,
                        None,
                        _metadata_json(metadata or {}),
                        created,
                        created,
                    ),
                )
                self._connection.commit()
                row = self._connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            else:
                self._check_retry(row, tenant_id, user_id, business_session_id, capability_ref, request_hash)
            return self._run_row(row)

    @staticmethod
    def _check_retry(row, tenant_id, user_id, business_session_id, capability_ref, request_hash):
        if (row['tenant_id'], row['user_id'], row['business_session_id'], row['capability_ref']) != (
                tenant_id, user_id, business_session_id, capability_ref):
            raise PermissionError(f"Run ownership mismatch: {row['run_id']}")
        if request_hash is not None and request_hash != row['request_hash']:
            raise PermissionError(f"Run request mismatch: {row['run_id']}")

    def matching_run(self, run_id: str, *, request, tenant_id, user_id,
                     business_session_id, capability_ref) -> dict[str, Any] | None:
        """先核对既有 Run 的归属和请求摘要，不为探测或无效输入建记录。"""
        with self._lock:
            row = self._connection.execute("SELECT * FROM runs WHERE run_id=?", (_validate_run_id(run_id),)).fetchone()
            if row is not None:
                self._check_retry(row, tenant_id, user_id, business_session_id, capability_ref, _request_hash(request))
            return self._run_row(row)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """按 Run 标识查询并返回内部记录字典，不存在时返回 None。"""
        run_id = _validate_run_id(run_id)
        with self._lock:
            row = self._connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._run_row(row) if row else None

    def update_status(self, run_id: str, status: str, *, error: str | None = None) -> dict[str, Any]:
        """按 Run 标识保存状态及可选错误信息，返回更新后的内部记录，不存在时抛出 KeyError。"""
        run_id = _validate_run_id(run_id)
        if status not in STATUSES:
            raise ValueError(f"unsupported run status: {status}")
        updated = _now_ms()
        with self._lock:
            cursor = self._connection.execute(
                "UPDATE runs SET status = ?, error = ?, updated_at = ? WHERE run_id = ?",
                (status, str(error)[:2000] if error else None, updated, run_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Run not found: {run_id}")
            self._connection.commit()
            row = self._connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._run_row(row)

    def finish_run(self, run_id: str, event: Mapping[str, Any], *, result: Any = NO_RESULT) -> list[dict[str, Any]]:
        """同一事务结算引导、成功结果与终态事件；回滚或另一终态抢先提交时不产生结果。"""
        run_id = _validate_run_id(run_id)
        status = {'run.completed': 'succeeded', 'run.failed': 'failed', 'run.cancelled': 'cancelled'}[event['type']]
        error = event['payload'].get('code')
        with self._lock, self._connection:
            # 取消可能在成功快照组装期间先到；只有第一个收尾事务能改变状态。
            changed = self._connection.execute(
                "UPDATE runs SET status=?, error=? WHERE run_id=? AND status NOT IN (?,?,?)",
                (status, str(error)[:2000] if error else None, run_id, *TERMINAL_STATUSES),
            )
            if not changed.rowcount:
                return []
            if status == 'succeeded' and result is not NO_RESULT:
                self._connection.execute("INSERT INTO run_results(run_id,result_json) VALUES (?,?)",
                    (run_id, json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))))
            events = [self._write_steering_status(run_id, row['message_id'], 'unknown', 'run_ended')
                      for row in self._pending_steering(run_id)]
            events.append(self._insert_event(run_id, event))
            return events

    def get_result(self, run_id: str) -> Any:
        """仅单 Run 鉴权查询使用；不随通用记录、会话列表或观测读取正文。"""
        with self._lock:
            row = self._connection.execute("SELECT result_json FROM run_results WHERE run_id=?",
                                           (_validate_run_id(run_id),)).fetchone()
            return json.loads(row['result_json']) if row else NO_RESULT

    def cleanup_expired(self, *, now_ms: int | None = None) -> int:
        """删除进入终态满 24 小时的 Run 事件，保留 Run 状态行。"""
        cutoff = (_now_ms() if now_ms is None else now_ms) - 24 * 60 * 60 * 1000
        with self._lock:
            expired = self._connection.execute(
                "SELECT run_id FROM runs WHERE status IN (?,?,?) AND updated_at <= ?",
                (*TERMINAL_STATUSES, cutoff),
            ).fetchall()
            run_ids = [row['run_id'] for row in expired]
            self._connection.execute(
                "DELETE FROM run_events WHERE run_id IN "
                "(SELECT run_id FROM runs WHERE status IN (?,?,?) AND updated_at <= ?)",
                (*TERMINAL_STATUSES, cutoff),
            )
            self._connection.commit()
        return len(run_ids)

    def get_steering(self, run_id: str, message_id: str) -> dict[str, Any] | None:
        """读取文本不落盘的引导回执，只返回状态和稳定错误码。"""
        run_id = _validate_run_id(run_id)
        message_id = _validate_run_id(message_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT run_id,message_id,status,code FROM run_steering WHERE run_id=? AND message_id=?",
                (run_id, message_id),
            ).fetchone()
        return self._steering_row(row) if row else None

    def create_steering(self, run_id: str, message_id: str, text: str) -> tuple[dict[str, Any], bool]:
        """原子记录引导请求与 accepted 事件；重复标识仅允许同一文本摘要。"""
        run_id = _validate_run_id(run_id)
        message_id = _validate_run_id(message_id)
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise ValueError("steering text is invalid")
        request_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT run_id,message_id,request_hash,status,code FROM run_steering WHERE run_id=? AND message_id=?",
                (run_id, message_id),
            ).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise ValueError("steering_message_conflict")
                return self._steering_row(existing), False
            count = self._connection.execute(
                "SELECT COUNT(*) FROM run_steering WHERE run_id=?", (run_id,),
            ).fetchone()[0]
            if count >= 100:
                raise ValueError("steering_limit_reached")
            self._connection.execute(
                "INSERT INTO run_steering(run_id,message_id,request_hash,status,code) VALUES(?,?,?,?,NULL)",
                (run_id, message_id, request_hash, "accepted"),
            )
            self._append_steering_event(run_id, message_id, 'accepted')
            row = self._connection.execute(
                "SELECT run_id,message_id,status,code FROM run_steering WHERE run_id=? AND message_id=?",
                (run_id, message_id),
            ).fetchone()
        return self._steering_row(row), True

    def update_steering(
        self, run_id: str, message_id: str, status: str, *, code: str | None = None,
    ) -> dict[str, Any] | None:
        """更新引导回执并同步追加脱敏事件，拒绝回退和不确定后的重放。"""
        run_id = _validate_run_id(run_id)
        message_id = _validate_run_id(message_id)
        if status not in {"delivered", "applied", "rejected", "unknown"}:
            raise ValueError("unsupported steering status")
        if code is not None and (not isinstance(code, str) or not RUN_ID.fullmatch(code)):
            raise ValueError("invalid steering code")
        allowed = {
            "accepted": {"delivered", "rejected", "unknown"},
            "delivered": {"applied", "unknown"},
            "unknown": {"applied"},
            "applied": set(),
            "rejected": set(),
        }
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT run_id,message_id,status,code FROM run_steering WHERE run_id=? AND message_id=?",
                (run_id, message_id),
            ).fetchone()
            if row is None:
                return None
            current = row["status"]
            run = self.get_run(run_id)
            if current == status or run['status'] in {'succeeded', 'failed', 'cancelled'}:
                return self._steering_row(row)
            if status not in allowed.get(current, set()):
                # Worker 确认与控制超时可交错，迟到状态不能覆盖更强的确认。
                return self._steering_row(row)
            self._write_steering_status(run_id, message_id, status, code)
            updated = self._connection.execute(
                "SELECT run_id,message_id,status,code FROM run_steering WHERE run_id=? AND message_id=?",
                (run_id, message_id),
            ).fetchone()
        return self._steering_row(updated)

    def settle_steering(self, run_id: str | None = None, *, code: str = "run_ended") -> list[dict[str, Any]]:
        """将进程不再能确认的 accepted/delivered 引导标为 unknown，不重放文本。"""
        if run_id is not None:
            run_id = _validate_run_id(run_id)
        with self._lock:
            settled = []
            for row in self._pending_steering(run_id):
                result = self.update_steering(row["run_id"], row["message_id"], "unknown", code=code)
                if result:
                    settled.append(result)
        return settled

    def _pending_steering(self, run_id: str | None) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT run_id,message_id FROM run_steering WHERE status IN ('accepted','delivered')"
            + (" AND run_id=?" if run_id else "") + " ORDER BY rowid",
            (run_id,) if run_id else (),
        ).fetchall()

    def _write_steering_status(self, run_id: str, message_id: str, status: str, code: str | None) -> dict[str, Any]:
        self._connection.execute(
            "UPDATE run_steering SET status=?,code=? WHERE run_id=? AND message_id=?",
            (status, code, run_id, message_id),
        )
        return self._append_steering_event(run_id, message_id, status, code)

    def _append_steering_event(self, run_id: str, message_id: str, status: str, code: str | None = None) -> dict[str, Any]:
        """与回执同事务写入公共事件，正文只保留在 SDK 会话历史中。"""
        payload = {'messageId': message_id, 'status': status}
        if code:
            payload['code'] = code
        return self._insert_event(run_id, with_display_name({
            'protocolVersion': 'agent-events/v1', 'runId': run_id,
            'type': f'steering.{status}', 'payload': payload,
        }))

    @staticmethod
    def _steering_row(row: sqlite3.Row) -> dict[str, Any]:
        return {"runId": row["run_id"], "messageId": row["message_id"],
                "status": row["status"], "code": row["code"]}


    def update_runtime_session_ref(self, run_id: str, value: str | None) -> dict[str, Any]:
        """为指定 Run 保存或清空 SDK 会话引用，返回更新后的内部记录。"""
        run_id = _validate_run_id(run_id)
        if value is not None:
            value = str(value).strip()
            if not RUN_ID.fullmatch(value):
                raise ValueError("runtime_session_ref must be an opaque identifier")
        with self._lock:
            cursor = self._connection.execute(
                "UPDATE runs SET runtime_session_ref = ?, updated_at = ? WHERE run_id = ?",
                (value, _now_ms(), run_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Run not found: {run_id}")
            self._connection.commit()
            row = self._connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return self._run_row(row)

    def append_event(self, run_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """将输入事件按敏感字段规则过滤后追加到 Run，返回带序号的事件；相同 eventId 返回已有记录。"""
        with self._lock, self._connection:
            return self._insert_event(run_id, event)

    def _insert_event(self, run_id: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """在调用方持锁的事务中写事件和游标，不提交，与对应的业务状态一起生效。"""
        run_id = _validate_run_id(run_id)
        if not isinstance(event, Mapping):
            raise ValueError("event must be an object")
        event_type = event.get("type")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event.type is required")
        event_id = event.get("eventId", event.get("event_id"))
        if event_id is None:
            event_id = f"evt_{uuid.uuid4().hex}"
        event_id = _validate_run_id(str(event_id))
        occurred = event.get("occurredAt", event.get("occurred_at", _now_ms()))
        if isinstance(occurred, bool) or not isinstance(occurred, (int, float)):
            raise ValueError("event.occurredAt must be numeric")
        clean_event = _redact(dict(event))
        clean_event.pop("sequence", None)
        clean_event.pop("event_id", None)
        clean_event["eventId"] = event_id
        clean_event["occurredAt"] = int(occurred)
        run = self._connection.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        existing = self._connection.execute(
            "SELECT * FROM run_events WHERE run_id = ? AND event_id = ?",
            (run_id, event_id),
        ).fetchone()
        if existing:
            return self._event_row(existing)
        sequence = self._connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence FROM run_events WHERE run_id = ?",
            (run_id,),
        ).fetchone()["next_sequence"]
        self._connection.execute(
            "INSERT INTO run_events(run_id,sequence,event_id,occurred_at,event_json) VALUES (?,?,?,?,?)",
            (run_id, sequence, event_id, int(occurred), _json(clean_event)),
        )
        self._connection.execute(
            "UPDATE runs SET last_sequence = ?, updated_at = ? WHERE run_id = ?",
            (sequence, _now_ms(), run_id),
        )
        row = self._connection.execute(
            "SELECT * FROM run_events WHERE run_id = ? AND sequence = ?", (run_id, sequence)
        ).fetchone()
        return self._event_row(row)

    def events_after(self, run_id: str, after_sequence: int = 0, *, limit: int = 500,
                     event_types: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """按序读取本轮游标之后的事件，可按事件类型筛选后分页。"""
        run_id = _validate_run_id(run_id)
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        type_filter = ''
        if event_types:
            placeholders = ','.join('?' for _ in event_types)
            type_filter = f" AND json_extract(event_json, '$.type') IN ({placeholders})"
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM run_events WHERE run_id = ? AND sequence > ?" + type_filter +
                " ORDER BY sequence LIMIT ?", (run_id, after_sequence, *event_types, limit),
            ).fetchall()
            return [self._event_row(row) for row in rows]

    @staticmethod
    def _run_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        """将数据库行转换为内部 Run 记录，元数据解析失败时使用空对象。"""
        if row is None:
            return None
        try:
            metadata = json.loads(row["metadata_json"])
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        result = {
            "runId": row["run_id"],
            "status": row["status"],
            "tenantId": row["tenant_id"],
            "userId": row["user_id"],
            "businessSessionId": row["business_session_id"],
            "capabilityRef": row["capability_ref"],
            "runtimeSessionRef": row["runtime_session_ref"],
            "lastSequence": int(row["last_sequence"] or 0),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "metadata": metadata,
        }
        if row["error"]:
            result["error"] = row["error"]
        return result

    @staticmethod
    def _event_row(row: sqlite3.Row) -> dict[str, Any]:
        """还原事件并补齐存储序号，内容无法解析时标记为未知事件。"""
        try:
            event = json.loads(row["event_json"])
        except (TypeError, json.JSONDecodeError):
            event = {"type": "unknown"}
        if not isinstance(event, dict):
            event = {"type": "unknown", "payload": event}
        event["eventId"] = row["event_id"]
        event["sequence"] = row["sequence"]
        event["occurredAt"] = row["occurred_at"]
        return event


__all__ = ["RunStore", "STATUSES"]
