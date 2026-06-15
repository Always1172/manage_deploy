"""
Agent 传输层抽象 -- 把 AgentClient 的通信方式从 HTTP REST 抽离出来。

两种实现：
  - HttpTransport: 复用现有 httpx.AsyncClient 逻辑（默认，保持兼容）
  - MqttTransport: 跨 NAT 场景使用，backend 通过 MQTT Broker 与 NAT 后的
                   node_agent 通信，采用请求-响应模式（基于 req_id 关联）

AgentClient 方法签名不变。在 MQTT 模式下，约定调用方传入的 `endpoint` 字段
即为目标 Node 的 `node_id`（而不是 management_ip）。HTTP 模式下保持原语义。
"""

from __future__ import annotations

import abc
import asyncio
import json
import logging
import uuid
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)


class AgentTransport(abc.ABC):
    """统一传输接口。所有 13 个 AgentClient 方法都通过 transport.request 发出请求。"""

    @abc.abstractmethod
    async def request(
        self,
        endpoint: str,
        method: str,
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, Any]:
        """
        发起一次请求。
        返回 (status_code, response_body)：
          - status_code: 0 表示传输层异常（连不上）
          - response_body: dict / list / str；status=0 时为 {"error": "..."}
        """
        raise NotImplementedError


# ──────────────────────────── HTTP 传输（原行为） ────────────────────────────


class HttpTransport(AgentTransport):
    def __init__(self, agent_port: int = 8001, default_timeout: float = 60.0):
        self.agent_port = agent_port
        self.default_timeout = default_timeout

    def _build_url(self, endpoint: str, path: str) -> str:
        if endpoint.startswith("http://") or endpoint.startswith("https://"):
            return f"{endpoint.rstrip('/')}{path}"
        return f"http://{endpoint}:{self.agent_port}{path}"

    async def request(
        self,
        endpoint: str,
        method: str,
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, Any]:
        url = self._build_url(endpoint, path)
        t = timeout if timeout is not None else self.default_timeout
        try:
            async with httpx.AsyncClient(timeout=t) as client:
                resp = await client.request(
                    method.upper(), url, params=params, json=body
                )
                try:
                    parsed = resp.json()
                except Exception:
                    parsed = {"raw": resp.text}
                return resp.status_code, parsed
        except httpx.RequestError as e:
            return 0, {"error": str(e)}


# ──────────────────────────── MQTT 传输 ────────────────────────────


class MqttTransport(AgentTransport):
    """
    跨 NAT 场景：通过 MQTT Broker 中转。
    采用请求-响应模式，每次 publish 一个带 req_id 的请求，等待对应 res topic 的回复。

    Topic 设计：
      请求: {prefix}/{node_id}/req
      响应: {prefix}/{node_id}/res/{req_id}    （backend 订阅 {prefix}/+/res/+）

    本类需要先 await connect() 才能使用 request()。connect() 启动后台任务监听响应。
    """

    def __init__(
        self,
        broker_host: str,
        broker_port: int = 1883,
        topic_prefix: str = "md",
        client_id: Optional[str] = None,
        default_timeout: float = 60.0,
    ):
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.topic_prefix = topic_prefix
        self.client_id = client_id or f"backend-{uuid.uuid4().hex[:8]}"
        self.default_timeout = default_timeout

        self._pending: dict[str, asyncio.Future] = {}
        self._connected = asyncio.Event()
        self._listener_task: Optional[asyncio.Task] = None
        self._client_ctx = None  # aiomqtt context manager
        self._client = None      # aiomqtt.Client 实例

    async def connect(self) -> None:
        """启动 MQTT 客户端并订阅响应 topic。"""
        if self._listener_task is not None:
            return
        self._listener_task = asyncio.create_task(self._run())
        await asyncio.wait_for(self._connected.wait(), timeout=10.0)

    async def close(self) -> None:
        if self._listener_task is not None:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except (asyncio.CancelledError, Exception):
                pass
            self._listener_task = None

    async def _run(self) -> None:
        """后台任务：维持 MQTT 连接，分发响应消息到对应的 Future。"""
        import aiomqtt

        wildcard = f"{self.topic_prefix}/+/res/+"

        while True:
            try:
                async with aiomqtt.Client(
                    hostname=self.broker_host,
                    port=self.broker_port,
                    identifier=self.client_id,
                    keepalive=30,
                ) as client:
                    self._client = client
                    await client.subscribe(wildcard, qos=1)
                    logger.info(
                        f"[MqttTransport] connected to {self.broker_host}:{self.broker_port}, "
                        f"subscribed {wildcard}"
                    )
                    self._connected.set()

                    async for msg in client.messages:
                        try:
                            payload = json.loads(msg.payload.decode())
                        except Exception as e:
                            logger.warning(f"[MqttTransport] bad payload: {e}")
                            continue

                        req_id = payload.get("req_id")
                        if not req_id or req_id not in self._pending:
                            continue
                        fut = self._pending.pop(req_id)
                        if not fut.done():
                            fut.set_result(payload)
            except asyncio.CancelledError:
                self._client = None
                self._connected.clear()
                raise
            except Exception as e:
                logger.warning(f"[MqttTransport] connection lost: {e}, reconnecting in 3s")
                self._client = None
                self._connected.clear()
                await asyncio.sleep(3)

    async def request(
        self,
        endpoint: str,
        method: str,
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, Any]:
        """
        endpoint 在 MQTT 模式下被视为 node_id。
        """
        if not self._connected.is_set():
            try:
                await asyncio.wait_for(self._connected.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                return 0, {"error": "MQTT broker not connected"}

        node_id = endpoint
        req_id = uuid.uuid4().hex
        t = timeout if timeout is not None else self.default_timeout

        request_payload = {
            "req_id": req_id,
            "method": method.upper(),
            "path": path,
            "params": params or {},
            "body": body,
        }

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut

        req_topic = f"{self.topic_prefix}/{node_id}/req"

        try:
            await self._client.publish(
                req_topic,
                payload=json.dumps(request_payload).encode(),
                qos=1,
            )
        except Exception as e:
            self._pending.pop(req_id, None)
            return 0, {"error": f"publish failed: {e}"}

        try:
            response = await asyncio.wait_for(fut, timeout=t)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            return 0, {"error": f"timeout after {t}s waiting for node {node_id}"}

        status = response.get("status", 0)
        body_resp = response.get("body")
        if response.get("error"):
            return status, {"error": response["error"]}
        return status, body_resp