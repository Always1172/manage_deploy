# MQTT 跨 NAT 改造

## 问题

原系统 backend 通过 HTTP 直连 node_agent：

```
backend ──HTTP POST──→ http://{management_ip}:8001/containers/.../start
```

要求 node_agent 的 IP 可达。当 node_agent 在 4G/5G/WiFi NAT 后时不可达。

## 改造思路

抽一层传输接口，HTTP 和 MQTT 各一种实现。MQTT 模式下让 node_agent 主动外连
broker（NAT 允许出方向），backend 通过 broker 中转下发指令。

```
                NAT
                 │
  backend ──pub──┼──→ EMQX ←──sub── node_agent (NAT 后)
       publish 请求    Broker    主动外连订阅
```

## 关键改造点

### 传输层抽象

`backend/agents/transport.py`

```python
class AgentTransport(abc.ABC):
    async def request(self, endpoint, method, path, params, body, timeout)
        → tuple[int, Any]    # (status_code, body)

class HttpTransport(AgentTransport):     # 原行为：httpx 直连
class MqttTransport(AgentTransport):     # 新增：MQTT 请求-响应
```

### AgentClient 重构

`backend/agents/agent_client.py`

13 个方法的**对外签名完全不变**，内部统一改为：

```python
status, body = await self.transport.request(endpoint, method, path, ...)
```

业务代码（dag_executor、health_checker、api/nodes、api/instances）无感知。

### MQTT 消息格式

| Topic | 方向 | 用途 |
|-------|------|------|
| `md/{node_id}/req` | backend → node | 请求 |
| `md/{node_id}/res/{req_id}` | node → backend | 响应 |
| `md/register` | node → broker (retain) | 注册 |
| `md/{node_id}/status` | node → broker (LWT) | 在线/离线 |

```json
// 请求
{"req_id": "uuid", "method": "POST", "path": "/containers/.../start",
 "params": {}, "body": {...}}

// 响应
{"req_id": "uuid", "status": 200, "body": {...}, "error": null}
```

请求-响应关联：`MqttTransport` 维护 `dict[req_id, asyncio.Future]`，
publish 后等待对应 Future 完成，超时 60s 报错。

### node_agent 双模式

`node_agent/main.py` 入口分支：

```python
if settings.agent_transport == "mqtt":
    asyncio.run(run_mqtt(...))        # 不监听 8001，纯 MQTT subscriber
else:
    uvicorn.run(app, port=8001)        # 原 FastAPI
```

`node_agent/request_router.py` — HTTP 和 MQTT 共用的路由：

```python
async def dispatch(docker, method, path, params, body) → (status, body)
```

把 13 个 endpoint 的处理逻辑从 FastAPI 解耦出来，两种传输共用。

### 端点路由（HTTP IP vs MQTT node_id）

HTTP 模式 endpoint 是 IP，MQTT 模式是 node_id。统一封装：

```python
# backend/agents/__init__.py
def node_endpoint(node):
    return node.id if settings.agent_transport == "mqtt" else node.management_ip
```

业务代码改 4 处：
- `backend/api/nodes.py` 的 `_get_node_endpoint`
- `backend/api/instances.py` 第 991 行
- `backend/services/dag_executor.py` 的 `_get_agent_endpoint`
- `backend/services/dag_executor.py` 的 `self.agent_client = create_agent_client()`

### 切换开关

环境变量 `AGENT_TRANSPORT=http`（默认）或 `mqtt`。零代码改动切换。

---

## 测试逻辑

### 网络拓扑（双 Docker 网络模拟 NAT 隔离）

```
  intranet (172.30.0.0/24)          extranet (172.31.0.0/24)

  ┌────────────────┐                ┌────────────────┐
  │  task-manager  │                │   node-agent    │
  └────────┬───────┘                └────────┬────────┘
           │                                  │
           └──────────┬──────────────────────┘
                      ▼
               ┌────────────┐
               │    emqx     │     ← 双网络都加入
               └────────────┘

  task-manager <--X--> node-agent  ← 直接互相不可达
```

`docker-compose.mqtt.yml`：
- `task-manager` 仅在 `intranet`
- `node-agent` 仅在 `extranet`
- `emqx` 同时在两个网络（桥接）

### 启动

```bash
docker compose -f docker-compose.mqtt.yml up --build -d
sleep 15
bash verify_mqtt.sh
```

### 5 项验证（verify_mqtt.sh）

| # | 检查 | 通过条件 |
|---|------|----------|
| 1 | backend → node-agent TCP 连接 | 失败（DNS 找不到，证明网络隔离） |
| 2 | node-agent → backend TCP 连接 | 失败（同上） |
| 3 | node-agent 日志含 "registered & online" | 证明主动外连 broker 成功 |
| 4 | backend 日志含 "MqttTransport connected" | 证明订阅响应成功 |
| 5 | backend 调 `client.get_resources('node-demo-1')` | 返回真实 CPU/内存信息 |

第 1、2 项证明"直连不通"，第 3、4、5 项证明"通过 broker 中转能通"。

### 预期结果

```
[PASS] backend 无法直连 node-agent
[PASS] node-agent 无法直连 backend
[PASS] node-agent 在线注册成功
[PASS] backend MqttTransport 已连接
[PASS] RPC 调用成功 (resources=['cpu_cores', 'cpu_model', 'memory_mb'])
结果: 5 PASS / 0 FAIL
```

### 容器完整生命周期测试（test_dispatch.py）

`verify_mqtt.sh` 只验证只读类 RPC。`test_dispatch.py` 进一步验证**真实的容器分发**：让 NAT 后的 node-agent 实际拉镜像、启动容器、查状态、读日志、停止、删除。

**运行：**

```bash
# 把测试脚本复制进 backend 容器后执行
docker cp test_dispatch.py md-task-manager:/app/test_dispatch.py
docker exec md-task-manager python3 /app/test_dispatch.py
```

**测试内容（10 项）：**

| # | API | 验证点 |
|---|-----|--------|
| 1 | `preflight_ports` | 端口预检 |
| 2 | `start_container` | 拉 `alpine:latest` 镜像、启动 `sh -c 'echo ... && sleep 60'`，拿到真实 container_id |
| 3 | `get_container_status` | running + healthy=True |
| 4 | `get_container_logs` | 拿到容器 stdout（包含 `hello-from-nat-agent`） |
| 5 | `list_managed_containers` | 列表中能找到新启动的容器 |
| 6 | `check_container_running` | 容器在跑 |
| 7 | `stop_container` | 停止成功 |
| 8 | 停止后查状态 | status=`exited` |
| 9 | `delete_container` | 删除成功 |
| 10 | 删除后查状态 | status=`not_found` |

**预期输出：**

```
[PASS] preflight_ports  conflicts=[]
[PASS] start_container  container_id=4ec76c2918cb
[PASS] get_container_status  status=running healthy=True
[PASS] get_container_logs  logs='... hello-from-nat-agent\n'
[PASS] list_managed_containers  total=1 found=True
[PASS] check_container_running  msg=None
[PASS] stop_container  {'message': 'Container stopped'}
[PASS] status after stop  status=exited
[PASS] delete_container  {'message': 'Container deleted'}
[PASS] status after delete  status=not_found
结果: 10 PASS / 0 FAIL
```

**为什么单独用一个唯一 client_id：** 脚本里手动构造 `MqttTransport` 用 `test-xxxx` 的 client_id，避免和 backend 主进程 `client_id=backend` 冲突（MQTT broker 不允许两个相同 client_id 同时在线，否则会互踢导致响应丢失）。

**注意事项：**

- `task_id` 和 DAG node id 必须用 UUID 格式：`list_managed_containers` 内部按 `^[0-9a-f-]{36}_[0-9a-f-]{36}$` 过滤受管容器，短名会被忽略
- `check_container_running(node_id, task_id, container_name)` 的 `container_name` 参数是 DAG node id（内部会拼成 `{task_id}_{node_id}`），不是完整容器名

### 清理

```bash
docker compose -f docker-compose.mqtt.yml down -v
```

---

## Windows 下测试

### 前置

- Docker Desktop for Windows（建议启用 WSL 2 后端）
- Git Bash 或 WSL 2（用于跑 `verify_mqtt.sh` 等 bash 脚本）

### 启动（任选一种）

**方式 1：Git Bash（推荐，命令和 Linux/Mac 完全一致）**

```bash
cd manage_deploy
docker compose -f docker-compose.mqtt.yml up --build -d
sleep 15
bash verify_mqtt.sh
```

**方式 2：PowerShell / CMD**

```powershell
cd manage_deploy
docker compose -f docker-compose.mqtt.yml up --build -d
timeout /t 15
"C:\Program Files\Git\bin\bash.exe" verify_mqtt.sh
```

**方式 3：WSL 2**

```bash
cd /mnt/c/your/path/manage_deploy
docker compose -f docker-compose.mqtt.yml up --build -d
sleep 15
bash verify_mqtt.sh
```

### Windows 常见坑

| 问题 | 解决 |
|------|------|
| `verify_mqtt.sh` 在 CMD 里跑不了 | 用 Git Bash 或 WSL，不要双击 .sh |
| 行尾 CRLF 导致 bash 报错 | `git config --global core.autocrlf input`，或保存时改用 LF |
| 端口 8000/1883/18083 被占用 | `netstat -ano \| findstr :8000` 查占用 PID，结束或换端口 |
| 首次启动防火墙弹窗 | 允许 Docker 访问专用网络 |
| `/var/run/docker.sock` 挂载 | Docker Desktop 自动处理，compose 文件无需改 |

### 浏览器验证

- `http://localhost:18083` — EMQX 管理面板（默认 admin / public）
- `http://localhost:8000/docs` — backend FastAPI Swagger UI

### 清理

```bash
docker compose -f docker-compose.mqtt.yml down -v
```

---

## HTTP 模式回退

不改任何代码，使用原 `docker-compose.yml`（默认 `AGENT_TRANSPORT=http`）即可。
所有现有 HTTP 调用路径不变。
