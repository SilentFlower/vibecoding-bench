"""在管理端对明确选中的节点安装和切换受信 V2 内核。"""

from base64 import b64encode
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from starlette.concurrency import run_in_threadpool

from cluster_ssh import NodeSshError
from tui_kernel_catalog import IDENTIFIER
from tui_kernel_control import kernel_operation


class TuiKernelChange(BaseModel):
    """管理员核对的原活动版本及目标版本。"""

    model_config = ConfigDict(extra='forbid')
    expected: StrictStr = Field(pattern='^[a-f0-9]{64}$')
    target: StrictStr = Field(pattern='^[a-f0-9]{64}$')


NodeId = Annotated[int | None, Query(ge=1)]


def tui_kernel_router(service_provider):
    """创建节点内核管理入口。@param service_provider 当前中央节点服务。@return 复用管理端鉴权的路由。"""
    router = APIRouter(prefix='/api/tui-kernel')

    def perform(node_id, action, body, package=None):
        try:
            if node_id is not None:
                service = service_provider()
                if service is None:
                    raise HTTPException(503, '执行节点登记尚未就绪')
                node = service.store.get(node_id)
                if node['kind'] == 'ssh':
                    payload = dict(body)
                    if package is not None:
                        payload['package'] = b64encode(package).decode('ascii')
                    return service.node_kernel_operation(node_id, 'tui-kernel-' + action, payload)
                if node['kind'] != 'local':
                    raise ValueError('执行节点类型无效')
            return {**kernel_operation(action, body, package), 'node_key': 'local'}
        except NodeSshError as error:
            raise HTTPException(503, str(error)) from None
        except (OSError, KeyError, TypeError):
            raise HTTPException(503, '所选节点的 V2 内核目录或控制组件尚未就绪') from None
        except ValueError:
            raise HTTPException(503 if action == 'releases' else 409,
                                '请核对所选节点、受信内核包与原活动版本') from None

    @router.get('/releases')
    def releases(node_id: NodeId = None) -> dict:
        """读取所选节点的可用制品。@param node_id 登记节点，省略时为中央。@return 实际目录和活动版本。"""
        return perform(node_id, 'releases', {})

    @router.post('/install/{expected}')
    async def install(expected: str, request: Request, node_id: NodeId = None) -> dict:
        """按清单摘要安装签名包。@param expected 预期摘要。@param request ZIP 原文。@param node_id 登记节点。@return 节点入库回执。"""
        from tui_kernel_delivery import MAX_PACKAGE_BYTES
        if not IDENTIFIER.fullmatch(expected):
            raise HTTPException(422, '内核摘要格式无效')
        if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/zip':
            raise HTTPException(415, '内核安装需要 application/zip')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_PACKAGE_BYTES:
                raise HTTPException(413, '内核包超过允许大小')
            data.extend(chunk)
        return await run_in_threadpool(perform, node_id, 'install', {'expected': expected}, bytes(data))

    @router.post('/{action}')
    def change(action: str, body: TuiKernelChange, node_id: NodeId = None) -> dict:
        """为所选节点的新 V2 会话激活或回退内核。@param action 操作。@param body 原版本和目标。@param node_id 登记节点。@return 实际选择。"""
        if action not in ('activate', 'rollback'):
            raise HTTPException(404)
        return perform(node_id, action, body.model_dump())

    return router
