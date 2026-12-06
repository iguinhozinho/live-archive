"""Validate security invariants in resolved Docker Compose configuration."""

import json
import sys


EXPECTED_SERVICES = {
    "redis",
    "fbns-listener",
    "celery-worker",
    "dashboard",
    "ipc-server",
    "poller",
}
LOGGING_POLICY = {
    "driver": "local",
    "options": {"max-size": "10m", "max-file": "3"},
}
APPLICATION_LOG_FILES = {
    "celery-worker": "/data/logs/worker.log",
    "dashboard": "/data/logs/dashboard.log",
    "ipc-server": "/data/logs/ipc.log",
    "poller": "/data/logs/poller.log",
}


def validate(config: dict) -> None:
    services = config.get("services")
    if not isinstance(services, dict) or set(services) != EXPECTED_SERVICES:
        raise ValueError("Compose services differ from the reviewed service set")

    for name, service in services.items():
        if "ALL" not in service.get("cap_drop", []):
            raise ValueError(f"{name} must drop all Linux capabilities")
        if "no-new-privileges:true" not in service.get("security_opt", []):
            raise ValueError(f"{name} must set no-new-privileges")
        if service.get("privileged") or service.get("network_mode") == "host":
            raise ValueError(f"{name} requests host-level privileges")
        logging = service.get("logging")
        if not isinstance(logging, dict):
            raise ValueError(f"{name} must use the bounded local logging driver")
        options = logging.get("options")
        if not isinstance(options, dict):
            raise ValueError(f"{name} must retain at most 3 local log files of 10m each")
        if logging.get("driver") != LOGGING_POLICY["driver"]:
            raise ValueError(f"{name} must use the bounded local logging driver")
        if any(options.get(key) != value for key, value in LOGGING_POLICY["options"].items()):
            raise ValueError(f"{name} must retain at most 3 local log files of 10m each")

    configured_log_files = set()
    for name, log_path in APPLICATION_LOG_FILES.items():
        environment = services[name].get("environment")
        if not isinstance(environment, dict):
            raise ValueError(f"{name} must configure an isolated rotating application log")
        if (
            environment.get("LOG_FILE") != log_path
            or environment.get("LOG_ROTATION_ENABLED", "").lower() != "true"
        ):
            raise ValueError(f"{name} must configure its isolated rotating application log")
        configured_log_files.add(environment["LOG_FILE"])
    if len(configured_log_files) != len(APPLICATION_LOG_FILES):
        raise ValueError("Python services must not share a rotating application log")

    if services["redis"].get("ports"):
        raise ValueError("Redis must not publish a host port")
    if services["redis"].get("user") != "redis":
        raise ValueError("Redis must start as the image's non-root redis user")

    dashboard_ports = services["dashboard"].get("ports", [])
    if not dashboard_ports or any(port.get("host_ip") != "127.0.0.1" for port in dashboard_ports):
        raise ValueError("Dashboard must bind only to 127.0.0.1 by default")


def main() -> int:
    try:
        validate(json.load(sys.stdin))
    except (json.JSONDecodeError, ValueError) as exc:
        print(f"Compose security validation failed: {exc}", file=sys.stderr)
        return 1
    print("Compose security invariants validated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
