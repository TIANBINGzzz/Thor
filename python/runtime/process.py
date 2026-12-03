"""Async process boundary for the Claude Agent SDK worker."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from runtime.config import worker_environment
from runtime.telemetry import performance_event
from runtime.runtime_settings import RUNTIME_SETTINGS


PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKER = PROJECT_ROOT / "python" / "agent_worker.py"


async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
    """接收 Worker 进程，终止其进程树并等待退出；无返回值，已退出时直接结束。"""
    if process.returncode is not None:
        return
    if os.name == "nt" and process.pid:
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(killer.wait(), timeout=5)
        except asyncio.TimeoutError:
            killer.kill()
            await killer.wait()
            if process.returncode is None:
                process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _spawn_worker_process(*, timing_enabled: bool = False) -> asyncio.subprocess.Process:
    """以受控环境启动 agent_worker.py，返回带标准输入、输出和错误管道的子进程。"""
    creation_flags = 0
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        creation_flags = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    child_env = worker_environment()
    if timing_enabled:
        child_env['CCSDK_ENABLE_TIMING'] = '1'
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(WORKER),
        cwd=str(PROJECT_ROOT),
        env=child_env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # SDK 工具结果可能超过 asyncio 的 64 KiB 默认行上限，故与当前 SDK 帧上限一致。
        limit=RUNTIME_SETTINGS.limits.sdk_buffer_bytes,
        creationflags=creation_flags,
        **kwargs,
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    return process


async def stream_agent(payload: dict[str, Any], *, timing_enabled: bool = False) -> AsyncIterator[dict[str, Any]]:
    """将执行 payload 发送给一次性 Worker，逐条产出事件字典，结束或取消时回收进程。"""
    process = await _spawn_worker_process(timing_enabled=timing_enabled)
    saw_done = False
    worker_error: ClientWorkerError | None = None
    stderr_task: asyncio.Task[Any] | None = None

    async def relay_stderr() -> None:
        """异步转发本次 Worker 标准错误，不混入 JSONL 事件流。"""
        while line := await process.stderr.readline():
            message = line.decode("utf-8", errors="replace").strip()
            if message:
                print(f"[python-agent] {message}", file=sys.stderr, flush=True)

    try:
        stderr_task = asyncio.create_task(relay_stderr())
        process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await process.stdin.drain()
        process.stdin.close()
        while line := await process.stdout.readline():
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if event.get("type") == "worker_ready":
                raw = event.get('performance')
                trace = performance_event(raw) if isinstance(raw, dict) else None
                if trace:
                    yield trace
                continue
            if event.get("type") == "worker_done":
                saw_done = True
                continue
            if event.get("type") == "worker_error":
                worker_error = ClientWorkerError("Python Agent 执行失败", code=event.get("code") or "worker_error")
                continue
            yield event
        code = await process.wait()
        await stderr_task
        if worker_error:
            raise worker_error
        if code != 0 or not saw_done:
            raise ClientWorkerError(f"Python Agent worker 退出（code={code}）", code="worker_exited")
    except asyncio.CancelledError:
        await _terminate_process_tree(process)
        raise
    finally:
        if process.returncode is None:
            await _terminate_process_tree(process)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)


class ClientWorkerError(RuntimeError):
    """跨进程边界保留稳定错误码，异常正文仅用于私有诊断。"""

    def __init__(self, message: str, *, code: str = "worker_error") -> None:
        super().__init__(message)
        self.code = code


class ClientWorkerProcess:
    """Persistent JSONL process boundary for one project-owned SDK Client.

    The parent never imports or owns a provider Client.  One reader task owns
    stdout, while the SessionActor owns all commands and decides when a new
    process must be created after a failure.
    """

    def __init__(
        self,
        *,
        start_timeout_ms: int = RUNTIME_SETTINGS.timeouts.worker_start_ms,
        send_timeout_ms: int = RUNTIME_SETTINGS.timeouts.worker_send_ms,
        close_timeout_ms: int = RUNTIME_SETTINGS.timeouts.worker_close_ms,
        initial_payload: dict[str, Any] | None = None,
        timing_enabled: bool = False,
    ) -> None:
        """校验各阶段超时并初始化持久 Worker 通道，此时不启动进程。"""
        for value, name in (
            (start_timeout_ms, "start_timeout_ms"),
            (send_timeout_ms, "send_timeout_ms"),
            (close_timeout_ms, "close_timeout_ms"),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.start_timeout_ms = start_timeout_ms
        self.send_timeout_ms = send_timeout_ms
        self.close_timeout_ms = close_timeout_ms
        self._process: asyncio.subprocess.Process | None = None
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader_task: asyncio.Task[Any] | None = None
        self._stderr_task: asyncio.Task[Any] | None = None
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._timing_enabled = timing_enabled
        self._prewarmed = False
        self._bound = False
        self._connected = False
        self._preconnected_fingerprint: str | None = None
        self.startup_traces: list[dict[str, Any]] = []
        self._on_observation = None
        self._observation_run_id: str | None = None

    def set_observation_callback(self, callback, *, run_id: str | None = None) -> None:
        """绑定当前 Run 的运行中 SDK 启动里程碑。"""
        self._on_observation = callback
        self._observation_run_id = run_id

    @property
    def prewarmed(self) -> bool:
        """返回领取时 Python 是否已导入完成，供计时区分池命中和冷启动。"""
        return self._prewarmed

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        """返回当前 Worker 进程引用，未启动或已回收时返回 None。"""
        return self._process

    @property
    def alive(self) -> bool:
        """检查 Worker 已启动、尚未退出且未标记关闭。"""
        return self._process is not None and self._process.returncode is None and not self._closed

    @property
    def awaiting_connection(self) -> bool:
        """已领取但尚未连接完成的进程优先占用启动资源；失败或关闭后解除。"""
        return not self._closed and not self._connected and (
            self._process is None or self._process.returncode is None
        )

    async def prewarm(self, timeout_ms: int | None = None) -> None:
        """只启动 Python 并等待导入完成，不发送会话配置或连接 SDK。"""
        if self._process is not None or self._closed or self._bound:
            raise ClientWorkerError("Client worker 已经启动")
        try:
            self._process = await _spawn_worker_process(timing_enabled=True) if self._timing_enabled else await _spawn_worker_process()
            self._reader_task = asyncio.create_task(self._read_stdout(), name="ccsdk-client-stdout")
            self._stderr_task = asyncio.create_task(self._relay_stderr(), name="ccsdk-client-stderr")
            budget = self.start_timeout_ms if timeout_ms is None else timeout_ms
            event = await asyncio.wait_for(self.next_event(), budget / 1000)
            if event.get('type') != 'worker_ready':
                raise ClientWorkerError('Client worker 预热协议无效')
            self._prewarmed = True
            if isinstance(event.get('performance'), dict):
                self.startup_traces.append(event['performance'])
        except asyncio.TimeoutError as error:
            await self.terminate()
            raise ClientWorkerError('Client worker 预热超时', code='worker_start_timeout') from error
        except BaseException:
            await self.terminate()
            raise

    async def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        """给全新或预热 Worker 绑定一次配置，在同一启动预算内等待 SDK 就绪。"""
        if self._bound or self._closed:
            raise ClientWorkerError("Client worker 已经绑定或关闭")
        if self._connected:
            if payload.get('resume') or payload.get('_client_connection_fingerprint') != self._preconnected_fingerprint:
                raise ClientWorkerError('预连接 Client 的固定配置不匹配或需要恢复历史')
            self._bound = True
            # 预连接阶段的耗时不属于本轮请求。
            self.startup_traces.clear()
            self.set_observation_callback(None)
            return {'type': 'client_ready', 'state': 'ready'}
        deadline = time.monotonic() + self.start_timeout_ms / 1000
        phase = 'client_connect'
        try:
            if not self._prewarmed:
                phase = 'worker_prewarm'
                remaining = max(1, int((deadline - time.monotonic()) * 1000))
                await self.prewarm(timeout_ms=remaining)
                phase = 'client_connect'
            self._bound = True
            initial = dict(payload)
            initial["mode"] = "client"
            initial.setdefault('connect_timeout_ms', max(1000, self.start_timeout_ms - self.close_timeout_ms))
            await self.send(initial)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                event = await asyncio.wait_for(self.next_event(), remaining)
                if event.get("type") == "client_ready":
                    self._connected = True
                    if isinstance(event.get('performance'), dict):
                        self.startup_traces.append(event['performance'])
                    return event
                if event.get("type") == "performance":
                    trace = performance_event(event)
                    if trace:
                        if trace.get('scope') == 'worker_start' and 'connect_begin' in trace.get('elapsedMs', {}):
                            phase = 'sdk_connect'
                        if not trace.get('live'):
                            self.startup_traces.append(trace)
                        if trace.get('live') and self._on_observation is not None:
                            try:
                                self._on_observation(self._observation_run_id or str(payload.get('run_id', '')), trace)
                            except Exception:
                                pass
                    continue
                if event.get('type') == 'diagnostic' and self._on_observation is not None:
                    try:
                        self._on_observation(self._observation_run_id or str(payload.get('run_id', '')), event)
                    except Exception:
                        pass
                if event.get("type") in {"client_error", "worker_error"}:
                    code = event.get("code") or "sdk_connection_error"
                    # SDK 的超时码不含阶段；握手期间失败尚未开始模型执行。
                    if code == "sdk_timeout":
                        code = "sdk_connection_timeout"
                    raise ClientWorkerError("Client worker 连接失败", code=code)
        except asyncio.TimeoutError as error:
            self._emit_start_diagnostic(phase)
            await self.terminate()
            raise ClientWorkerError("Client worker 连接超时", code="sdk_connection_timeout") from error
        except asyncio.CancelledError:
            await self.terminate()
            raise
        except ClientWorkerError as error:
            if phase == 'worker_prewarm' and error.code == 'worker_start_timeout':
                self._emit_start_diagnostic(phase)
            await self.terminate()
            raise
        except Exception:
            await self.terminate()
            raise
        finally:
            self.set_observation_callback(None)

    def _emit_start_diagnostic(self, phase: str) -> None:
        """在父层预算截断前保留无秘密的启动阶段证据。"""
        callback = self._on_observation
        if callback is None:
            return
        try:
            callback(self._observation_run_id or '', {
                'type': 'diagnostic',
                'scope': 'worker_start_timeout',
                'exceptionType': 'TimeoutError',
                'message': 'Client worker 启动预算耗尽',
                'phase': phase,
                'timeoutMs': self.start_timeout_ms,
            })
        except Exception:
            pass

    async def preconnect(self, payload: dict[str, Any]) -> None:
        """预连接没有业务身份的 Client；领取只绑定一次，不能用于恢复已有历史。"""
        if payload.get('credentials') or payload.get('resume'):
            raise ClientWorkerError('预连接不得携带业务凭据或历史')
        await self.start(payload)
        self._preconnected_fingerprint = payload.get('_client_connection_fingerprint')
        self._bound = False

    async def send(self, message: dict[str, Any]) -> None:
        """将命令字典以 UTF-8 JSONL 写入 Worker，串行保护写入；无返回值，通道故障时抛出异常。"""
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None or self._closed:
            raise ClientWorkerError("Client worker 不可用", code="worker_unavailable")
        if not isinstance(message, dict):
            raise ValueError("Client worker message must be an object")
        encoded = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                process.stdin.write(encoded)
                await asyncio.wait_for(process.stdin.drain(), self.send_timeout_ms / 1000)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as error:
                raise ClientWorkerError("Client worker 写入超时", code="worker_send_timeout") from error
            except (BrokenPipeError, ConnectionError) as error:
                raise ClientWorkerError("Client worker 通道已关闭", code="worker_exited") from error

    async def next_event(self) -> dict[str, Any]:
        """等待并返回队列中的下一条 Worker 事件，无额外输入；遇到进程退出标记时抛出异常。"""
        event = await self._events.get()
        if event.get("type") == "worker_exit":
            code = event.get("code")
            raise ClientWorkerError(f"Client worker 退出（code={code}）", code="worker_exited")
        return event

    async def terminate(self) -> None:
        """终止持久 Worker 并回收读写后台任务，无额外输入和返回值。"""
        process = self._process
        self._closed = True
        if process is not None:
            await _terminate_process_tree(process)
        tasks = [task for task in (self._reader_task, self._stderr_task) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._reader_task = None
        self._stderr_task = None
        self._process = None
        self._prewarmed = False

    async def close(self) -> None:
        """请求 Worker 正常关闭并限时等待确认，最后回收进程，无额外输入和返回值。"""
        if self._process is None:
            self._closed = True
            return
        try:
            if self.alive:
                await self.send({"type": "client_close"})
                # 关闭输入使 Worker 的阻塞 stdin reader 能退出；仅收到 client_closed
                # 不代表 Python 默认执行器中的读取线程已经结束。
                self._process.stdin.close()
                deadline = time.monotonic() + self.close_timeout_ms / 1000
                while time.monotonic() < deadline:
                    try:
                        event = await asyncio.wait_for(self.next_event(), max(0.01, deadline - time.monotonic()))
                    except (ClientWorkerError, asyncio.TimeoutError):
                        break
                    if event.get("type") == "client_closed":
                        break
        finally:
            await self.terminate()

    async def _read_stdout(self) -> None:
        """持续读取 Worker 标准输出，将合法 JSON 事件和退出标记放入内部队列；无返回值。"""
        process = self._process
        if process is None or process.stdout is None:
            return
        try:
            while line := await process.stdout.readline():
                try:
                    event = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(event, dict):
                    await self._events.put(event)
        finally:
            code = await process.wait()
            await self._events.put({"type": "worker_exit", "code": code})

    async def _relay_stderr(self) -> None:
        """读取 Worker 标准错误并添加来源前缀转发到父进程标准错误，无返回值。"""
        process = self._process
        if process is None or process.stderr is None:
            return
        while line := await process.stderr.readline():
            message = line.decode("utf-8", errors="replace").strip()
            if message:
                print(f"[python-client-agent] {message}", file=sys.stderr, flush=True)
