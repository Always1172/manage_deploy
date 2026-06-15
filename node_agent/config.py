from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    model_config = {"env_file": ".env", "extra": "ignore"}

    agent_port: int = 8001
    docker_socket: str = "unix:///var/run/docker.sock"
    agent_data_root: str = "/var/lib/manage_deploy/tasks"

    # Agent transport: "http" (默认, 监听 HTTP) | "mqtt" (跨 NAT, 主动连 Broker)
    agent_transport: str = "http"
    mqtt_broker_host: str = "localhost"
    mqtt_broker_port: int = 1883
    mqtt_topic_prefix: str = "md"
    mqtt_node_id: str = ""  # MQTT 模式下必填


settings = Settings()