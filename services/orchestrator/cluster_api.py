"""节点管理接口，浏览器只接收明确列举的公开字段。"""
from __future__ import annotations

import os
import uuid
from contextlib import nullcontext

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from docker.errors import DockerException

from cluster_nodes import NodeCreate, NodeEnabled, NodeHostKeyProbe, NodeProxySelectionIn, NodeRename, NodeRevision
from cluster_deployment import NodeInstallationConfigurationError
from cluster_ssh import probe_host_keys
from system_update_gate import UPDATE_GATE
from task_proxy import ProxySelectionConflict


class NodeRoute(APIRoute):
    """阻止请求校验异常回显节点私钥等输入。

    :param args: FastAPI 原路由参数。
    :param kwargs: FastAPI 原路由配置。
    """

    def get_route_handler(self):
        """包装默认路由的参数错误响应。:return: 不回显输入值的异步处理器。"""
        handler = super().get_route_handler()

        async def safe_handler(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse({'detail': '节点参数无效，请核对名称、地址、身份、认证材料和配置版本'}, status_code=422)
        return safe_handler


def cluster_router(service, *, session_secret=None, proxy_activity=None) -> APIRouter:
    """创建沿用中央管理员会话的节点管理路由。

    :param service: 返回当前 ClusterService 的回调。
    :param session_secret: 签发节点代理选择版本用的密钥或返回密钥的回调。
    :param proxy_activity: 节点代理切换活动追踪器或其延迟回调。
    :return: 节点资源路由。
    """
    router = APIRouter(prefix='/api/nodes', route_class=NodeRoute)

    def current():
        instance = service()
        if instance is None:
            raise HTTPException(503, '节点管理服务尚未就绪')
        return instance

    def resolve_secret() -> bytes:
        raw = session_secret() if callable(session_secret) else session_secret
        if raw is None:
            raw = os.environ.get('V3_INTERNAL_TOKEN', '')
        key = raw.encode('utf-8') if isinstance(raw, str) else bytes(raw)
        if len(key) < 32:
            raise HTTPException(503, '节点代理选择服务尚未配置')
        return key

    def resolve_activity():
        return proxy_activity() if callable(proxy_activity) else proxy_activity

    @router.get('')
    def list_nodes() -> dict:
        """列出节点公开状态。:return: 节点列表。"""
        return {'items': current().store.list()}

    @router.post('/synchronize', status_code=202)
    def synchronize_nodes() -> dict:
        """提交当前批次的统一节点后台同步。:return: 可轮询节点状态。"""
        try:
            return current().synchronize_nodes()
        except (ValueError, RuntimeError):
            raise HTTPException(409, '节点同步服务正在维护，请稍后查看原任务') from None

    @router.post('/host-keys')
    def host_keys(body: NodeHostKeyProbe) -> dict:
        """探测候选公钥供管理员核对。:param body: SSH 地址及可选代理连接。:return: 主机公钥与指纹。"""
        current()
        try:
            return {'items': probe_host_keys(body, proxy_connection=body.proxy_connection)}
        except ValueError as error:
            raise HTTPException(400, str(error)) from None

    @router.post('', status_code=201)
    def create_node(body: NodeCreate) -> dict:
        """登记已确认身份的节点。:param body: 节点配置与只写认证材料。:return: 公开节点。"""
        try:
            return current().register(body)
        except (ValueError, OSError):
            raise HTTPException(400, '节点登记失败，请核对认证材料、主机身份和重复节点') from None

    @router.post('/{node_id}/check')
    def check_node(node_id: int, body: NodeRevision) -> dict:
        """检查指定配置版本的节点。:param node_id: 节点。:param body: 版本。:return: 公开状态。"""
        try:
            return current().check(node_id, body.revision)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.put('/{node_id}/enabled')
    def enable_node(node_id: int, body: NodeEnabled) -> dict:
        """调整新工作接纳。:param node_id: 节点。:param body: 版本及新状态。:return: 公开状态。"""
        try:
            return current().store.set_enabled(node_id, body.revision, body.enabled)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.put('/{node_id}/name')
    def rename_node(node_id: int, body: NodeRename) -> dict:
        """更新节点显示名称。:param node_id: 节点。:param body: 当前版本及名称。:return: 公开状态。"""
        try:
            return current().rename(node_id, body.revision, body.name)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post('/{node_id}/prepare', status_code=202)
    def prepare_node(node_id: int, body: NodeRevision) -> dict:
        """提交后台组件安装。:param node_id: 节点。:param body: 版本。:return: 可轮询的公开状态。"""
        try:
            return current().prepare_node(node_id, body.revision)
        except NodeInstallationConfigurationError as error:
            raise HTTPException(409, str(error)) from None
        except (ValueError, OSError, RuntimeError, DockerException):
            raise HTTPException(409, '节点组件安装未完成，请核对配置、镜像、SSH 身份及远程数据归属') from None

    @router.get('/{node_id}/proxy-selection')
    def get_node_proxy_selection(node_id: int) -> dict:
        """返回受信任桥使用的节点代理选择内部快照。:param node_id: 节点 ID。:return: 内部快照。"""
        instance = current()
        secret = resolve_secret()
        try:
            return instance.get_proxy_selection(node_id, secret)
        except LookupError:
            raise HTTPException(404, '节点不存在') from None
        except ValueError as error:
            if str(error) == 'local_or_removing':
                raise HTTPException(409, {'code': 'unsupported', 'message': '本机节点或移除中的节点不支持配置代理'}) from None
            raise HTTPException(503, '节点代理配置暂不可读取，请稍后重试') from None
        except OSError:
            raise HTTPException(503, '节点代理配置暂不可读取，请稍后重试') from None

    @router.put('/{node_id}/proxy-selection')
    def put_node_proxy_selection(node_id: int, body: NodeProxySelectionIn) -> dict:
        """在维护门禁与节点操作锁内切换 SSH 节点代理。:param node_id: 节点 ID。:param body: 比较版本与目标连接。:return: 最新内部快照。"""
        instance = current()
        secret = resolve_secret()
        activity = resolve_activity()
        try:
            with UPDATE_GATE.admission('node-proxy-selection'), (
                activity.track(uuid.uuid4().hex) if activity is not None else nullcontext()
            ):
                return instance.set_proxy_selection(node_id, body.selection_revision, body.connection, secret)
        except LookupError:
            raise HTTPException(404, '节点不存在') from None
        except ProxySelectionConflict as error:
            code = error.code if error.code in ('busy', 'changed', 'unsupported') else 'changed'
            raise HTTPException(409, {'code': code, 'message': str(error)}) from None
        except RuntimeError:
            raise HTTPException(409, {'code': 'busy', 'message': '平台正在维护，请稍后再切换节点代理'}) from None
        except (ValueError, OSError):
            raise HTTPException(409, {'code': 'changed', 'message': '节点代理切换未完成，请核对节点状态并重新读取'}) from None

    @router.delete('/{node_id}', status_code=202)
    def remove_node(node_id: int, body: NodeRevision) -> dict:
        """提交无归属账号节点的后台移除。:param node_id: 节点。:param body: 版本。:return: 可轮询的原移除回执。"""
        try:
            return current().remove(node_id, body.revision)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        except RuntimeError:
            raise HTTPException(409, '平台正在维护，请稍后继续移除') from None

    return router
