"""
端到端容器分发测试 -- 在 backend 容器内运行

通过 MQTT 让 NAT 后的 node-agent 完成完整的容器生命周期：
拉镜像 → 启动 → 查状态 → 查日志 → 列出受管 → 停止 → 删除

运行方式：
  docker exec md-task-manager python3 /app/../test_dispatch.py
  （需要先把本文件 cp 进容器，或挂载到 /app）

实际命令：
  docker cp test_dispatch.py md-task-manager:/app/test_dispatch.py
  docker exec md-task-manager python3 /app/test_dispatch.py
"""

import asyncio
import sys
import uuid

sys.path.insert(0, "/app")

from agents import AgentClient, shutdown_transport
from agents.transport import MqttTransport
from config import settings
from schemas import ContainerStartRequest


NODE_ID = "node-demo-1"
# task_id 和 DAG node id 必须是 UUID 才会被 list_managed_containers 识别为"受管容器"
TASK_ID = str(uuid.uuid4())
LOGICAL_NODE = str(uuid.uuid4())  # 业务里的 DAG node id
CONTAINER_NAME = f"{TASK_ID}_{LOGICAL_NODE}"


def log(label, ok, detail=""):
    flag = "[PASS]" if ok else "[FAIL]"
    print(f"{flag} {label}  {detail}", flush=True)
    return ok


async def main() -> int:
    print(f"\n=== 容器分发端到端测试 ===", flush=True)
    print(f"目标 node:  {NODE_ID}", flush=True)
    print(f"task_id:    {TASK_ID}", flush=True)
    print(f"container:  {CONTAINER_NAME}\n", flush=True)

    # 用唯一 client_id，避免和 backend 主进程的 MqttTransport 互踢
    transport = MqttTransport(
        broker_host=settings.mqtt_broker_host,
        broker_port=settings.mqtt_broker_port,
        topic_prefix=settings.mqtt_topic_prefix,
        client_id=f"test-{uuid.uuid4().hex[:8]}",
        default_timeout=settings.mqtt_request_timeout,
    )
    await transport.connect()
    await asyncio.sleep(1)
    client = AgentClient(transport=transport)

    passed = failed = 0

    def record(ok):
        nonlocal passed, failed
        if ok:
            passed += 1
        else:
            failed += 1

    # ── 1. 端口预检 ─────────────────────────────
    ok, body = await client.preflight_ports(
        NODE_ID, ports={}, network_mode="bridge"
    )
    record(log("preflight_ports", ok and body.get("ok"), f"conflicts={body.get('conflicts')}"))

    # ── 2. 启动容器（alpine + sleep 60 持续运行） ──
    req = ContainerStartRequest(
        image="alpine:latest",
        command="sh -c 'echo hello-from-nat-agent && sleep 60'",
        network_mode="bridge",
        restart_policy="no",
        pull_policy="if_not_present",
    )
    ok, body = await client.start_container(NODE_ID, TASK_ID, LOGICAL_NODE, CONTAINER_NAME, req)
    container_id = body.get("container_id") if ok else None
    record(log("start_container", ok and container_id is not None,
               f"container_id={container_id[:12] if container_id else body}"))

    if not ok:
        print(f"\n启动失败，提前结束：{body}", flush=True)
        await shutdown_transport()
        return 1

    # 给容器一点启动时间
    await asyncio.sleep(2)

    # ── 3. 查容器状态 ───────────────────────────
    status, healthy, msg = await client.get_container_status(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("get_container_status",
               status == "running" and healthy,
               f"status={status} healthy={healthy}"))

    # ── 4. 查容器日志 ───────────────────────────
    logs, err = await client.get_container_logs(NODE_ID, TASK_ID, LOGICAL_NODE)
    has_expected = logs and "hello-from-nat-agent" in logs
    record(log("get_container_logs", bool(has_expected),
               f"logs={logs!r}" if logs else f"err={err}"))

    # ── 5. 列受管容器，应包含刚启动的 ──────────
    ok, body = await client.list_managed_containers(NODE_ID)
    containers = body.get("containers", []) if ok else []
    found = any(c.get("container_name") == CONTAINER_NAME for c in containers)
    record(log("list_managed_containers", ok and found,
               f"total={len(containers)} found={found}"))

    # ── 6. 健康检查：container 是否在跑 ─────────
    # check_container_running 的 container_name 参数是 DAG node id（内部会拼 task_id）
    healthy, msg = await client.check_container_running(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("check_container_running", healthy, f"msg={msg}"))

    # ── 7. 停止容器 ─────────────────────────────
    ok, body = await client.stop_container(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("stop_container", ok, str(body)))

    await asyncio.sleep(1)

    # ── 8. 状态应为 exited / stopped ────────────
    status, healthy, msg = await client.get_container_status(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("status after stop",
               status in ("exited", "stopped", "created"),
               f"status={status}"))

    # ── 9. 删除容器 ─────────────────────────────
    ok, body = await client.delete_container(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("delete_container", ok, str(body)))

    # ── 10. 状态应变 not_found ──────────────────
    status, _, _ = await client.get_container_status(NODE_ID, TASK_ID, LOGICAL_NODE)
    record(log("status after delete", status in ("not_found", "missing"),
               f"status={status}"))

    print(f"\n=== 结果: {passed} PASS / {failed} FAIL ===\n", flush=True)
    await transport.close()
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
