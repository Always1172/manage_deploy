#!/usr/bin/env bash
#
# 跨 NAT 容器分发 (MQTT 模式) 端到端验证
# 用法: bash verify_mqtt.sh

set -e

echo "=========================================="
echo "  manage_deploy MQTT 模式 — 网络隔离 + 分发验证"
echo "=========================================="
echo ""

PASS=0
FAIL=0

check() {
    local label="$1"
    local result="$2"
    if [ "$result" = "PASS" ]; then
        echo "  [PASS] $label"
        PASS=$((PASS + 1))
    else
        echo "  [FAIL] $label"
        FAIL=$((FAIL + 1))
    fi
}

# ── 1. 网络隔离 ─────────────────────────────────────

echo "[1/5] task-manager → node-agent（应不可达）"
R=$(docker exec md-task-manager python3 -c "
import socket; s = socket.socket(); s.settimeout(3)
try:
    s.connect(('node-agent', 8001)); print('FAIL')
except:
    print('PASS')
finally:
    s.close()
" 2>&1)
check "backend 无法直连 node-agent" "$R"

echo "[2/5] node-agent → task-manager（应不可达）"
R=$(docker exec md-node-agent python3 -c "
import socket; s = socket.socket(); s.settimeout(3)
try:
    s.connect(('task-manager', 8000)); print('FAIL')
except:
    print('PASS')
finally:
    s.close()
" 2>&1)
check "node-agent 无法直连 backend" "$R"

# ── 2. MQTT 连接 ────────────────────────────────────

echo "[3/5] node-agent 已主动连接 broker（穿透 NAT）"
LOG=$(docker logs md-node-agent 2>&1)
if echo "$LOG" | grep -q "registered & online"; then
    check "node-agent 在线注册成功" "PASS"
else
    check "node-agent 未注册" "FAIL"
fi

echo "[4/5] backend 已连接 broker"
LOG=$(docker logs md-task-manager 2>&1)
if echo "$LOG" | grep -q "MqttTransport.*connected"; then
    check "backend MqttTransport 已连接" "PASS"
else
    check "backend MqttTransport 未连接" "FAIL"
fi

# ── 3. 端到端 RPC ───────────────────────────────────

echo "[5/5] 通过 backend 触发 node-agent /resources（MQTT RPC）"
# 注册一个 node 到 backend 数据库（通过 API），然后让 backend 调用 node-agent 的 get_resources
# 简化：直接在 backend 容器里写 python 调 create_agent_client().get_resources()
R=$(docker exec md-task-manager python3 -c "
import asyncio, sys
sys.path.insert(0, '/app')
from agents import create_agent_client, init_transport

async def main():
    await init_transport()
    await asyncio.sleep(1)
    client = create_agent_client()
    success, body = await client.get_resources('node-demo-1')
    if success and isinstance(body, dict):
        print('PASS: resources=' + str(list(body.keys())[:3]))
    else:
        print('FAIL: ' + str(body))

asyncio.run(main())
" 2>&1)
if echo "$R" | grep -q "^PASS"; then
    check "RPC 调用成功 (${R#PASS: })" "PASS"
else
    check "RPC 失败: $R" "FAIL"
fi

# ── 结果 ────────────────────────────────────────────

echo ""
echo "=========================================="
echo "  结果: ${PASS} PASS / ${FAIL} FAIL"
echo "=========================================="

if [ "$FAIL" -gt 0 ]; then
    echo ""
    echo "排查命令："
    echo "  docker logs md-emqx          # broker 日志"
    echo "  docker logs md-task-manager  # backend 日志"
    echo "  docker logs md-node-agent    # node-agent 日志"
    exit 1
fi
