"""本地 Anthropic 协议桩。作为测试子进程入口时，只将指向回环服务的 SDK 请求改用 HTTP。"""
import asyncio
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4


class LoopbackModel:
    def __init__(self):
        self.replies, self.requests = deque(), []
        self.before_reply = None
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                reply = 'OK'
                if body.get('tools'):
                    model.requests.append(body)
                    if model.before_reply is not None:
                        model.before_reply(len(model.requests))
                    reply = model.replies.popleft() if model.replies else 'UNEXPECTED_MODEL_CALL'
                parts = reply if isinstance(reply, list) else [reply]
                blocks = [({'type': 'tool_use', 'id': 'toolu_' + uuid4().hex, **part} if isinstance(part, dict)
                           else {'type': 'text', 'text': part}) for part in parts]
                stop = 'tool_use' if any(b['type'] == 'tool_use' for b in blocks) else 'end_turn'
                message = {'id': 'msg_' + uuid4().hex, 'type': 'message', 'role': 'assistant',
                    'model': body['model'], 'content': blocks, 'stop_reason': stop, 'stop_sequence': None,
                    'usage': {'input_tokens': 2, 'output_tokens': 1}}
                mime = 'application/json'
                wire = json.dumps(message)
                if body.get('stream'):
                    mime = 'text/event-stream'
                    events = [{'type': 'message_start', 'message': {**message, 'content': [], 'stop_reason': None}}]
                    for index, block in enumerate(blocks):
                        tool = block['type'] == 'tool_use'
                        events += [{'type': 'content_block_start', 'index': index, 'content_block':
                            {**block, 'input': {}} if tool else {'type': 'text', 'text': ''}},
                            {'type': 'content_block_delta', 'index': index, 'delta':
                                {'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])} if tool
                                else {'type': 'text_delta', 'text': block['text']}},
                            {'type': 'content_block_stop', 'index': index}]
                    events += [
                        {'type': 'message_delta', 'delta': {'stop_reason': stop}, 'usage': {'output_tokens': 1}},
                        {'type': 'message_stop'},
                    ]
                    wire = ''.join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
                data = wire.encode()
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(.02,), daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)


if __name__ == '__main__':
    # 仍运行真实 JSONL Worker。只在 SDK 发请求之前接入本机 HTTP 桩，不放开部署配置或环境白名单。
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import agent_worker
    from runtime.config import agent_environment

    def loopback_environment(*args, **kwargs):
        env = agent_environment(*args, **kwargs)
        url = urlsplit(env['ANTHROPIC_BASE_URL'])
        if url.scheme != 'https' or url.hostname != '127.0.0.1' or not url.port:
            raise ValueError('本测试只允许已配置的回环模型')
        return {**env, 'ANTHROPIC_BASE_URL': url._replace(scheme='http').geturl(),
                'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1'}

    with patch('runtime.config.agent_environment', loopback_environment):
        asyncio.run(agent_worker.main())
