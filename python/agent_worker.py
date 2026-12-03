#!/usr/bin/env python3
"""Run one Claude Agent SDK query and emit normalized events as JSON Lines.

The FastAPI service owns authentication, sessions, files, and browser SSE.
This process owns only the Python Agent SDK call. Keeping the boundary as JSONL
lets the two runtimes evolve independently while preserving the existing UI
event contract.
"""

from __future__ import annotations

# 配置必须先于 Runtime/SDK 导入，避免 Worker 使用镜像默认预算或读取宿主秘密。
import os
import json
from runtime.deployment_config import WORKER_CONFIGURATION_ENV, install_worker_configuration
if WORKER_CONFIGURATION_ENV in os.environ:
    install_worker_configuration(json.loads(os.environ.pop(WORKER_CONFIGURATION_ENV)))

import asyncio
import sys
import time
from dataclasses import dataclass
from typing import Any

_BOOT_ORIGIN = (time.perf_counter(), time.process_time())

from runtime.config import (
    build_options,
    build_client_options,
    create_run_services,
    isolated_sdk_environment,
    missing_environment,
    prepare_capability_assets,
)
from runtime.claude_sdk import (
    ClientState,
    ClientTurnPolicy,
    ClaudeSDKClient,
    SDKError,
    SDKTimeoutError,
    SDKToolScope,
    normalize_message,
    stream_query,
)
from runtime.chart_delivery import ChartDelivery
from runtime.tool_services import ToolServices
from runtime.mcp_auth import MCPAuthError
from runtime.telemetry import Timing, exception_event
from runtime.runtime_settings import RUNTIME_SETTINGS
from runtime.protocol import SteeringRequest
from runtime.run_budget import RunBudget, BudgetExceeded
DEFAULT_TIMEOUT_MS = RUNTIME_SETTINGS.timeouts.execution_ms

# 父进程以UTF-8收发JSONL；Windows默认GBK会使中文提示词乱码或解析失败。
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="strict")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="strict")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

TEXT_LIMIT = 2000
NOISE = {
    "status",
    "thinking_tokens",
    "session_state_changed",
    "background_tasks_changed",
    "commands_changed",
    "files_persisted",
}


def clip(value: Any) -> str:
    """将输入值转为文本并按 TEXT_LIMIT 截断，返回适合事件展示的字符串。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(value) <= TEXT_LIMIT else f"{value[:TEXT_LIMIT]}…"


def scope_of(message: Any) -> str:
    """接收 SDK 消息，根据父工具引用返回 main 或 sub:<工具调用标识> 作用域。"""
    normalized = normalize_message(message)
    parent = normalized.parent_tool_use_id
    return f"sub:{parent}" if parent else "main"


def emit(event: dict[str, Any]) -> None:
    """将事件字典写为一行 UTF-8 JSON 并立即刷新标准输出，无返回值。"""
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_performance(timing: Timing) -> None:
    """诊断输出失败不遮盖执行结果，也不跳过凭据和数据服务清理。"""
    event = timing.event()
    if event is not None:
        try:
            emit(event)
        except Exception:
            pass


def emit_live_performance(timing: Timing) -> None:
    """每次首次里程碑仅发送快照，不在同一进程的计时区间结束前造 Span。"""
    event = timing.event()
    if event is not None:
        try:
            emit({**event, 'live': True})
        except Exception:
            pass


def emit_diagnostic(error: BaseException, timing: Timing | None, payload: Any, *, scope: str) -> None:
    """异常证据仅进入私有观测；凭据显式脱敏，观测失败不替换原执行错误。"""
    if not ((timing is not None and timing.active) or os.environ.get('CCSDK_ENABLE_TIMING') == '1'):
        return
    try:
        credentials = payload.get('credentials') if isinstance(payload, dict) else None
        bearer = credentials.get('platformBearer') if isinstance(credentials, dict) else None
        event = exception_event(error, scope=scope, secrets=(bearer,) if bearer else ())
        if not bearer and scope.endswith(('_disconnect', '_cleanup')):
            # 清理异常可能发生在本轮凭据进入 Worker 前；只保留类型和调用位置，
            # 避免上游异常文本把业务凭据或响应正文带入私有观测。
            for detail in (event, *event.get('causes', ())):
                detail['message'] = 'SDK 资源清理失败'
        emit(event)
    except Exception:
        pass


def event_from_stream(message: Any, streaming: dict[str, str]) -> list[dict[str, Any]]:
    """接收增量消息和流状态，更新各作用域的消息标识，返回文本或思考增量事件列表。"""
    normalized = normalize_message(message)
    if normalized.kind != "stream":
        return []
    raw = normalized.data.get("event") or {}
    event_type = raw.get("type")
    scope = f"sub:{normalized.parent_tool_use_id}" if normalized.parent_tool_use_id else "main"

    if event_type == "message_start":
        message_id = (raw.get("message") or {}).get("id")
        if message_id:
            streaming[scope] = message_id
            return [{"type": "assistant_turn", "scope": scope, "messageId": message_id}]
        return []
    if event_type == "message_stop":
        streaming.pop(scope, None)
        return []

    if event_type == "content_block_delta":
        delta = raw.get("delta") or {}
        if delta.get("type") == "text_delta" and delta.get("text"):
            return [{"type": "text", "scope": scope, "text": delta["text"]}]
        if delta.get("type") == "thinking_delta" and delta.get("thinking"):
            return [{"type": "thinking", "scope": scope, "text": delta["thinking"]}]
    return []


def events_from_assistant(message: Any, streaming: dict[str, str]) -> list[dict[str, Any]]:
    """接收助手消息和流状态，返回文本、思考及工具调用事件，跳过已流式发送的同一消息文本。"""
    normalized = normalize_message(message)
    if normalized.kind != "assistant":
        return []
    events: list[dict[str, Any]] = []
    scope = scope_of(normalized)
    message_id = normalized.data.get("message_id")
    for block in normalized.data.get("content") or []:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and block.get("text") and streaming.get(scope) != message_id:
            events.append({"type": "text", "scope": scope, "text": block["text"]})
        elif block_type == "thinking" and block.get("thinking"):
            events.append({"type": "thinking", "scope": scope, "text": block["thinking"]})
        elif block_type == "tool_use":
            events.append({
                "type": "tool_use",
                "scope": scope,
                "id": block.get("id"),
                **({"messageId": message_id} if message_id else {}),
                "name": block.get("name"),
                "input": clip(block.get("input")),
            })
    return events


def events_from_user(message: Any) -> list[dict[str, Any]]:
    """接收 SDK 用户消息，提取其中的工具结果并返回事件列表；无工具结果时返回空列表。"""
    normalized = normalize_message(message)
    if normalized.kind != "user":
        return []
    events: list[dict[str, Any]] = []
    scope = scope_of(normalized)
    content = normalized.data.get("content")
    if not isinstance(content, list):
        return events
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            events.append({
                "type": "tool_result",
                "scope": scope,
                "id": block.get("tool_use_id"),
                "isError": block.get("is_error") is True,
                "text": clip(block.get("content")),
            })
    return events


def events_from_system(message: Any) -> list[dict[str, Any]]:
    """接收系统消息，过滤高频状态通知，返回初始化、任务进展或上下文压缩等事件列表。"""
    normalized = normalize_message(message)
    if normalized.kind != "system":
        return []
    subtype = normalized.data.get("subtype")
    data = normalized.data.get("data") or {}
    scope = f"sub:{data['parent_tool_use_id']}" if data.get("parent_tool_use_id") else "main"

    if subtype in NOISE:
        return []
    if subtype == "init":
        return [{
            "type": "init",
            "sessionId": data.get("session_id"),
            "model": data.get("model"),
            "cwd": data.get("cwd"),
            "permissionMode": data.get("permissionMode") or data.get("permission_mode"),
            "tools": len(data.get("tools") or []),
            "skills": data.get("skills") or [],
            "agents": data.get("agents") or [],
            "commands": data.get("slash_commands") or [],
            "mcpServers": data.get("mcp_servers") or [],
        }]
    if subtype == "task_started":
        return [{
            "type": "activity",
            "scope": scope,
            "label": f"子代理启动 {data.get('subagent_type')}" if data.get("subagent_type") else "任务启动",
            "detail": data.get("description") or data.get("capability_ref") or "",
        }]
    if subtype == "task_progress":
        usage = data.get("usage") or {}
        return [{
            "type": "tool_progress",
            "scope": scope,
            "id": data.get("tool_use_id") or data.get("task_id"),
            "seconds": round(float(usage.get("duration_ms", 0)) / 1000),
        }]
    if subtype == "compact_boundary":
        return [{"type": "activity", "scope": scope, "label": "上下文压缩", "detail": ""}]
    return [{"type": "activity", "scope": scope, "label": f"system/{subtype}", "detail": ""}]


def events_from_result(message: Any) -> list[dict[str, Any]]:
    """接收 SDK 结果消息，返回包含成功状态、耗时及用量的结果事件列表。"""
    normalized = normalize_message(message)
    if normalized.kind != "result":
        return []
    data = normalized.data
    usage = data.get("model_usage") or {}
    input_tokens = sum(int(item.get("inputTokens", item.get("input_tokens", 0))) for item in usage.values() if isinstance(item, dict))
    output_tokens = sum(int(item.get("outputTokens", item.get("output_tokens", 0))) for item in usage.values() if isinstance(item, dict))
    ok = data.get("subtype") == "success" and not data.get("is_error")
    return [{
        "type": "result",
        "ok": ok,
        "subtype": data.get("subtype"),
        "sessionId": data.get("session_id"),
        "durationMs": data.get("duration_ms"),
        "turns": data.get("num_turns"),
        "costUsd": data.get("total_cost_usd"),
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "message": "" if ok else "; ".join(data.get("errors") or []) or data.get("result") or f"执行结束：{data.get('subtype')}",
    }]


def message_events(message: Any, streaming: dict[str, str]) -> list[dict[str, Any]]:
    """按输入 SDK 消息类型分派转换器，返回 Worker 事件列表，并按需更新传入的流状态。"""
    normalized = normalize_message(message)
    if normalized.kind == "stream":
        return event_from_stream(normalized, streaming)
    if normalized.kind == "assistant":
        return events_from_assistant(normalized, streaming)
    if normalized.kind == "user":
        return events_from_user(normalized)
    if normalized.kind == "system":
        return events_from_system(normalized)
    if normalized.kind == "result":
        return events_from_result(normalized)
    return []


def _run_message_events(message, streaming, policy, mcp_errors):
    """两种 Worker 共用同一交付口：正文只属于自由回答；结构化结果须由本轮 Stop 验收。"""
    normalized = normalize_message(message)
    if policy is not None and policy.structured:
        policy.observe_answer(normalized)
    for event in message_events(normalized, streaming):
        if policy is not None and policy.structured:
            if event['type'] == 'text':
                continue
            if event['type'] == 'result':
                event.update(policy.output_result(normalized))
        yield mcp_result_event(event, mcp_errors)


@dataclass
class ClientResponse:
    """取消仍须读到 Result；此结果只在响应安全结束后返回。"""
    session_id: str | None = None
    cancelled: bool = False
    close_requested: bool = False
    stop_deadline: float | None = None


async def _read_client_commands(queue: asyncio.Queue[dict[str, Any]]) -> None:
    """异步读取标准输入中的 JSONL 命令并放入指定队列；无返回值，输入结束时发送关闭标记。"""

    while True:
        line = await asyncio.to_thread(sys.stdin.readline)
        if not line:
            await queue.put({"type": "worker_stdin_closed"})
            return
        try:
            value = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            await queue.put({"type": "invalid_command"})
            continue
        if isinstance(value, dict):
            await queue.put(value)
        else:
            await queue.put({"type": "invalid_command"})


def _client_command_run_id(command: dict[str, Any]) -> str:
    """从命令字典提取 run_id 或 runId，返回字符串，缺失时返回空串。"""
    value = command.get("run_id") or command.get("runId") or ""
    return str(value)


def _client_error_code(error: BaseException) -> str:
    """接收执行异常，返回稳定的 Client 错误码，不包含异常详情。"""
    if isinstance(error, MCPAuthError):
        return 'mcp_authentication_error'
    if isinstance(error, BudgetExceeded):
        return error.code
    if isinstance(error, SDKError):
        return error.code
    if isinstance(error, asyncio.TimeoutError):
        return "sdk_timeout"
    return "sdk_execution_error"


async def _receive_client_response(
    client: ClaudeSDKClient,
    command: dict[str, Any],
    streaming: dict[str, str],
    command_queue: asyncio.Queue[dict[str, Any]],
    deadline: float | None,
    chart_delivery: ChartDelivery | None = None,
    mcp_errors: list | None = None,
    timing: Timing | None = None,
    tool_scope: SDKToolScope | None = None,
    budget: RunBudget | None = None,
    policy: ClientTurnPolicy | None = None,
) -> ClientResponse:
    """接收 Client、当前命令、流状态和控制队列，输出回复事件并返回最后的 SDK 会话标识。

    子 Task 仅读取下一条回复；interrupt 等生命周期操作始终由本协程的所属 Task 执行。
    """

    iterator = client.receive_response(timeout_ms=None if deadline is None else max(1, int((deadline - time.monotonic()) * 1000)))
    budget_task = asyncio.create_task(budget.exceeded.wait()) if budget is not None else None
    next_task: asyncio.Task[Any] | None = None
    command_task: asyncio.Task[Any] | None = None
    completed = False
    response = ClientResponse()
    try:
        next_task = asyncio.create_task(iterator.__anext__(), name="ccsdk-client-response")
        command_task = asyncio.create_task(command_queue.get(), name="ccsdk-client-control")
        while True:
            if command_task is None:
                command_task = asyncio.create_task(command_queue.get(), name="ccsdk-client-control")
            wait_set = {next_task, command_task}
            if budget_task is not None: wait_set.add(budget_task)
            remaining = None if response.stop_deadline is None else max(0, response.stop_deadline - time.monotonic())
            done, _ = await asyncio.wait(wait_set, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise SDKTimeoutError('Claude SDK 中断收尾超时')
            if budget_task in done:
                raise BudgetExceeded(budget.reason)
            # 响应和控制可能同时就绪；不能因读取正文而丢弃已出队的取消命令。
            if command_task in done:
                command_value = command_task.result()
                command_task = None
                command_type = command_value.get('type')
                current_run = _client_command_run_id(command_value) == _client_command_run_id(command)
                if (command_type == 'client_cancel' and current_run) or command_type in {'client_close', 'worker_stdin_closed'}:
                    response.close_requested |= command_type in {'client_close', 'worker_stdin_closed'}
                    if not response.cancelled:
                        response.cancelled = True
                        response.stop_deadline = min(deadline or float('inf'),
                            time.monotonic() + RUNTIME_SETTINGS.timeouts.worker_control_ms / 1000)
                        if policy is not None:
                            policy.cancel()
                        if tool_scope is not None:
                            tool_scope.stop(cancel=True)
                        # Result 与取消同时到达时，包装层可能已进入 READY，无须再中断。
                        if client.state == ClientState.RUNNING:
                            async with asyncio.timeout_at(response.stop_deadline):
                                await client.interrupt()
                elif command_type == 'client_steer':
                    ack = {'type': 'client_steer_ack', 'run_id': _client_command_run_id(command_value),
                           'message_id': command_value.get('message_id')}
                    if not current_run or response.cancelled or client.state != ClientState.RUNNING:
                        emit({**ack, 'status': 'rejected', 'code': 'run_not_active'})
                    else:
                        try:
                            steering = SteeringRequest.from_dict({
                                'messageId': command_value.get('message_id'),
                                'input': {'text': command_value.get('text')},
                            })
                        except ValueError:
                            emit({**ack, 'status': 'rejected', 'code': 'invalid_steering'})
                        else:
                            try:
                                if policy is not None:
                                    policy.discard_candidate()
                                await client.steer(steering.text, steering.message_id,
                                    session_id=str(command.get('session_id') or 'default'))
                            except BaseException:
                                emit({**ack, 'status': 'unknown', 'code': 'sdk_steering_failed'})
                                raise
                            emit({**ack, 'status': 'delivered'})
                elif command_type in {'client_query', 'client_cancel'}:
                    emit({'type': 'client_error', 'run_id': _client_command_run_id(command_value), 'code': 'client_busy'})
            if next_task in done:
                try:
                    message = next_task.result()
                except StopAsyncIteration as error:
                    raise SDKError("Claude SDK response stream 提前结束") from error
                normalized = normalize_message(message)
                if budget is not None:
                    budget.observe(normalized)
                    if budget.reason: raise BudgetExceeded(budget.reason)
                if normalized.kind == 'steering':
                    emit({'type': 'client_steer_ack', 'run_id': _client_command_run_id(command),
                          'message_id': normalized.data['messageId'], 'status': 'applied'})
                if timing is not None:
                    timing.mark('first_message')
                if normalized.session_id:
                    response.session_id = normalized.session_id
                for event in ([] if response.cancelled else _run_message_events(normalized, streaming, policy, mcp_errors)):
                    if timing is not None and event.get('type') in {'text', 'thinking'} and isinstance(event.get('text'), str) and event['text'].strip():
                        stage = 'first_' + event['type']
                        timing.mark(stage)
                    # ChartDelivery 会补发 Mermaid 正文；固定 JSON 输出没有这个交付面。
                    (chart_delivery.emit if chart_delivery and not (policy and policy.structured) else emit)(event)
                if normalized.kind == "result":
                    response.close_requested |= not getattr(client, 'reusable', True)
                    completed = True
                    return response
                next_task = asyncio.create_task(iterator.__anext__(), name="ccsdk-client-response")
    finally:
        if command_task is not None and command_task.done() and not command_task.cancelled():
            command_queue.put_nowait(command_task.result())
        if command_task is not None and not command_task.done():
            command_task.cancel()
        if next_task is not None and not next_task.done():
            next_task.cancel()
        if budget_task is not None and not budget_task.done(): budget_task.cancel()
        pending = [task for task in (command_task, next_task, budget_task) if task is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await iterator.aclose()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            emit_diagnostic(error, timing, command, scope='worker_client_response_cleanup')
            if completed:
                raise


async def _drain_run_tools(tool_scope, data_services, deadline):
    """收尾有统一时限；工具超时也必须撤销数据连接，随后退役 Worker。"""
    try:
        await tool_scope.drain(timeout_ms=max(0, (deadline - time.monotonic()) * 1000))
    finally:
        if data_services is not None:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await data_services.close()


async def run_client(initial: dict[str, Any]) -> None:
    """接收初始配置并持有一个 SDK Client，串行处理标准输入命令，将回复和控制结果写入 JSONL；无返回值。"""

    startup = Timing('worker_start')
    startup.on_mark = lambda _stage, _elapsed: emit_live_performance(startup)
    diagnostic_payload, diagnostic_timing = initial, startup

    def terminal(event, timing):
        """先输出本轮计时再输出终态，防止剩余事件被下一 Run 错领。"""
        timing.mark('completed')
        emit_performance(timing)
        emit(event)

    missing = missing_environment()
    if missing:
        emit({"type": "client_error", "code": "configuration_error"})
        return
    policy = ClientTurnPolicy()
    options = build_client_options(initial, policy)
    client = ClaudeSDKClient(
        options,
        connect_timeout_ms=initial.get("connect_timeout_ms", RUNTIME_SETTINGS.timeouts.worker_start_ms),
        query_timeout_ms=initial.get("query_timeout_ms", DEFAULT_TIMEOUT_MS),
        receive_timeout_ms=initial.get("receive_timeout_ms", DEFAULT_TIMEOUT_MS),
        disconnect_timeout_ms=initial.get("disconnect_timeout_ms", RUNTIME_SETTINGS.timeouts.worker_close_ms),
    )
    startup.mark('configured')
    command_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    reader_task = asyncio.create_task(_read_client_commands(command_queue), name="ccsdk-client-stdin")
    tool_services = None
    tool_scope = SDKToolScope()
    chart_delivery = ChartDelivery(emit)
    mcp_errors = []
    client_closed = False

    async def disconnect(*, observe=True):
        """退出清理在终态前完成；空闲关闭没有活动 Run，不向上轮补发证据。"""
        nonlocal client_closed
        if client_closed or client.state in {ClientState.CLOSED, ClientState.NEW}:
            return None
        try:
            await client.disconnect()
        except Exception as error:
            if observe:
                emit_diagnostic(error, diagnostic_timing, diagnostic_payload, scope='worker_client_disconnect')
            return error
        finally:
            client_closed = True
        return None

    try:
        startup.mark('connect_begin')
        with isolated_sdk_environment():
            await client.connect()
        startup.mark('connected')
        emit({"type": "client_ready", "state": client.state.value, 'performance': startup.event()})
        while True:
            command = await command_queue.get()
            command_type = command.get("type")
            if command_type in {"client_close", "worker_stdin_closed"}:
                error = await disconnect(observe=False)
                emit({"type": "client_error", "code": _client_error_code(error)} if error else
                     {"type": "client_closed", "state": client.state.value})
                return
            if command_type == 'client_steer':
                emit({'type': 'client_steer_ack', 'run_id': _client_command_run_id(command),
                      'message_id': command.get('message_id'), 'status': 'rejected', 'code': 'run_not_active'})
                continue
            if command_type != "client_query":
                emit({"type": "client_error", "run_id": _client_command_run_id(command), "code": "invalid_command"})
                continue

            if configuration := command.get('_capability_assets', {}).get('_configuration'):
                install_worker_configuration(configuration)
            run_id = _client_command_run_id(command)
            timing = Timing('worker_run', active=startup.active)
            timing.on_mark = lambda _stage, _elapsed: emit_live_performance(timing)
            diagnostic_payload, diagnostic_timing = command, timing
            chart_delivery.reset()
            mcp_errors.clear()
            prompt = command.get("prompt")
            streaming: dict[str, str] = {}
            timeout_value = command.get("timeout_ms", command.get("timeoutMs", DEFAULT_TIMEOUT_MS))
            if isinstance(timeout_value, bool) or not isinstance(timeout_value, int) or timeout_value <= 0:
                emit({"type": "client_error", "run_id": run_id, "code": "configuration_error"})
                continue
            data_services = None
            response = ClientResponse()
            failed = False
            try:
                deadline = time.monotonic() + timeout_value / 1000
                async with asyncio.timeout(timeout_value / 1000):
                    # 工具工厂在私有 Worker 环境中取配置，连接/查询时才切换 SDK 白名单。
                    assets = prepare_capability_assets(command)
                    if tool_services is None:
                        tool_services = ToolServices(assets, command.get('credentials'))
                    else:
                        tool_services.configure(assets, command.get('credentials'))
                    data_services = create_run_services(command)
                    if data_services:
                        await data_services.bind(command)
                        prompt = data_services.prepare_prompt(str(prompt or ""))
                    tool_scope.start()
                    with tool_scope.capture():
                        options = build_options(command, data_services=data_services,
                            artifact_sink=lambda event: emit(event) if tool_scope.active else None,
                            chart_sink=lambda value: chart_delivery.record(value) if tool_scope.active else None,
                            source_sink=lambda event: emit(event) if tool_scope.active else None,
                            mcp_error_sink=lambda detail=None: mcp_errors.append(detail or {'stage': 'mcp_tool'}), tool_services=tool_services)
                    policy.bind(options, output_schema=assets.get('capability', {}).get('outputSchema'),
                                read_roots=command.get('_builtin_read_roots'))
                    policy.budget = RunBudget(assets.get('runtime', {}))
                    timing.mark('bound')
                    with isolated_sdk_environment():
                        await client.configure_turn(options)
                        # This internal marker follows successful SDK control
                        # updates; the parent persists only non-secret settings.
                        emit({'type': 'client_runtime_applied'})
                        timing.mark('configured')
                        timing.mark('query_begin')
                        await client.query(str(prompt or ""), session_id=str(command.get("session_id") or "default"))
                        timing.mark('query_sent')
                        emit({'type': 'client_input_ready', 'run_id': run_id})
                        response = await _receive_client_response(
                            client, command, streaming, command_queue, deadline,
                            chart_delivery, mcp_errors, timing, tool_scope, policy.budget, policy,
                        )
                outcome = {"type": "client_run_cancelled" if response.cancelled else "client_run_completed",
                           "run_id": run_id, "session_id": response.session_id}
            except (asyncio.TimeoutError, SDKTimeoutError) as error:
                emit_diagnostic(error, timing, command, scope='worker_client_run')
                outcome = {"type": "client_error", "run_id": run_id, "code": "sdk_timeout"}
                failed = True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                emit_diagnostic(error, timing, command, scope='worker_client_run')
                outcome = {"type": "client_error", "run_id": run_id, "code": _client_error_code(error)}
                failed = True
            finally:
                policy.clear()
                tool_scope.stop(cancel=failed)
                cleanup_deadline = response.stop_deadline or (time.monotonic() + RUNTIME_SETTINGS.timeouts.worker_control_ms / 1000)
                try:
                    await _drain_run_tools(tool_scope, data_services, cleanup_deadline)
                except Exception as error:
                    emit_diagnostic(error, timing, command, scope='worker_client_cleanup')
                    # 收尾仍记录诊断，但不能遮盖最先导致本轮失败的原因。
                    if not failed:
                        outcome = {"type": "client_error", "run_id": run_id, "code": _client_error_code(error)}
                    failed = True
                finally:
                    if tool_services is not None:
                        tool_services.clear()
            # 终态是下一轮的放行屏障，必须排在工具、凭据清理之后。
            if not getattr(client, 'reusable', True):
                # 未确认的运行中输入不能把残留会话交给后续 Run；普通 SDK 失败沿用原终态事件。
                outcome['reusable'] = False
            if failed or response.close_requested:
                await disconnect()
            terminal(outcome, timing)
            diagnostic_payload, diagnostic_timing = None, None
            if failed or response.close_requested:
                return
    except asyncio.CancelledError:
        raise
    except Exception as error:
        emit_diagnostic(error, diagnostic_timing, diagnostic_payload, scope='worker_client')
        await disconnect()
        emit({"type": "client_error", "code": _client_error_code(error)})
    finally:
        policy.clear()
        tool_scope.stop(cancel=True)
        if tool_services is not None:
            tool_services.clear()
        await disconnect(observe=diagnostic_payload is not None)
        reader_task.cancel()
        await asyncio.gather(reader_task, return_exceptions=True)


def mcp_result_event(event, failures):
    """上游失败保留失败终态，并与 SDK 本身的执行异常区分。"""
    if event.get('type') == 'result' and failures and event.get('code') != 'execution_budget_exceeded':
        summary = []
        for failure in failures[:8]:
            if not isinstance(failure, dict):
                failure = {'stage': 'mcp_tool'}
            summary.append({key: failure[key] for key in ('stage', 'operation', 'failureKind')
                            if isinstance(failure.get(key), str)})
        return {**{k: v for k, v in event.items() if k != 'structuredResult'}, 'ok': False, 'code': 'upstream_service_error',
                'message': '上游服务调用失败', 'failureSummary': summary}
    return event


async def run(payload: dict[str, Any]) -> None:
    """接收包含提示词和执行配置的 payload，执行一次 SDK query，并向标准输出写入事件；无返回值。"""
    if configuration := payload.get('_capability_assets', {}).get('_configuration'):
        install_worker_configuration(configuration)
    timing = Timing('worker_run')
    timing.on_mark = lambda _stage, _elapsed: emit_live_performance(timing)
    missing = missing_environment()
    if missing:
        raise RuntimeError('数据库模型配置不完整')
    data_services = create_run_services(payload)
    streaming: dict[str, str] = {}
    # The SDK merges ``options.env`` with the worker process environment.  Keep
    # secrets loaded for configuration construction out of the provider CLI.
    timeout_ms = payload.get("timeout_ms", payload.get("timeoutMs", DEFAULT_TIMEOUT_MS))
    tool_services = None
    tool_scope = SDKToolScope()
    policy = ClientTurnPolicy()
    primary_error = None
    try:
        assets = prepare_capability_assets(payload)
        tool_services = ToolServices(assets, payload.get('credentials'))
        prompt = payload['prompt']
        if data_services:
            await data_services.bind(payload)
            prompt = data_services.prepare_prompt(prompt)
        chart_delivery = ChartDelivery(emit)
        mcp_errors = []
        tool_scope.start()
        with tool_scope.capture():
            options = build_options(payload, data_services=data_services,
                                    artifact_sink=lambda event: emit(event) if tool_scope.active else None,
                                    chart_sink=lambda value: chart_delivery.record(value) if tool_scope.active else None,
                                    source_sink=lambda event: emit(event) if tool_scope.active else None,
                                    mcp_error_sink=lambda detail=None: mcp_errors.append(detail or {'stage': 'mcp_tool'}), tool_services=tool_services,
                                    turn_policy=policy)
        policy.budget = RunBudget(assets.get('runtime', {}))
        timing.mark('bound')
        pending_result = None
        with isolated_sdk_environment():
            timing.mark('query_begin')
            async for message in policy.budget.watch(stream_query(prompt, options, timeout_ms=timeout_ms)):
                timing.mark('first_message')
                for event in _run_message_events(message, streaming, policy, mcp_errors):
                    if event.get('type') in {'text', 'thinking'} and isinstance(event.get('text'), str) and event['text'].strip():
                        stage = 'first_' + event['type']
                        timing.mark(stage)
                    if policy.structured and event['type'] == 'result':
                        # Query 可能提前结束或给出多个 Result；等 SDK 流正常关闭才交付唯一终态。
                        pending_result = event if pending_result is None else {
                            'type': 'result', 'ok': False, 'code': 'output_schema_invalid', 'message': 'SDK 最终回执不唯一'}
                    else:
                        (emit if policy.structured else chart_delivery.emit)(event)
        if policy.structured:
            emit(pending_result or {'type': 'result', 'ok': False, 'code': 'output_schema_invalid',
                                    'message': 'SDK 未提供最终回执'})
    except BaseException as error:
        primary_error = error
        raise
    finally:
        policy.clear()
        tool_scope.stop(cancel=True)
        try:
            await _drain_run_tools(tool_scope, data_services,
                time.monotonic() + RUNTIME_SETTINGS.timeouts.worker_control_ms / 1000)
        except Exception as error:
            if primary_error is None:
                raise
            emit_diagnostic(error, timing, payload, scope='worker_query_cleanup')
        finally:
            if tool_services is not None:
                tool_services.clear()
            timing.mark('completed')
            emit_performance(timing)


async def main() -> None:
    """从标准输入读取 JSONL，按首条消息选择 Query 或 Client 模式，输出执行事件及完成或错误标记。"""
    boot = Timing('worker_boot', origin=_BOOT_ORIGIN)
    boot.mark('imported')
    emit({"type": "worker_ready", 'performance': boot.event()})
    first_line = await asyncio.to_thread(sys.stdin.readline)
    if not first_line.strip():
        return
    payload = None
    try:
        payload = json.loads(first_line)
        if isinstance(payload, dict) and payload.get("mode") == "client":
            await run_client(payload)
            return
        await run(payload)
        emit({"type": "worker_done"})
        for line in sys.stdin:
            if not line.strip():
                continue
            payload = json.loads(line)
            await run(payload)
            emit({"type": "worker_done"})
    except asyncio.CancelledError:
        raise
    except Exception as error:
        emit_diagnostic(error, boot, payload, scope='worker_query')
        # 公开错误只含稳定文案；异常细节由父进程分流到私有观测出口。
        emit({"type": "worker_error", "code": _client_error_code(error), "message": "Python Agent worker 执行失败"})


if __name__ == "__main__":
    asyncio.run(main())
