"""只为本次官方交互进程提供已声明的调用方工具，沿原 stdio 请求交付结果。"""
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from time import sleep
from uuid import uuid4

LIMIT = 64 * 1024 * 1024
SERVER = 'flowercaller'


def publish(path, value):
    """原子交付私有 JSON。@param path 本进程私有目录内的目标。@param value 待交付值。@return 无。"""
    with NamedTemporaryFile(mode='w', dir=path.parent, encoding='utf-8', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            stream.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def serve(folder):
    """处理官方 stdio 的发现、并行调用及结果。@param folder 唯一进程私有信箱。@return 无。"""
    tools = json.loads((folder / 'definitions.json').read_bytes())
    names = {item['name'] for item in tools}
    output = Lock()

    def send(value):
        with output:
            print(json.dumps(value, ensure_ascii=False, separators=(',', ':')), flush=True)

    def call(envelope, params):
        # MCP 请求 ID 仅在当前 stdio 线路生效。模型调用 ID 由监督侧的原生会话库确定。
        key = uuid4().hex
        request, reply = folder / ('call-' + key), folder / ('reply-' + key)
        try:
            publish(request, params)
            while folder.is_dir():
                try:
                    result = json.loads(reply.read_bytes())
                except FileNotFoundError:
                    sleep(.04)
                    continue
                send({**envelope, 'result': result})
                publish(folder / ('sent-' + key), True)
                return
        except (OSError, ValueError):
            return

    while raw := sys.stdin.buffer.readline(LIMIT + 1):
        if len(raw) > LIMIT or not raw.endswith(b'\n'):
            return
        request = json.loads(raw)
        if 'id' not in request:
            continue
        envelope = {'jsonrpc': '2.0', 'id': request['id']}
        method, params = request.get('method'), request.get('params', {})
        if method == 'initialize':
            result = {'protocolVersion': params['protocolVersion'], 'capabilities': {'tools': {}},
                      'serverInfo': {'name': SERVER, 'version': '1'}}
        elif method == 'tools/list':
            result = {'tools': tools}
            publish(folder / 'listed', True)
        elif method == 'tools/call' and params.get('name') in names and isinstance(params.get('arguments', {}), dict):
            Thread(target=call, args=(envelope, params), daemon=True).start()
            continue
        elif method == 'ping':
            result = {}
        else:
            send({**envelope, 'error': {'code': -32601, 'message': '未声明的 MCP 请求'}})
            continue
        send({**envelope, 'result': result})


if __name__ == '__main__':
    serve(Path(sys.argv[1]))
