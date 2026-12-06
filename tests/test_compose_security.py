import unittest

from live_archive.compose_security import APPLICATION_LOG_FILES, EXPECTED_SERVICES, LOGGING_POLICY, validate


def resolved_compose():
    services = {
        name: {
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "logging": {
                "driver": LOGGING_POLICY["driver"],
                "options": dict(LOGGING_POLICY["options"]),
            },
        }
        for name in EXPECTED_SERVICES
    }
    for name, log_path in APPLICATION_LOG_FILES.items():
        services[name]["environment"] = {
            "LOG_FILE": log_path,
            "LOG_ROTATION_ENABLED": "true",
        }
    services["dashboard"]["ports"] = [{"host_ip": "127.0.0.1", "target": 8080}]
    services["redis"]["user"] = "redis"
    return {"services": services}


class ComposeSecurityTests(unittest.TestCase):
    def test_accepts_reviewed_private_configuration(self):
        validate(resolved_compose())

    def test_rejects_service_without_capability_drop(self):
        config = resolved_compose()
        config["services"]["poller"]["cap_drop"] = []
        with self.assertRaisesRegex(ValueError, "poller must drop"):
            validate(config)

    def test_rejects_published_redis_port(self):
        config = resolved_compose()
        config["services"]["redis"]["ports"] = [{"host_ip": "0.0.0.0", "target": 6379}]
        with self.assertRaisesRegex(ValueError, "Redis must not publish"):
            validate(config)

    def test_rejects_redis_starting_as_root(self):
        config = resolved_compose()
        config["services"]["redis"]["user"] = "root"
        with self.assertRaisesRegex(ValueError, "non-root redis user"):
            validate(config)

    def test_rejects_public_dashboard_binding(self):
        config = resolved_compose()
        config["services"]["dashboard"]["ports"][0]["host_ip"] = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "Dashboard must bind only"):
            validate(config)

    def test_rejects_unreviewed_service(self):
        config = resolved_compose()
        config["services"]["debug"] = {}
        with self.assertRaisesRegex(ValueError, "reviewed service set"):
            validate(config)

    def test_rejects_unbounded_container_logging(self):
        config = resolved_compose()
        config["services"]["poller"]["logging"]["options"].pop("max-size")
        with self.assertRaisesRegex(ValueError, "retain at most"):
            validate(config)

    def test_rejects_non_local_logging_driver(self):
        config = resolved_compose()
        config["services"]["celery-worker"]["logging"]["driver"] = "json-file"
        with self.assertRaisesRegex(ValueError, "bounded local logging"):
            validate(config)

    def test_rejects_missing_service_log_rotation(self):
        config = resolved_compose()
        config["services"]["poller"]["environment"]["LOG_ROTATION_ENABLED"] = "false"
        with self.assertRaisesRegex(ValueError, "isolated rotating application log"):
            validate(config)

    def test_rejects_shared_service_log_path(self):
        config = resolved_compose()
        config["services"]["poller"]["environment"]["LOG_FILE"] = "/data/logs/worker.log"
        with self.assertRaisesRegex(ValueError, "must configure its isolated rotating"):
            validate(config)


if __name__ == "__main__":
    unittest.main()
