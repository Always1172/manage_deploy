from typing import Optional

from config import settings

from .agent_client import AgentClient
from .transport import AgentTransport, HttpTransport, MqttTransport

__all__ = ["AgentClient", "AgentTransport", "HttpTransport", "MqttTransport", "create_agent_client", "node_endpoint"]


# 进程级单例 transport：MQTT 模式下需要维持长连接和后台监听任务
_shared_transport: Optional[AgentTransport] = None


def _get_transport() -> AgentTransport:
    """根据 settings.agent_transport 创建并复用 transport 实例。"""
    global _shared_transport
    if _shared_transport is not None:
        return _shared_transport
    if settings.agent_transport == "mqtt":
        _shared_transport = MqttTransport(
            broker_host=settings.mqtt_broker_host,
            broker_port=settings.mqtt_broker_port,
            topic_prefix=settings.mqtt_topic_prefix,
            client_id=settings.mqtt_client_id,
            default_timeout=settings.mqtt_request_timeout,
        )
    else:
        _shared_transport = HttpTransport(default_timeout=settings.agent_request_timeout)
    return _shared_transport


async def init_transport() -> None:
    """应用启动时调用，触发 MQTT 连接建立。HTTP 模式下无操作。"""
    transport = _get_transport()
    if isinstance(transport, MqttTransport):
        await transport.connect()


async def shutdown_transport() -> None:
    transport = _get_transport()
    if isinstance(transport, MqttTransport):
        await transport.close()


def create_agent_client() -> AgentClient:
    """工厂函数：返回带有正确 transport 的 AgentClient 实例。"""
    return AgentClient(transport=_get_transport())


def node_endpoint(node) -> str:
    """
    根据传输模式返回 agent endpoint：
      - HTTP 模式: node.management_ip
      - MQTT 模式: node.id (用作 MQTT 路由的 node_id)

    业务代码调用 AgentClient 方法时，传入 node_endpoint(node) 替代裸的 management_ip。
    """
    if settings.agent_transport == "mqtt":
        return node.id
    return node.management_ip
