from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class DependencyPolicyTests(unittest.TestCase):
    def test_docker_dashboard_stage_copies_local_main_module_imports(self):
        main_module = (ROOT / "frontend" / "src" / "main.jsx").read_text(encoding="utf-8")
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        dashboard_stage = dockerfile.split("\nFROM python:", 1)[0]

        local_imports = re.findall(r"from\s+['\"](\.[^'\"]+)['\"]", main_module)
        self.assertTrue(local_imports, "Expected local frontend imports to be checked")
        for local_import in local_imports:
            filename = Path(local_import).name
            self.assertIn(
                f"frontend/src/{filename}",
                dashboard_stage,
                f"Docker dashboard build does not copy {filename}",
            )

    def test_direct_dependency_ranges_match_hashed_lock(self):
        direct = {}
        for raw_line in (ROOT / "requirements-direct.txt").read_text().splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(
                r"([A-Za-z0-9_.-]+)(?:\[[^]]+\])?>=([\d.]+),<([\d.]+)", line
            )
            self.assertIsNotNone(match, f"Dependency must have bounded versions: {line}")
            direct[normalize_name(match.group(1))] = (match.group(2), match.group(3))

        locked = {}
        for line in (ROOT / "requirements.txt").read_text().splitlines():
            match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line)
            if match:
                locked[normalize_name(match.group(1))] = match.group(2)

        self.assertTrue(direct)
        for name, (minimum, maximum) in direct.items():
            self.assertIn(name, locked, f"Missing locked dependency: {name}")
            version = tuple(int(part) for part in locked[name].split("."))
            self.assertGreaterEqual(version, tuple(int(part) for part in minimum.split(".")))
            self.assertLess(version, tuple(int(part) for part in maximum.split(".")))

    def test_locked_instagram_sdk_includes_pillow_security_fixes(self):
        locked = {}
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
            match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line)
            if match:
                locked[normalize_name(match.group(1))] = match.group(2)

        self.assertGreaterEqual(tuple(map(int, locked["instagrapi"].split("."))), (3, 2, 26))
        self.assertGreaterEqual(tuple(map(int, locked["pillow"].split("."))), (13, 0, 0))

    def test_docker_installs_hash_locked_packages_and_no_floating_tools(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertIn("--require-hashes -r /app/requirements.txt", dockerfile)
        self.assertIn("ARG RCLONE_VERSION=1.76.0", dockerfile)
        self.assertIn("sha256sum --check --status", dockerfile)
        self.assertNotIn("releases/latest/download", dockerfile)
        self.assertNotIn("rclone.org/install.sh", dockerfile)
        self.assertNotIn("pip install --upgrade pip", dockerfile)
        ttyd_installer = (ROOT / "install-ttyd.sh").read_text()
        self.assertIn('TTYD_VERSION="1.7.7"', ttyd_installer)
        self.assertIn("sha256sum --check --status", ttyd_installer)
        self.assertNotIn("releases/latest/download", ttyd_installer)

    def test_no_automatic_dependency_version_pull_requests(self):
        self.assertFalse((ROOT / ".github" / "dependabot.yml").exists())
        self.assertFalse((ROOT / ".github" / "dependabot.yaml").exists())

    def test_ci_audits_the_complete_hash_locked_python_dependency_set(self):
        workflow = (ROOT / ".github" / "workflows" / "verify.yml").read_text()
        self.assertIn(
            "pypa/gh-action-pip-audit@1220774d901786e6f652ae159f7b6bc8fea6d266",
            workflow,
        )
        self.assertIn("inputs: requirements.txt", workflow)
        self.assertIn("require-hashes: true", workflow)


if __name__ == "__main__":
    unittest.main()
