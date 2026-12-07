"""MCP tools for publishing user-visible session artifacts."""

from __future__ import annotations

import json
import hashlib
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from runtime.claude_sdk import create_sdk_mcp_server, run_tool_thread, sdk_tool
from tools.declarations import operation


def _resolved(path: str | Path) -> Path:
    """展开用户目录并解析绝对路径，供后续授权目录校验。"""
    return Path(path).expanduser().resolve()


def _source_path(value: str | Path, roots: list[Path]) -> Path:
    """按授权根目录顺序定位相对文件，绝对路径交由发布边界校验。"""
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("source_path 不能为空")
    raw = Path(value).expanduser()
    if raw.is_absolute():
        return raw.resolve()
    for root in roots:
        candidate = (root / raw).resolve()
        if candidate.is_file():
            return candidate
    return (roots[0] / raw).resolve()


def _inside(path: Path, roots: list[Path]) -> bool:
    """判断已解析路径是否位于任一授权根目录内。"""
    return any(path == root or root in path.parents for root in roots)


def _safe_name(value: Any) -> str:
    """校验交付文件名，拒绝目录路径、隐藏名称及控制字符。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("file_name 不能为空")
    normalized = value.replace("\\", "/")
    if Path(normalized).name != normalized or normalized in {".", ".."}:
        raise ValueError("file_name 不能包含目录路径")
    name = Path(normalized).name.strip()
    if not name or name in {".", ".."}:
        raise ValueError("file_name 无效")
    if name.startswith("."):
        raise ValueError("file_name 不能使用隐藏文件名")
    if any(ord(char) < 32 for char in name):
        raise ValueError("file_name 包含控制字符")
    return name


def publish_artifact(
    source_path: str,
    file_name: str,
    work_directory: str | Path,
    deliverables_directory: str | Path,
    session_directory: str | Path,
    *, name_label: dict | None = None,
) -> dict[str, Any]:
    """把最终文件固化为独立 ID 的待上传快照；返回 pending，不代表远端已可下载。"""

    work = _resolved(work_directory)
    deliverables = _resolved(deliverables_directory)
    # ``session_directory`` is retained as an explicit boundary argument, but
    # the session root itself is never a readable/publishable tool root.  Only
    # the current session's work and deliverables directories are eligible;
    # this prevents historical Run inputs from becoming artifact sources.
    _resolved(session_directory)
    source_roots = [work, deliverables]
    source = _source_path(source_path, source_roots)
    target_name = _safe_name(file_name)
    if name_label:
        label = name_label['text']
        while target_name.startswith(label):
            target_name = _safe_name(target_name[len(label):])
        if name_label['enabled']:
            target_name = label + target_name
    if not _inside(source, [work, deliverables]):
        raise ValueError("只能发布当前会话目录中的工作或交付文件")
    if not source.is_file():
        raise FileNotFoundError(f"文件不存在：{source.name}")
    if '.docx' in Path(target_name.lower()).suffixes[:-1]:
        raise ValueError('DOCX 文件名必须以 .docx 结尾，不能将 Markdown 命名为 .docx.md；请生成真正的 Word 文档。')

    deliverables.mkdir(parents=True, exist_ok=True)
    artifact_id = 'artifact_' + uuid.uuid4().hex
    staging = deliverables / ('.' + artifact_id)
    staging.mkdir()
    try:
        digest = hashlib.sha256()
        size = 0
        with source.open('rb') as reader, (staging / 'content').open('xb') as writer:
            while chunk := reader.read(1024 * 1024):
                writer.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        if Path(target_name).suffix.lower() == '.docx':
            # 检查实际交付快照，改扩展名不能把文本变成Word；不自动转换或重写正文。
            from docx import Document
            try:
                Document(staging / 'content')
            except Exception:
                raise ValueError('文件内容不是有效的 DOCX；请使用 OfficeCLI 生成 Word 文档后重新提交。') from None
        record = {'artifactId': artifact_id, 'name': target_name, 'size': size,
                  'suffix': Path(target_name).suffix.lstrip('.'), 'sha256': digest.hexdigest()}
        (staging / 'manifest.json').write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        staging.replace(deliverables / artifact_id)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {'artifactId': artifact_id, 'name': target_name, 'size': size, 'status': 'pending'}


def _text_result(value: Any) -> dict[str, list[dict[str, str]]]:
    """将发布回执或可公开错误编码为 MCP 文本结果。"""
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}


def create_artifact_server(
    session_directory: str | Path,
    work_directory: str | Path,
    deliverables_directory: str | Path,
    on_published=None,
    *, name_label: dict | None = None,
):
    """接收会话、工作和交付目录，返回注册 publish_file 工具的进程内 MCP 服务配置。"""
    session = _resolved(session_directory)
    work = _resolved(work_directory)
    deliverables = _resolved(deliverables_directory)

    spec = operation('artifacts', 'publish_file')
    @sdk_tool(spec.ref, spec.description, spec.input_schema)
    async def publish_file(args: dict[str, Any]) -> dict[str, Any]:
        """接收 source_path 和 file_name 工具参数，发布文件并返回 MCP 文本结果。"""
        try:
            result = await run_tool_thread(publish_artifact,
                args.get("source_path", ""), args.get("file_name", ""), work, deliverables, session, name_label=name_label)
        except (ValueError, FileNotFoundError) as error:
            return {**_text_result({'error': str(error)}), 'isError': True}
        if on_published is not None:
            on_published({'type': 'artifact.published', 'artifactId': result['artifactId']})
        # 模型只看到交稿回执；异步上传状态继续通过Runtime的artifact事件对外提供。
        return _text_result({key: result[key] for key in ('artifactId', 'name', 'size')})

    return create_sdk_mcp_server(
        "artifacts",
        version="0.1.0",
        tools=[publish_file],
    )


def provide_tool(definition, context):
    """为本轮受控工作目录挂载成果发布工具。"""
    if not context.get('artifact_enabled'):
        return None
    server = create_artifact_server(context['session_directory'], context['work_directory'],
                                    context['deliverables_directory'], on_published=context.get('artifact_sink'),
                                    name_label=context.get('artifact_name_label'))
    return definition.ref, server
