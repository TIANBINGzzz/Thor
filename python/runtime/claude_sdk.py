"""Provider-facing Claude Agent SDK boundary.

Only this module imports ``claude_agent_sdk``.  The rest of the Python runtime
consumes ``SDKMessage`` values and project-owned exceptions, which keeps the
provider object model and exception hierarchy out of application code.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, fields, is_dataclass, replace
from enum import Enum
import inspect
import copy
import hashlib
import json
from pathlib import Path
import uuid
from fnmatch import fnmatchcase
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

import claude_agent_sdk as _sdk
from claude_agent_sdk._internal.query import SdkMcpBridge
from runtime.run_schemas import RunSchemaError, compile_schema, parse_output
from runtime.runtime_settings import RUNTIME_SETTINGS

# 只开放已用真实 CLI 请求验证的模型环境；进程路径、代理和配置目录仍属启动配置。
CLIENT_HOT_ENV_KEYS = frozenset({'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_EXTRA_BODY', 'ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_OPUS_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL'})
# 所有能力共用启动白名单，CLI 新增工具不会自动开放。两个 Shell 名称兼容不同平台。
AGENT_BUILTIN_TOOLS = ('Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash', 'PowerShell', 'WebFetch')


def _text_digest(text):
    # 流中也可能出现超过结果限额的完整助手正文；只保存固定大小的摘要，分段编码避免复制整块。
    digest = hashlib.sha256()
    for start in range(0, len(text), 8192):
        digest.update(text[start:start + 8192].encode('utf-8', 'surrogatepass'))
    return digest.digest()


class ClientTurnPolicy:
    """连接只预装基础工具；每轮可信装配决定规则与实际调用权限。"""

    def __init__(self):
        self.clear()

    def bind(self, options, *, output_schema=None, read_roots=None):
        self.clear()
        prompt = options.system_prompt
        self._context = (prompt.get('prompt' if prompt.get('type') == 'custom' else 'append', '')
                         if isinstance(prompt, dict) else str(prompt or ''))
        self._builtins = tuple(name for name in options.tools if name in AGENT_BUILTIN_TOOLS) if isinstance(options.tools, list) else ()
        self._allowed = tuple(options.allowed_tools or ())
        self._denied = tuple(options.disallowed_tools or ())
        self._read_roots = None if read_roots is None else tuple(Path(root).resolve() for root in read_roots)
        if output_schema is not None:
            self._validator = compile_schema(output_schema)
            self._context += ('\n\n本轮最终回答必须在单个文本块中写出符合以下 JSON Schema 的一个完整 JSON 值，'
                '不加说明或 Markdown 围栏。先完成取证和文件交付；提交候选后若需修正，只能改写已有答案。\n'
                + json.dumps(output_schema, ensure_ascii=False, separators=(',', ':'), allow_nan=False))
        self._active = True

    def clear(self):
        self._context = ''
        self._allowed = self._denied = ()
        self._builtins = ()
        self._read_roots = None
        self._active = False
        self._validator = None
        self.discard_candidate()
        self._output_failures = 0
        self._prompt_id = None
        if getattr(self, 'budget', None): self.budget.close()
        self.budget = None

    @property
    def structured(self):
        return self._validator is not None

    def discard_candidate(self):
        self._candidate = None
        # 控制回调与 SDK 消息消费者属于不同 Task。steer、取消和换轮须唤醒旧回调并换代。
        if previous := getattr(self, '_answer_complete', None):
            previous.set()
        self._answer_complete = asyncio.Event()
        self._begin_answer(None)

    def _begin_answer(self, message_id):
        self._answer_id = message_id
        self._text_blocks = 0
        self._answer_digest = None
        self._end_reason = None
        self._answer_complete.clear()

    def observe_answer(self, message):
        """按主模型消息 ID 识别完整 SDK 文本块。流事件仅标记响应边界，不用增量拼接正文。"""
        if message.parent_tool_use_id:
            return
        if message.kind == 'stream':
            event = message.data.get('event') or {}
            if event.get('type') == 'message_start':
                self._begin_answer((event.get('message') or {}).get('id'))
            elif event.get('type') == 'message_delta':
                if reason := (event.get('delta') or {}).get('stop_reason'):
                    self._end_reason = reason
            elif event.get('type') == 'message_stop' and self._end_reason in ('end_turn', 'stop_sequence'):
                self._answer_complete.set()
            return
        if message.kind != 'assistant':
            return
        message_id = message.data.get('message_id')
        if message_id != self._answer_id:
            self._begin_answer(message_id)
        for block in message.data.get('content') or []:
            if not isinstance(block, dict) or block.get('type') != 'text':
                continue
            text = block.get('text')
            if isinstance(text, str) and text:
                self._text_blocks = min(2, self._text_blocks + 1)
                self._answer_digest = _text_digest(text) if self._text_blocks == 1 else None

    def cancel(self):
        self._active = False
        self.discard_candidate()

    async def context(self, input, tool_use_id, context):
        if not input.get('parent_tool_use_id') and not input.get('agent_id'):
            # steer 可以在同一 Run 开启另一段 SDK 响应；不得沿用先前 Stop 的候选或重置修正预算。
            self.discard_candidate()
            self._prompt_id = input.get('prompt_id')
        return {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
            'additionalContext': '以下为可信服务端选定的本轮执行规则，替代历史轮次的能力规则。\n' + self._context}}

    async def stop(self, input, tool_use_id, context):
        if (not self._active or not self.structured or self._output_failures > 2 or
                (self.budget is not None and self.budget.reason) or
                # CLI 为主 Agent 的非工具 Hook 也传回调 UUID；作用域只看事件及父/代理字段。
                input.get('hook_event_name') != 'Stop' or
                input.get('parent_tool_use_id') or input.get('agent_id') or
                (self._prompt_id is not None and self._prompt_id != input.get('prompt_id'))):
            return {}
        self._candidate = None
        text = input.get('last_assistant_message')
        if input.get('session_id'):
            # SDK 的控制通道可能先到。等待数据通道消费本次自然结束标记，工具响应不能放行。
            complete = self._answer_complete
            try:
                async with asyncio.timeout(RUNTIME_SETTINGS.timeouts.worker_control_ms / 1000):
                    await complete.wait()
            except TimeoutError:
                return {}  # 无法确认完整主消息，不认证候选。
            if complete is not self._answer_complete or not self._active or self.budget is not None and self.budget.reason:
                return {}
        try:
            # CLI 的 Stop 与 Result 都可能仅携带同一模型消息的最后一块，不能拿它代表完整回答。
            if self._text_blocks > 1:
                raise RunSchemaError('', 'singleTextBlock')
            self._candidate = (text, parse_output(self._validator, text), self._answer_id)
        except RunSchemaError as error:
            self._output_failures += 1
            if self._output_failures <= 2:
                self._begin_answer(None)  # 下一次 Stop 须等待新响应，不复用已消费的结束标记。
                return {'decision': 'block', 'reason': f'最终 JSON 不符合本轮契约：路径 {error.path or "(根)"}，'
                    f'规则 {error.rule}。仅改写已有答案，不调用工具，在一个文本块中直接返回完整 JSON 值。'}
            # CLI 仍可能报告 success；不再发起模型调用，本轮保持无候选直到结束。
        return {}

    def output_result(self, message):
        """SDK 的正常主响应必须对应本轮 Stop 验收的原文，不能仅凭 success 或重解析回执放行。"""
        candidate, self._candidate = self._candidate, None
        data = message.data
        if (data.get('subtype') in ('error_max_turns', 'error_max_budget_usd') or
                data.get('terminal_reason') in ('max_turns', 'max_budget_usd')):
            return {'ok': False, 'code': 'execution_budget_exceeded', 'message': 'SDK 执行预算耗尽'}
        if (data.get('subtype') != 'success' or data.get('is_error') is not False
                or data.get('terminal_reason') not in (None, 'completed')
                or data.get('stop_reason') not in (None, 'end_turn', 'stop_sequence')):
            return {'ok': False, 'code': 'sdk_execution_error', 'message': 'SDK 未正常完成本轮执行'}
        origin = data.get('origin')
        # Stop 控制回调可先于 Worker 消费助手消息；Result 时必须从最终主消息独立确认单块原文。
        if (self._active and candidate is not None and candidate[0] == data.get('result')
                and self._answer_id and candidate[2] in (None, self._answer_id)
                and self._text_blocks == 1 and self._answer_digest == _text_digest(candidate[0])
                and not message.parent_tool_use_id and (origin is None or isinstance(origin, dict) and origin.get('kind') == 'human')):
            return {'structuredResult': candidate[1]}
        return {'ok': False, 'code': 'output_schema_invalid', 'message': '最终结果未通过本轮输出契约'}

    async def authorize(self, input, tool_use_id, context):
        name = str(input.get('tool_name') or '')
        allowed = self._active and not self._output_failures and not any(fnmatchcase(name, item) for item in self._denied)
        if name.startswith('mcp__'):
            allowed = allowed and any(fnmatchcase(name, item) for item in self._allowed)
        else:
            allowed = allowed and name in self._builtins
        if allowed and name == 'Read' and self._read_roots is not None:
            arguments = input.get('tool_input')
            raw = arguments.get('file_path') if isinstance(arguments, dict) else None
            try:
                path = Path(raw) if isinstance(raw, str) else None
                allowed = bool(path and path.is_absolute() and any(path.resolve().is_relative_to(root) for root in self._read_roots))
            except (OSError, ValueError, RuntimeError):
                allowed = False
        if name in ('Bash', 'PowerShell') and input.get('tool_input', {}).get('run_in_background'):
            allowed = False
        if allowed and getattr(self, 'budget', None):
            allowed = self.budget.start_tool(tool_use_id or input.get('tool_use_id'))
        if allowed:
            return {}
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny', 'permissionDecisionReason': '本轮能力未授权此工具'}}

    async def tool_finished(self, input, tool_use_id, context):
        if getattr(self, 'budget', None):
            self.budget.finish_tool(tool_use_id or input.get('tool_use_id'))
        return {}

    def hooks(self):
        return {'PostToolUse': [_sdk.HookMatcher(hooks=[self.tool_finished])],
                'PostToolUseFailure': [_sdk.HookMatcher(hooks=[self.tool_finished])],
                'UserPromptSubmit': [_sdk.HookMatcher(hooks=[self.context])],
                'Stop': [_sdk.HookMatcher(hooks=[self.stop])],
                'PreToolUse': [_sdk.HookMatcher(hooks=[self.authorize])]}


def build_agent_options(**kwargs: Any) -> Any:
    """接收 SDK 配置关键字参数，返回 ClaudeAgentOptions，供运行配置层统一装配。"""

    return _sdk.ClaudeAgentOptions(**kwargs)


def create_sdk_mcp_server(*args: Any, **kwargs: Any) -> Any:
    """接收服务名称、版本和工具等 SDK 参数，返回进程内 MCP 服务配置。"""

    return _sdk.create_sdk_mcp_server(*args, **kwargs)


def sdk_tool(*args: Any, run_only=False, **kwargs: Any) -> Any:
    """注册工具时捕获所属 Client 的调用边界，缓存的 MCP 跨轮沿用该边界。"""
    decorate = _sdk.tool(*args, **kwargs)
    scope = _tool_scope.get()
    if scope is None:
        return decorate
    generation = scope.generation

    def register(handler):
        @wraps(handler)
        async def invoke(*args, **kwargs):
            # 有状态公共工具逐轮重绑；能力处理器捕获本轮 Context，不能跨轮复用。
            if run_only and generation != scope.generation:
                return {'isError': True, 'content': [{'type': 'text', 'text': '本轮执行已结束'}]}
            return await scope.call(handler, *args, **kwargs)
        return decorate(invoke)
    return register


_tool_scope: ContextVar[SDKToolScope | None] = ContextVar('ccsdk_tool_scope', default=None)


class SDKToolScope:
    """跟踪单 Client 的进程内工具，拒绝轮外调用，收尾后才允许绑定下一轮。"""

    def __init__(self):
        self.active = False
        self.generation = 0
        self._handlers = set()
        self._calls = set()

    @contextmanager
    def capture(self):
        """仅在本 Client 装配工具时使用，不保存身份或修改全局环境。"""
        token = _tool_scope.set(self)
        try:
            yield
        finally:
            _tool_scope.reset(token)

    def start(self):
        if self._handlers or self._calls:
            raise SDKExecutionError('上一轮工具尚未结束')
        self.generation += 1
        self.active = True

    async def call(self, handler, *args, **kwargs):
        if not self.active:
            return {'isError': True, 'content': [{'type': 'text', 'text': '本轮执行已结束'}]}
        caller = asyncio.current_task()
        self._calls.add(caller)
        # 独立持有实际处理器，SDK 取消等待不能让尚未退出的线程/工具脱离追踪。
        task = asyncio.create_task(handler(*args, **kwargs))
        self._handlers.add(task)
        def finished(task):
            self._handlers.discard(task)
            if not task.cancelled():
                task.exception()  # SDK 先取消等待时也须取走处理器异常。
        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelling():
                task.cancel()
            if caller.cancelling():
                raise
            # Runtime 取消实际处理器不应把整个 MCP 会话一并取消。
            return {'isError': True, 'content': [{'type': 'text', 'text': '本轮执行已取消'}]}
        finally:
            self._calls.discard(caller)

    def stop(self, *, cancel=False):
        self.active = False
        if cancel:
            for task in self._handlers:
                if not task.cancelling():
                    task.cancel()

    async def drain(self, *, timeout_ms):
        """等待真实调用退出；超时保留追踪，由 Worker 退役，绝不放行下一轮。"""
        pending = self._handlers | self._calls
        if pending:
            _, pending = await asyncio.wait(pending, timeout=max(0, timeout_ms) / 1000)
            if pending:
                raise SDKTimeoutError('Claude SDK 工具收尾超时')


async def run_tool_thread(function, *args, **kwargs):
    """线程无法由 asyncio 强停；取消处理器时仍等待线程退出，交由收尾预算约束复用。"""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class SDKError(RuntimeError):
    """Base error exposed by the project-owned SDK boundary."""

    code = "sdk_error"


class SDKConfigurationError(SDKError):
    code = "sdk_configuration_error"


class SDKConnectionError(SDKError):
    code = "sdk_connection_error"


class SDKExecutionError(SDKError):
    code = "sdk_execution_error"


class SDKTimeoutError(SDKError):
    code = "sdk_timeout"


class SDKCleanupError(SDKError):
    code = "sdk_cleanup_error"


class ClientState(str, Enum):
    NEW = "new"
    CONNECTING = "connecting"
    READY = "ready"
    RUNNING = "running"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"


@dataclass(frozen=True)
class SDKMessage:
    """Provider-neutral snapshot of one SDK message.

    ``data`` contains the SDK fields using their source names.  It is a plain
    JSON-compatible structure so event translation and provider-neutral
    object or calling the SDK a second time.
    """

    kind: str
    data: dict[str, Any]
    session_id: str | None = None
    parent_tool_use_id: str | None = None
    uuid: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """将当前消息序列化为普通字典，省略为空的可选字段，供 JSONL 传输。"""

        return {
            key: value
            for key, value in {
                "kind": self.kind,
                "data": self.data,
                "sessionId": self.session_id,
                "parentToolUseId": self.parent_tool_use_id,
                "uuid": self.uuid,
            }.items()
            if value is not None
        }

    @classmethod
    def from_dict(cls, value: Any) -> "SDKMessage":
        """校验输入字典并还原 SDKMessage；字段类型不合法时抛出 ValueError。"""

        if not isinstance(value, Mapping):
            raise ValueError("SDK message must be an object")
        kind = value.get("kind")
        data = value.get("data")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("SDK message kind is required")
        if not isinstance(data, Mapping):
            raise ValueError("SDK message data must be an object")

        def optional_string(name: str) -> str | None:
            """读取可选字符串字段，缺失时返回 None，类型不符时报错。"""
            item = value.get(name)
            if item is None:
                return None
            if not isinstance(item, str):
                raise ValueError(f"SDK message {name} must be a string")
            return item

        return cls(
            kind=kind,
            data={str(key): item for key, item in data.items()},
            session_id=optional_string("sessionId"),
            parent_tool_use_id=optional_string("parentToolUseId"),
            uuid=optional_string("uuid"),
        )


def _to_jsonable(value: Any) -> Any:
    """接收任意 SDK 字段值，递归转换为可 JSON 序列化的数据。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_jsonable(item) for item in value]
    if is_dataclass(value):
        return {item.name: _to_jsonable(getattr(value, item.name)) for item in fields(value)}
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return _to_jsonable(value.model_dump())
    return str(value)


def _message_fields(message: Any) -> dict[str, Any]:
    """接收 SDK 消息对象，返回字段字典，并为已识别的内容块补充 type。"""
    value = _to_jsonable(message)
    if not isinstance(value, dict):
        return {"value": value}
    content = getattr(message, "content", None)
    if isinstance(content, list) and isinstance(value.get("content"), list):
        normalized_content: list[Any] = []
        for source_block, block in zip(content, value["content"], strict=False):
            if isinstance(block, dict) and "type" not in block:
                block_name = type(source_block).__name__
                block_type = {
                    "TextBlock": "text",
                    "ThinkingBlock": "thinking",
                    "ToolUseBlock": "tool_use",
                    "ToolResultBlock": "tool_result",
                    "ServerToolUseBlock": "server_tool_use",
                    "ServerToolResultBlock": "server_tool_result",
                }.get(block_name)
                if block_type:
                    block = {"type": block_type, **block}
            normalized_content.append(block)
        value["content"] = normalized_content
    return value


def normalize_message(message: Any) -> SDKMessage:
    """接收原生 SDK 消息或 SDKMessage，返回统一的 SDKMessage，保留会话及父工具引用。"""

    if isinstance(message, SDKMessage):
        return message
    data = _message_fields(message)
    if isinstance(message, _sdk.StreamEvent):
        return SDKMessage(
            kind="stream",
            data=data,
            session_id=message.session_id,
            parent_tool_use_id=message.parent_tool_use_id,
            uuid=message.uuid,
        )
    if isinstance(message, _sdk.AssistantMessage):
        return SDKMessage(
            kind="assistant",
            data=data,
            session_id=message.session_id,
            parent_tool_use_id=message.parent_tool_use_id,
            uuid=message.uuid,
        )
    if isinstance(message, _sdk.UserMessage):
        return SDKMessage(
            kind="user",
            data=data,
            parent_tool_use_id=message.parent_tool_use_id,
            uuid=message.uuid,
        )
    if isinstance(message, _sdk.SystemMessage):
        nested = message.data if isinstance(message.data, Mapping) else {}
        session_id = nested.get("session_id")
        parent = nested.get("parent_tool_use_id")
        return SDKMessage(
            kind="system",
            data=data,
            session_id=str(session_id) if session_id else None,
            parent_tool_use_id=str(parent) if parent else None,
        )
    if isinstance(message, _sdk.ResultMessage):
        return SDKMessage(
            kind="result",
            data=data,
            session_id=message.session_id,
            uuid=message.uuid,
        )
    return SDKMessage(kind="other", data=data)


def _safe_sdk_error(error: BaseException) -> SDKError:
    """接收底层异常，返回项目定义的 SDKError，避免向上层复制底层异常详情。"""

    if isinstance(error, SDKError):
        return error
    if isinstance(error, (_sdk.CLINotFoundError, _sdk.CLIConnectionError)):
        return SDKConnectionError("Claude SDK 连接失败")
    if isinstance(error, _sdk.ProcessError):
        return SDKExecutionError("Claude SDK 进程执行失败")
    if isinstance(error, _sdk.ClaudeSDKError):
        return SDKExecutionError("Claude SDK 执行失败")
    return SDKExecutionError("Claude SDK 执行失败")


async def _close_iterator(iterator: Any, timeout_ms: int = RUNTIME_SETTINGS.timeouts.worker_close_ms) -> None:
    """接收迭代器和关闭时限，调用其可用的 aclose；无返回值，超时或关闭失败向上抛出。"""
    close = getattr(iterator, "aclose", None)
    if close is None:
        return
    result = close()
    if inspect.isawaitable(result):
        await asyncio.wait_for(result, timeout_ms / 1000)


def _add_response_usage(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """合并每段回复的 usage 数值；不用于连接累计的 model_usage 或 total_cost_usd。"""
    merged = copy.deepcopy(previous)
    for key, value in current.items():
        old = merged.get(key)
        if isinstance(value, dict):
            merged[key] = _add_response_usage(old if isinstance(old, dict) else {}, value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            merged[key] = (old if isinstance(old, (int, float)) else 0) + value
        elif isinstance(value, list):
            merged[key] = (old if isinstance(old, list) else []) + copy.deepcopy(value)
        else:
            merged[key] = value
    return merged


def _validate_timeout(timeout_ms: int | None, name: str) -> None:
    """检查指定名称的超时参数是否为正整数或 None；无返回值，非法值抛出配置错误。"""
    if timeout_ms is not None and (
        isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0
    ):
        raise SDKConfigurationError(f"{name} 必须是正整数")


async def _await_with_timeout(awaitable: Awaitable[Any], timeout_ms: int | None) -> Any:
    """按可选毫秒时限等待异步操作，返回操作结果，超时抛出 TimeoutError。"""
    if timeout_ms is None:
        return await awaitable
    return await asyncio.wait_for(awaitable, timeout_ms / 1000)


async def _disconnect_provider(provider: Any, timeout_ms: int) -> SDKError | None:
    """按指定时限关闭底层 Client，成功返回 None，失败返回 SDKError 供调用方处理。

    取消信号继续抛出，调用方可保留原始执行错误，避免被清理错误覆盖。
    """

    cleanup = asyncio.create_task(provider.disconnect(), name='ccsdk-provider-disconnect')
    def consume(task):
        if not task.cancelled():
            task.exception()
    cleanup.add_done_callback(consume)
    try:
        await asyncio.wait_for(asyncio.shield(cleanup), timeout_ms / 1000)
    except asyncio.CancelledError:
        # Cancellation is a lifecycle signal, not a provider failure.  The
        # caller owns the final client state and must still be able to tell a
        # requested shutdown from a failed disconnect.
        raise
    except asyncio.TimeoutError as error:
        failure = SDKTimeoutError("Claude SDK disconnect 超时")
        failure.__cause__ = error
        return failure
    except Exception as error:
        failure = SDKCleanupError("Claude SDK disconnect 失败")
        failure.__cause__ = error
        return failure
    return None


class ClaudeSDKClient:
    """Project-owned lifecycle wrapper around ``claude_agent_sdk.ClaudeSDKClient``.

    The wrapper is intentionally single-owner: every operation must happen in
    the asyncio Task that first calls ``connect``.  A failed or timed-out
    client is not reused; callers create a new wrapper for the next request.
    """

    def __init__(
        self,
        options: Any,
        *,
        client_factory: Callable[[Any], Any] | None = None,
        connect_timeout_ms: int | None = RUNTIME_SETTINGS.timeouts.worker_start_ms,
        query_timeout_ms: int | None = RUNTIME_SETTINGS.timeouts.execution_ms,
        receive_timeout_ms: int | None = RUNTIME_SETTINGS.timeouts.execution_ms,
        disconnect_timeout_ms: int = RUNTIME_SETTINGS.timeouts.worker_close_ms,
    ) -> None:
        """接收 SDK 选项、可选 Client 工厂和各阶段时限，初始化客户端状态；此时尚未连接。"""
        for value, name in (
            (connect_timeout_ms, "connect_timeout_ms"),
            (query_timeout_ms, "query_timeout_ms"),
            (receive_timeout_ms, "receive_timeout_ms"),
            (disconnect_timeout_ms, "disconnect_timeout_ms"),
        ):
            _validate_timeout(value, name)
        self.options = options
        self._client_factory = client_factory or _sdk.ClaudeSDKClient
        self._connect_timeout_ms = connect_timeout_ms
        self._query_timeout_ms = query_timeout_ms
        self._receive_timeout_ms = receive_timeout_ms
        self._disconnect_timeout_ms = disconnect_timeout_ms
        self._provider: Any | None = None
        self._owner_task: asyncio.Task[Any] | None = None
        self._state = ClientState.NEW
        self._servers = dict(options.mcp_servers)
        self._model = options.model
        self._baseline_env = dict(options.env)
        self._turn_settings = {name: copy.deepcopy(getattr(options, name))
                               for name in ('thinking', 'effort', 'add_dirs', 'permission_mode')}
        self._hot_env = self._model_environment(self._baseline_env)
        self._steering_messages: dict[str, str] = {}
        self._steered = False
        self._interrupted = False

    def _model_environment(self, environment):
        # env=null 不能撤销 CLI process.env，必须逐项写回基线；空字符串撤销原本不存在的值。
        return {key: environment.get(key, self._baseline_env.get(key, '{}' if key == 'CLAUDE_CODE_EXTRA_BODY' else ''))
                for key in CLIENT_HOT_ENV_KEYS}

    @property
    def state(self) -> ClientState:
        """返回当前 Client 生命周期状态，无额外输入。"""
        return self._state

    @property
    def reusable(self) -> bool:
        """未确认的输入或带引导的中断必须退役连接，避免下一 Run 领取残留回复。"""
        return not self._steering_messages and not (self._interrupted and self._steered)

    def _claim_owner(self) -> None:
        """绑定或校验当前 asyncio Task 的独占操作权；无返回值，跨 Task 调用时报错。"""
        current = asyncio.current_task()
        if current is None:
            raise SDKConfigurationError("Client 必须在 asyncio Task 中使用")
        if self._owner_task is None:
            self._owner_task = current
        elif self._owner_task is not current:
            raise SDKExecutionError("Claude Client 只能由创建它的 asyncio Task 操作")

    def _require_state(self, allowed: set[ClientState]) -> None:
        """接收允许的状态集合并检查当前状态；无返回值，不匹配时抛出执行错误。"""
        if self._state not in allowed:
            allowed_names = ", ".join(item.value for item in allowed)
            raise SDKExecutionError(
                f"Claude Client 状态为 {self._state.value}，需要状态：{allowed_names}"
            )

    async def connect(self, prompt: str | None = None) -> None:
        """接收可选初始提示词并连接底层 Client，成功后进入 READY；无返回值，失败时清理连接。"""
        self._claim_owner()
        self._require_state({ClientState.NEW})
        self._state = ClientState.CONNECTING
        provider: Any | None = None
        try:
            provider = self._client_factory(self.options)
            self._provider = provider
            await _await_with_timeout(provider.connect(prompt), self._connect_timeout_ms)
            self._state = ClientState.READY
        except asyncio.CancelledError:
            self._state = ClientState.FAILED
            if provider is not None:
                await _disconnect_provider(provider, self._disconnect_timeout_ms)
                self._provider = None
            raise
        except asyncio.TimeoutError as error:
            self._state = ClientState.FAILED
            if provider is not None:
                await _disconnect_provider(provider, self._disconnect_timeout_ms)
                self._provider = None
            raise SDKTimeoutError("Claude SDK connect 超时") from error
        except Exception as error:
            self._state = ClientState.FAILED
            if provider is not None:
                await _disconnect_provider(provider, self._disconnect_timeout_ms)
                self._provider = None
            raise _safe_sdk_error(error) from error

    async def configure_turn(self, options: Any) -> None:
        """READY 时热更新本轮设置和 MCP；失败后禁止复用，不重放有副作用的请求。

        Python SDK 0.2.171 尚无公开 set_mcp_servers；私有协议适配集中于此，升级须跑真实 CLI 探针。
        """
        self._claim_owner()
        self._require_state({ClientState.READY})

        async def configure():
            provider = self._provider
            settings = {}
            for name in ('thinking', 'effort', 'add_dirs', 'permission_mode'):
                value = getattr(options, name)
                if value == self._turn_settings[name]:
                    continue
                if name == 'thinking':
                    thinking = value or {}
                    budget = 0 if thinking.get('type') == 'disabled' else thinking.get('budget_tokens')
                    await provider._query._send_control_request({'subtype': 'set_max_thinking_tokens', 'max_thinking_tokens': budget})
                elif name == 'effort':
                    settings['effortLevel'] = value
                elif name == 'add_dirs':
                    settings['permissions'] = {'allow': [], 'additionalDirectories': [str(path) for path in value or []]}
                else:
                    await provider.set_permission_mode(value)
                self._turn_settings[name] = copy.deepcopy(value)
            environment = self._model_environment(options.env)
            if environment != self._hot_env:
                settings['env'] = environment
                self._hot_env = environment
            if settings:
                response = await provider._query._send_control_request({'subtype': 'apply_flag_settings', 'settings': settings})
                if response.get('errors'):
                    raise SDKExecutionError('本轮 Client 设置更新失败')
            # 新模型会触发网关可用性校验，必须先应用本轮端点和凭据。
            if options.model != self._model:
                await provider.set_model(options.model)
                self._model = options.model
            servers = dict(options.mcp_servers)
            if servers == self._servers:
                return
            query = provider._query
            retained = {name: config for name, config in self._servers.items()
                        if name in servers and config == servers[name]}

            def wire(configs):
                # Python 实例留在 Worker，CLI 同时需要本轮长工具的超时预算。
                return {name: {k: v for k, v in config.items() if k != 'instance'} if config.get('type') == 'sdk' else config
                        for name, config in configs.items()}

            async def send(configs):
                result = await query._send_control_request({'subtype': 'mcp_set_servers', 'servers': wire(configs)})
                if result.get('errors'):
                    raise SDKExecutionError('本轮 MCP 配置更新失败')

            # CLI 会保留同名 SDK MCP 的连接；必须显式删除变化的实例。
            if len(retained) != len(self._servers):
                await send(retained)
            for name in tuple(query._sdk_mcp_bridges):
                if name not in retained:
                    await query._sdk_mcp_bridges.pop(name).aclose()
                    query.sdk_mcp_servers.pop(name, None)
            for name, config in servers.items():
                if config.get('type') == 'sdk' and name not in query._sdk_mcp_bridges:
                    query.sdk_mcp_servers[name] = config['instance']
                    query._sdk_mcp_bridges[name] = SdkMcpBridge(name, config['instance'])
            await send(servers)
            self._servers = servers

        try:
            await _await_with_timeout(configure(), self._connect_timeout_ms)
        except BaseException as error:
            self._state = ClientState.FAILED
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, asyncio.TimeoutError):
                raise SDKTimeoutError('Claude SDK 配置更新超时') from error
            raise _safe_sdk_error(error) from error

    async def query(self, prompt: str, session_id: str = "default") -> None:
        """向已连接 Client 提交提示词和 SDK 会话标识，进入 RUNNING；无返回值，回复由 receive_response 读取。"""
        self._claim_owner()
        self._require_state({ClientState.READY})
        if not isinstance(prompt, str) or not prompt.strip():
            raise SDKConfigurationError("Client query prompt 不能为空")
        if not self.reusable:
            raise SDKExecutionError("Claude Client 仍有未收敛的引导输入")
        self._steered = self._interrupted = False
        provider = self._provider
        if provider is None:
            self._state = ClientState.FAILED
            raise SDKExecutionError("Claude Client provider 不存在")
        try:
            await _await_with_timeout(provider.query(prompt, session_id=session_id), self._query_timeout_ms)
            self._state = ClientState.RUNNING
        except asyncio.CancelledError:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise
        except asyncio.TimeoutError as error:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise SDKTimeoutError("Claude SDK query 超时") from error
        except Exception as error:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise _safe_sdk_error(error) from error

    async def steer(self, text: str, message_id: str, *, session_id: str = "default") -> str:
        """将文本补充要求写入正在运行的 SDK 会话并返回其关联 UUID。"""
        self._claim_owner()
        self._require_state({ClientState.RUNNING})
        if not isinstance(text, str) or not text.strip() or not isinstance(message_id, str) or not message_id.strip():
            raise SDKConfigurationError("steering text and message id are required")
        provider = self._provider
        if provider is None:
            self._state = ClientState.FAILED
            raise SDKExecutionError("Claude Client provider 不存在")
        message_uuid = str(uuid.uuid4())

        async def input_stream():
            yield {
                "type": "user",
                "uuid": message_uuid,
                "session_id": session_id,
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": text},
            }

        self._steering_messages[message_uuid] = message_id
        self._steered = True
        try:
            await _await_with_timeout(provider.query(input_stream(), session_id=session_id), self._query_timeout_ms)
        except BaseException as error:
            self._state = ClientState.FAILED
            cleanup_error = await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, asyncio.TimeoutError):
                raise SDKTimeoutError("Claude SDK steering query 超时") from error
            failure = _safe_sdk_error(error)
            if cleanup_error is not None:
                failure.__cause__ = cleanup_error
            raise failure from error
        return message_uuid

    def receive_response(self, *, timeout_ms: int | None = None) -> AsyncIterator[SDKMessage]:
        """接收可选响应总时限，返回 SDKMessage 异步迭代器；未指定时使用实例默认时限。"""
        self._claim_owner()
        self._require_state({ClientState.RUNNING})
        effective_timeout = self._receive_timeout_ms if timeout_ms is None else timeout_ms
        _validate_timeout(effective_timeout, "receive_timeout_ms")
        provider = self._provider
        if provider is None:
            self._state = ClientState.FAILED
            raise SDKExecutionError("Claude Client provider 不存在")
        return self._receive_response(provider, effective_timeout)

    async def _receive_response(self, provider: Any, timeout_ms: int | None) -> AsyncIterator[SDKMessage]:
        """按总时限消费底层 Client 的回复并逐条产出 SDKMessage，收到 result 后恢复 READY。

        提前结束、取消或失败时关闭响应流，并废弃未正常完成的连接。
        """
        iterator: Any | None = None
        completed = False
        primary_error: BaseException | None = None
        deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
        response_totals: dict[str, Any] = {}
        try:
            iterator = provider.receive_response().__aiter__()
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    next_message = iterator.__anext__()
                    raw = await next_message if remaining is None else await asyncio.wait_for(next_message, remaining)
                except StopAsyncIteration as error:
                    raise SDKExecutionError("Claude SDK response stream 提前结束") from error
                message = normalize_message(raw)
                if message.kind == "user" and message.uuid in self._steering_messages:
                    message = SDKMessage(
                        kind="steering",
                        data={"messageId": self._steering_messages.pop(message.uuid), "status": "applied"},
                        session_id=message.session_id,
                        parent_tool_use_id=message.parent_tool_use_id,
                        uuid=message.uuid,
                    )
                if message.kind == "result":
                    response_totals = _add_response_usage(response_totals, {
                        key: message.data[key] for key in ('num_turns', 'duration_ms', 'duration_api_ms', 'usage')
                        if message.data.get(key) is not None
                    })
                    # SDK 的便捷迭代器遇到每个 Result 就结束；补充输入尚未被 CLI
                    # 回显时继续读取下一段回复，不能把它遗留给下一业务 Run。
                    if self._steering_messages and not self._interrupted and not message.data.get("is_error"):
                        await _close_iterator(iterator, self._disconnect_timeout_ms)
                        iterator = provider.receive_response().__aiter__()
                        continue
                    message = replace(message, data={**message.data, **response_totals})
                    completed = True
                    self._state = ClientState.READY
                yield message
                if completed:
                    return
        except asyncio.TimeoutError as error:
            primary_error = SDKTimeoutError("Claude SDK response stream 超时")
            self._state = ClientState.FAILED
            raise primary_error from error
        except asyncio.CancelledError as error:
            primary_error = error
            self._state = ClientState.FAILED
            raise
        except SDKError as error:
            primary_error = error
            self._state = ClientState.FAILED
            raise
        except Exception as error:
            primary_error = _safe_sdk_error(error)
            self._state = ClientState.FAILED
            raise primary_error from error
        finally:
            if iterator is not None:
                try:
                    await _close_iterator(iterator, self._disconnect_timeout_ms)
                except asyncio.CancelledError:
                    if primary_error is None:
                        raise
                except Exception as error:
                    if primary_error is None:
                        primary_error = SDKCleanupError("Claude SDK response stream 关闭失败")
                        self._state = ClientState.FAILED
                        raise primary_error from error
            if not completed and self._provider is provider:
                cleanup_error = await _disconnect_provider(provider, self._disconnect_timeout_ms)
                self._provider = None
                self._state = ClientState.FAILED
                if cleanup_error is not None and primary_error is None:
                    raise cleanup_error

    async def interrupt(self) -> None:
        """请求底层 Client 中断当前生成，无额外输入和返回值；调用后仍需消费回复至结束。"""
        self._claim_owner()
        self._require_state({ClientState.RUNNING})
        self._interrupted = True
        provider = self._provider
        if provider is None:
            self._state = ClientState.FAILED
            raise SDKExecutionError("Claude Client provider 不存在")
        try:
            await _await_with_timeout(provider.interrupt(), self._query_timeout_ms)
        except asyncio.CancelledError:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise
        except asyncio.TimeoutError as error:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise SDKTimeoutError("Claude SDK interrupt 超时") from error
        except Exception as error:
            self._state = ClientState.FAILED
            await _disconnect_provider(provider, self._disconnect_timeout_ms)
            self._provider = None
            raise _safe_sdk_error(error) from error

    async def disconnect(self) -> None:
        """释放底层 Client 并更新关闭状态，无额外输入和返回值；清理失败时抛出 SDKError。"""
        self._claim_owner()
        if self._state in {ClientState.CLOSED, ClientState.NEW}:
            self._state = ClientState.CLOSED
            return
        provider = self._provider
        self._state = ClientState.CLOSING
        self._provider = None
        if provider is None:
            self._state = ClientState.CLOSED
            return
        try:
            cleanup_error = await _disconnect_provider(provider, self._disconnect_timeout_ms)
        except asyncio.CancelledError:
            self._state = ClientState.FAILED
            raise
        if cleanup_error is not None:
            self._state = ClientState.FAILED
            raise cleanup_error
        self._state = ClientState.CLOSED

    close = disconnect

    async def __aenter__(self) -> "ClaudeSDKClient":
        """进入异步上下文时建立连接，返回当前 Client。"""
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        """接收上下文异常信息并关闭连接，返回 False 以继续传播原异常。"""
        await self.disconnect()
        return False


class ClaudeSDKFacade:
    """Small facade for query streaming."""

    def __init__(
        self,
        *,
        query_impl: Callable[..., AsyncIterator[Any]] | None = None,
    ) -> None:
        """接收可选 query 实现并保存，默认使用原生 SDK query；不立即发起请求。"""
        self._query_impl = query_impl or _sdk.query

    async def stream_query(
        self,
        prompt: str,
        options: Any,
        *,
        timeout_ms: int | None = None,
    ) -> AsyncIterator[SDKMessage]:
        """接收提示词、SDK 选项和可选总时限，逐条产出标准化 SDKMessage。

        总时限包含无输出的等待期；取消时关闭 SDK 流并继续抛出 CancelledError，区别于执行失败。
        """

        if not isinstance(prompt, str) or not prompt.strip():
            raise SDKConfigurationError("SDK prompt 不能为空")
        if timeout_ms is not None and (
            isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0
        ):
            raise SDKConfigurationError("SDK timeout_ms 必须是正整数")

        iterator: Any | None = None
        pending_error: BaseException | None = None
        deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
        try:
            stream = self._query_impl(prompt=prompt, options=options)
            iterator = stream.__aiter__()
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise asyncio.TimeoutError
                try:
                    next_message = iterator.__anext__()
                    raw = await next_message if remaining is None else await asyncio.wait_for(next_message, remaining)
                except StopAsyncIteration:
                    break
                yield normalize_message(raw)
        except asyncio.TimeoutError as error:
            pending_error = SDKTimeoutError("Claude SDK 查询超时")
            raise pending_error from error
        except asyncio.CancelledError as error:
            pending_error = error
            raise
        except Exception as error:
            pending_error = _safe_sdk_error(error)
            raise pending_error from error
        finally:
            if iterator is not None:
                try:
                    await _close_iterator(iterator)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if pending_error is None:
                        raise SDKCleanupError("Claude SDK 流关闭失败") from error


async def stream_query(
    prompt: str,
    options: Any,
    *,
    timeout_ms: int | None = None,
) -> AsyncIterator[SDKMessage]:
    """接收提示词、SDK 选项和可选总时限，通过默认 Facade 逐条产出 SDKMessage。"""

    facade = ClaudeSDKFacade()
    async for message in facade.stream_query(prompt, options, timeout_ms=timeout_ms):
        yield message
