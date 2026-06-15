"""
Node Agent MQTT 处理器 -- 跨 NAT 模式下替代 FastAPI HTTP 服务。

启动后主动连 broker（出方向，穿透 NAT），订阅 md/{node_id}/req，
收到请求 → 调用 request_router.dispatch → publish 响应到 md/{node_id}/res/{req_id}。
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from typing import Optional

from docker_handler import DockerHandler
from request_router import dispatch

logger = logging.getLogger(__name__)


class MqttRequestHandler:
    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        node_id: str,
        topic_prefix: str,
        docker: DockerHandler,
        client_id: Optional[str] = None,
    ):
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.node_id = node_id
        self.topic_prefix = topic_prefix
        self.docker = docker
        self.client_id = client_id or f"node-agent-{node_id}"

    async def run_forever(self) -> None:
        import aiomqtt

        req_topic = f"{self.topic_prefix}/{self.node_id}/req"
        status_topic = f"{self.topic_prefix}/{self.node_id}/status"
        register_topic = f"{self.topic_prefix}/register"

        while True:
            try:
                will = aiomqtt.Will(
                    topic=status_topic,
                    payload=json.dumps({"node_id": self.node_id, "online": False}).encode(),
                    qos=1,
                    retain=True,
                )
                async with aiomqtt.Client(
                    hostname=self.broker_host,
                    port=self.broker_port,
                    identifier=self.client_id,
                    keepalive=30,
                    will=will,
                ) as client:
                    await client.subscribe(req_topic, qos=1)
                    logger.info(
                        f"[MQTT] connected to {self.broker_host}:{self.broker_port}, "
                        f"subscribed {req_topic}"
                    )

                    # 注册 + 上线
                    await client.publish(
                        register_topic,
                        payload=json.dumps({"node_id": self.node_id}).encode(),
                        qos=1, retain=True,
                    )
                    await client.publish(
                        status_topic,
                        payload=json.dumps({"node_id": self.node_id, "online": True}).encode(),
                        qos=1, retain=True,
                    )
                    logger.info(f"[MQTT] node {self.node_id} registered & online")

                    async for msg in client.messages:
                        # 每条消息异步处理，避免阻塞下一条
                        asyncio.create_task(self._handle(client, msg))

            except asyncio.CancelledError:
                logger.info("[MQTT] handler cancelled")
                raise
            except Exception as e:
                logger.warning(f"[MQTT] connection lost: {e}, reconnecting in 3s")
                await asyncio.sleep(3)

    async def _handle(self, client, msg) -> None:
        try:
            request = json.loads(msg.payload.decode())
        except Exception as e:
            logger.warning(f"[MQTT] bad request payload: {e}")
            return

        req_id = request.get("req_id")
        if not req_id:
            logger.warning("[MQTT] missing req_id, dropping")
            return

        method = request.get("method", "GET")
        path = request.get("path", "/")
        params = request.get("params") or {}
        body = request.get("body")

        logger.info(f"[MQTT] {method} {path}  req_id={req_id[:8]}")

        try:
            status, resp_body = await dispatch(self.docker, method, path, params, body)
            error = None
        except Exception as e:
            logger.exception("[MQTT] dispatch failed")
            status = 500
            resp_body = None
            error = str(e)

        response = {
            "req_id": req_id,
            "status": status,
            "body": resp_body,
            "error": error,
        }

        res_topic = f"{self.topic_prefix}/{self.node_id}/res/{req_id}"
        try:
            await client.publish(res_topic, payload=json.dumps(response).encode(), qos=1)
        except Exception as e:
            logger.warning(f"[MQTT] publish response failed: {e}")


async def run(broker_host: str, broker_port: int, node_id: str, topic_prefix: str, docker: DockerHandler):
    handler = MqttRequestHandler(
        broker_host=broker_host,
        broker_port=broker_port,
        node_id=node_id,
        topic_prefix=topic_prefix,
        docker=docker,
    )

    loop = asyncio.get_event_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    task = asyncio.create_task(handler.run_forever())
    await stop_event.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
