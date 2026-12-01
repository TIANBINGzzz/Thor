"""YYAPI 文生视频。每个 Run 只提交一次，下载完成后走通用文件交付。"""
import asyncio
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import httpx

from runtime.capability_operations import OperationInputError
from runtime.deployment_config import deployment_section
from runtime.runtime_settings import RUNTIME_SETTINGS

POLL_SECONDS = 15


def specialize_operations(context, operations):
    """同一 Run 的并行调用或模型重试共享结果，提交超时也不能重复计费。"""
    operation, = operations
    run_context = copy_context()
    task = None

    async def once(ctx, args):
        nonlocal task
        if task is None:
            task = asyncio.create_task(operation.execute(ctx, args), context=run_context)
        return await task

    return [replace(operation, execute=once)]


async def _wait_for_video(client, task_url, headers):
    """状态查询可重试；已提交的 POST 不参与重试。整个轮询受本轮工具预算约束。"""
    while True:
        try:
            response = await client.get(task_url, headers=headers)
        except httpx.TransportError:
            await asyncio.sleep(POLL_SECONDS)
            continue
        if response.status_code not in (408, 429) and response.status_code < 500:
            response.raise_for_status()
            status = response.json()['status']
            if status == 'completed':
                return
            if status not in ('queued', 'in_progress'):
                raise OperationInputError('视频任务未能完成，本轮已结束。')
        await asyncio.sleep(POLL_SECONDS)


def _check_mp4(path, size):
    """按容器中的 box 长度跳读，校验文件截断、媒体数据和播放元数据。"""
    found = set()
    with path.open('rb') as stream:
        while stream.tell() < size:
            start = stream.tell()
            header = stream.read(8)
            if len(header) != 8:
                break
            length = int.from_bytes(header[:4], 'big')
            kind = header[4:]
            if length == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    break
                length = int.from_bytes(extended, 'big')
            elif length == 0:
                length = size - start
            end = start + length
            if end < stream.tell() or end > size:
                break
            if end > stream.tell():
                found.add(kind)
            stream.seek(end)
        else:
            if {b'ftyp', b'moov', b'mdat'} <= found:
                return
    raise OperationInputError('视频服务返回的 MP4 不完整，未发布文件。')


async def _download(client, url, headers, target, limit):
    # 使用供应商的同源 content 接口，拒绝重定向，带凭据的请求始终留在已登记端点。
    async with client.stream('GET', url, headers=headers) as response:
        response.raise_for_status()
        size = 0
        with target.open('xb') as output:
            async for chunk in response.aiter_bytes(128 * 1024):
                size += len(chunk)
                if size > limit:
                    raise OperationInputError('视频文件超过本能力的交付上限。')
                output.write(chunk)
    _check_mp4(target, size)


async def generate_video(context, args):
    connection = deployment_section('operationConnection')
    if not context.work_directory or context.artifacts is None or not connection:
        raise RuntimeError('video_configuration_unavailable')
    url = connection['baseUrl'].rstrip('/') + '/videos'
    headers = {'Authorization': 'Bearer ' + connection['apiKey']}
    timeout = RUNTIME_SETTINGS.timeouts.mcp_http_ms / 1000
    async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=60, follow_redirects=False, trust_env=False) as client:
        payload = {'model': context.params['model'], 'prompt': args['prompt'].strip()}
        created = await client.post(url, headers=headers, json=payload)
        created.raise_for_status()
        task_id = created.json()['id']
        if not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,255}', task_id):
            raise RuntimeError('video_task_invalid')
        task_url = url + '/' + task_id
        await _wait_for_video(client, task_url, headers)
        with TemporaryDirectory(dir=context.work_directory) as temporary:
            target = Path(temporary) / '生成视频.mp4'
            await _download(client, task_url + '/content', headers, target, context.params['max_bytes'])
            return await context.artifacts.publish(str(target), target.name)
