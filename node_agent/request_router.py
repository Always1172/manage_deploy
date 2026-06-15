"""
Node Agent 请求路由器 -- HTTP 和 MQTT 共用的请求分发逻辑。

将 (method, path) 路由到对应的 handler 函数，不依赖 FastAPI 路由机制。
HTTP 模式下 FastAPI 的 endpoint 函数可继续使用；MQTT 模式下由 MqttRequestHandler 直接调用本路由。
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Optional

from docker_handler import DockerHandler
from health_checks import check_port, check_http, check_log, check_container


# ──────────────────────── 处理函数 ────────────────────────


def _start_container(docker: DockerHandler, task_id: str, node_id: str, body: dict) -> tuple[int, dict]:
    container_name = f"{task_id}_{node_id}"
    volume_mounts = body.get("volume_mounts")
    if volume_mounts is not None:
        volume_mounts = [m if isinstance(m, dict) else m.model_dump() for m in volume_mounts]
    success, container_id, error = docker.start_container(
        container_name=container_name,
        task_id=task_id,
        node_id=node_id,
        image=body["image"],
        command=body.get("command"),
        env=body.get("env"),
        volumes=body.get("volumes"),
        volume_mounts=volume_mounts,
        ports=body.get("ports"),
        gpu_id=body.get("gpu_id"),
        cpu_limit=body.get("cpu_limit"),
        cpu_reservation=body.get("cpu_reservation"),
        cpu_shares=body.get("cpu_shares"),
        cpuset_cpus=body.get("cpuset_cpus"),
        cpu_quota=body.get("cpu_quota"),
        cpu_period=body.get("cpu_period"),
        memory_limit=body.get("memory_limit"),
        memory_reservation=body.get("memory_reservation"),
        memory_swap_limit=body.get("memory_swap_limit"),
        network_mode=body.get("network_mode", "host"),
        restart_policy=body.get("restart_policy", "on-failure"),
        pull_policy=body.get("pull_policy"),
    )
    if not success:
        return 500, {"detail": error}
    return 200, {"container_id": container_id}


def _stop_container(docker: DockerHandler, task_id: str, node_id: str) -> tuple[int, dict]:
    success, error = docker.stop_container(f"{task_id}_{node_id}")
    if not success:
        return 500, {"detail": error}
    return 200, {"message": "Container stopped"}


def _delete_container(docker: DockerHandler, task_id: str, node_id: str) -> tuple[int, dict]:
    success, error = docker.remove_container(f"{task_id}_{node_id}")
    if not success:
        return 500, {"detail": error}
    return 200, {"message": "Container deleted"}


def _get_status(docker: DockerHandler, task_id: str, node_id: str) -> tuple[int, dict]:
    container_name = f"{task_id}_{node_id}"
    status, container_id = docker.get_container_status(container_name)
    return 200, {
        "container_id": container_id,
        "container_name": container_name,
        "status": status,
        "healthy": status == "running",
        "message": None,
    }


def _get_logs(docker: DockerHandler, task_id: str, node_id: str) -> tuple[int, dict]:
    container_name = f"{task_id}_{node_id}"
    logs, error = docker.get_container_logs(container_name)
    if error:
        return 500, {"detail": error}
    return 200, {"logs": logs}


def _preflight_ports(docker: DockerHandler, body: dict) -> tuple[int, dict]:
    conflicts, warnings = docker.find_port_binding_conflicts(
        ports=body.get("ports"),
        exclude_container_name=body.get("exclude_container_name"),
        network_mode=body.get("network_mode", "bridge"),
    )
    return 200, {"ok": not conflicts, "conflicts": conflicts, "warnings": warnings}


def _list_managed(docker: DockerHandler) -> tuple[int, list]:
    return 200, docker.list_managed_containers()


def _delete_by_name(docker: DockerHandler, container_name: str) -> tuple[int, dict]:
    success, error = docker.remove_container(container_name)
    if not success:
        return 500, {"detail": error}
    return 200, {"message": "Container deleted"}


def _get_resources() -> tuple[int, dict]:
    from runtime_resources import collect_host_resources
    return 200, collect_host_resources()


async def _hc_port(docker: DockerHandler, task_id: str, node_id: str, port: int) -> tuple[int, dict]:
    healthy, message = await check_port(docker, f"{task_id}_{node_id}", port)
    return 200, {"healthy": healthy, "message": message}


async def _hc_http(docker: DockerHandler, task_id: str, node_id: str, url: str) -> tuple[int, dict]:
    healthy, message = await check_http(docker, f"{task_id}_{node_id}", url)
    return 200, {"healthy": healthy, "message": message}


async def _hc_log(docker: DockerHandler, task_id: str, node_id: str, keyword: str) -> tuple[int, dict]:
    healthy, message = await check_log(docker, f"{task_id}_{node_id}", keyword)
    return 200, {"healthy": healthy, "message": message}


async def _hc_container(docker: DockerHandler, task_id: str, container_name: str) -> tuple[int, dict]:
    healthy, message = await check_container(docker, task_id, container_name)
    return 200, {"healthy": healthy, "message": message}


# ──────────────────────── 路由表 ────────────────────────


PATTERNS: list[tuple[str, str, re.Pattern, str]] = [
    # (method, label, regex, handler_key)
    ("POST",   "start",         re.compile(r"^/containers/(?P<task>[^/]+)/(?P<node>[^/]+)/start$"),    "start"),
    ("POST",   "stop",          re.compile(r"^/containers/(?P<task>[^/]+)/(?P<node>[^/]+)/stop$"),     "stop"),
    ("DELETE", "delete",        re.compile(r"^/containers/(?P<task>[^/]+)/(?P<node>[^/]+)$"),          "delete"),
    ("GET",    "status",        re.compile(r"^/containers/(?P<task>[^/]+)/(?P<node>[^/]+)/status$"),   "status"),
    ("GET",    "logs",          re.compile(r"^/containers/(?P<task>[^/]+)/(?P<node>[^/]+)/logs$"),     "logs"),
    ("POST",   "preflight",     re.compile(r"^/preflight/ports$"),                                     "preflight"),
    ("GET",    "list_managed",  re.compile(r"^/containers/managed$"),                                  "list_managed"),
    ("DELETE", "delete_by_name", re.compile(r"^/managed-containers/(?P<name>.+)$"),                    "delete_by_name"),
    ("GET",    "hc_port",       re.compile(r"^/health-check/port/(?P<task>[^/]+)/(?P<node>[^/]+)$"),   "hc_port"),
    ("GET",    "hc_http",       re.compile(r"^/health-check/http/(?P<task>[^/]+)/(?P<node>[^/]+)$"),   "hc_http"),
    ("GET",    "hc_log",        re.compile(r"^/health-check/log/(?P<task>[^/]+)/(?P<node>[^/]+)$"),    "hc_log"),
    ("GET",    "hc_container",  re.compile(r"^/health-check/container/(?P<task>[^/]+)$"),              "hc_container"),
    ("GET",    "resources",     re.compile(r"^/resources$"),                                            "resources"),
    ("GET",    "health",        re.compile(r"^/health$"),                                               "health"),
]


async def dispatch(
    docker: DockerHandler,
    method: str,
    path: str,
    params: Optional[dict] = None,
    body: Optional[dict] = None,
) -> tuple[int, Any]:
    """根据 method + path 调用对应 handler，返回 (status_code, response_body)。"""
    params = params or {}
    body = body or {}
    method = method.upper()

    for m, key, regex, _ in PATTERNS:
        if m != method:
            continue
        match = regex.match(path)
        if not match:
            continue
        groups = match.groupdict()

        if key == "start":
            return _start_container(docker, groups["task"], groups["node"], body)
        if key == "stop":
            return _stop_container(docker, groups["task"], groups["node"])
        if key == "delete":
            return _delete_container(docker, groups["task"], groups["node"])
        if key == "status":
            return _get_status(docker, groups["task"], groups["node"])
        if key == "logs":
            return _get_logs(docker, groups["task"], groups["node"])
        if key == "preflight":
            return _preflight_ports(docker, body)
        if key == "list_managed":
            return _list_managed(docker)
        if key == "delete_by_name":
            return _delete_by_name(docker, groups["name"])
        if key == "hc_port":
            port = int(params.get("port", 0))
            return await _hc_port(docker, groups["task"], groups["node"], port)
        if key == "hc_http":
            url = params.get("url", "")
            return await _hc_http(docker, groups["task"], groups["node"], url)
        if key == "hc_log":
            keyword = params.get("keyword", "")
            return await _hc_log(docker, groups["task"], groups["node"], keyword)
        if key == "hc_container":
            container = params.get("container", "")
            return await _hc_container(docker, groups["task"], container)
        if key == "resources":
            return _get_resources()
        if key == "health":
            return 200, {"status": "healthy"}

    return 404, {"detail": f"no route for {method} {path}"}
