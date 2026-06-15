FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    -i https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    fastapi "uvicorn[standard]" docker httpx pydantic pydantic-settings aiomqtt

COPY pyproject.toml .
COPY config.py .
COPY docker_handler.py .
COPY health_checks.py .
COPY main.py .
COPY mqtt_handler.py .
COPY port_utils.py .
COPY request_router.py .
COPY runtime_resources.py .

EXPOSE 8001

# main.py 入口根据 AGENT_TRANSPORT 环境变量决定使用 HTTP 还是 MQTT
CMD ["python", "main.py"]
