import logging
from typing import Optional

from config import settings
from schemas import ContainerStartRequest

from .transport import AgentTransport, HttpTransport

logger = logging.getLogger(__name__)


class AgentClient:
    """
    与 node_agent 通信的客户端。所有方法对外签名保持向后兼容。
    内部通过 transport 层完成实际通信，transport 由 backend/agents/__init__.py 的
    create_agent_client() 工厂注入；显式 AgentClient() 构造时默认使用 HttpTransport。
    """

    def __init__(
        self,
        timeout: Optional[int] = None,
        agent_port: int = 8001,
        transport: Optional[AgentTransport] = None,
    ):
        self.timeout = timeout if timeout is not None else settings.agent_request_timeout
        self.agent_port = agent_port
        self.transport: AgentTransport = transport or HttpTransport(
            agent_port=agent_port, default_timeout=self.timeout
        )

    # ──────────────────────── 容器生命周期 ────────────────────────

    async def start_container(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
        container_name: str,
        request: ContainerStartRequest,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "POST",
            f"/containers/{task_id}/{node_id}/start",
            body=request.model_dump(),
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body), "status_code": status or None}

    async def stop_container(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "POST",
            f"/containers/{task_id}/{node_id}/stop",
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body), "status_code": status or None}

    async def delete_container(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "DELETE",
            f"/containers/{task_id}/{node_id}",
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body), "status_code": status or None}

    async def get_container_status(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
    ) -> tuple[str, bool, Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/containers/{task_id}/{node_id}/status",
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return (
                body.get("status", "unknown"),
                body.get("healthy", False),
                body.get("message"),
            )
        return "unknown", False, _err(body)

    async def get_container_logs(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
    ) -> tuple[Optional[str], Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/containers/{task_id}/{node_id}/logs",
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return body.get("logs", ""), None
        return None, _err(body)

    # ──────────────────────── 健康检查 ────────────────────────

    async def check_port(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
        port: int,
    ) -> tuple[bool, Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/health-check/port/{task_id}/{node_id}",
            params={"port": port},
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return body.get("healthy", False), body.get("message")
        return False, _err(body)

    async def check_http(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
        url: str,
    ) -> tuple[bool, Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/health-check/http/{task_id}/{node_id}",
            params={"url": url},
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return body.get("healthy", False), body.get("message")
        return False, _err(body)

    async def check_log(
        self,
        management_ip: str,
        task_id: str,
        node_id: str,
        keyword: str,
    ) -> tuple[bool, Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/health-check/log/{task_id}/{node_id}",
            params={"keyword": keyword},
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return body.get("healthy", False), body.get("message")
        return False, _err(body)

    async def check_container_running(
        self,
        management_ip: str,
        task_id: str,
        container_name: str,
    ) -> tuple[bool, Optional[str]]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            f"/health-check/container/{task_id}",
            params={"container": container_name},
            timeout=self.timeout,
        )
        if status == 200 and isinstance(body, dict):
            return body.get("healthy", False), body.get("message")
        return False, _err(body)

    # ──────────────────────── 节点管理 / 端口预检 ────────────────────────

    async def preflight_ports(
        self,
        management_ip: str,
        ports: Optional[dict[str, str]],
        network_mode: str,
        exclude_container_name: Optional[str] = None,
    ) -> tuple[bool, dict]:
        payload = {
            "ports": ports or {},
            "network_mode": network_mode,
            "exclude_container_name": exclude_container_name,
        }
        status, body = await self.transport.request(
            management_ip,
            "POST",
            "/preflight/ports",
            body=payload,
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body), "status_code": status or None}

    async def list_managed_containers(
        self,
        management_ip: str,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            "/containers/managed",
            timeout=self.timeout,
        )
        if status == 200:
            return True, {"containers": body}
        return False, {"error": _err(body)}

    async def get_resources(
        self,
        management_ip: str,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "GET",
            "/resources",
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body), "status_code": status or None}

    async def delete_container_by_name(
        self,
        management_ip: str,
        container_name: str,
    ) -> tuple[bool, dict]:
        status, body = await self.transport.request(
            management_ip,
            "DELETE",
            f"/managed-containers/{container_name}",
            timeout=self.timeout,
        )
        if status == 200:
            return True, body
        return False, {"error": _err(body)}


def _err(body) -> str:
    """从响应 body 中提取错误信息。"""
    if isinstance(body, dict):
        return body.get("error") or body.get("raw") or str(body)
    return str(body) if body else "unknown error"