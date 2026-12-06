import os
import shutil
import subprocess
import unittest
from pathlib import Path


def find_bash():
    bash = shutil.which("bash")
    if os.name == "nt":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
            Path(r"C:\msys64\usr\bin\bash.exe"),
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        if bash and "\\windowsapps\\" in bash.lower():
            return None
    return bash


BASH = find_bash()


@unittest.skipUnless(BASH, "bash unavailable")
class SafeDeployTests(unittest.TestCase):
    def test_installer_delegates_container_updates_to_guarded_deploy(self):
        deploy_script = Path(__file__).resolve().parents[1] / "deploy.sh"
        source = deploy_script.read_text(encoding="utf-8")
        self.assertIn('bash "${PROJECT_DIR}/safe-deploy.sh"', source)
        self.assertIn("docker compose run --rm --build --no-deps poller rclone config", source)
        self.assertIn("docker compose run --rm --no-deps poller rclone lsd", source)
        self.assertNotIn("docker compose up -d --build", source)
        self.assertNotRegex(source, r"(?m)^\s*apt(?:-get)? upgrade(?:\s|$)")
        self.assertIn("if base_dependencies_ready; then", source)
        self.assertIn("apt-get install -y --no-upgrade docker-compose-plugin", source)
        self.assertIn("apt-get install -y --no-upgrade docker-ce docker-ce-cli", source)

    def test_idle_services_are_recreated_and_checked(self):
        script = r'''
docker() {
    case "$*" in
        'compose ps -q celery-worker poller') printf 'worker\npoller\n' ;;
        'top worker -eo pid,cmd'|'top poller -eo pid,cmd') echo 'PID CMD' ;;
        'compose build poller celery-worker dashboard fbns-listener ipc-server') echo 'build' ;;
        'compose up -d --force-recreate poller celery-worker dashboard fbns-listener ipc-server') echo 'recreate' ;;
        'compose exec -T poller python -m live_archive.main --check') echo 'check' ;;
        *) return 99 ;;
    esac
}
source ./safe-deploy.sh
'''
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", script],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines()[:3], ["build", "recreate", "check"])

    def test_process_inspection_failure_blocks_build(self):
        script = r'''
docker() {
    case "$*" in
        'compose ps -q celery-worker poller') echo worker ;;
        'top worker -eo pid,cmd') return 1 ;;
        *) echo 'Unexpected Docker operation'; return 99 ;;
    esac
}
source ./safe-deploy.sh
'''
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", script],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertNotIn("Unexpected Docker operation", result.stdout)

    def test_recording_started_during_build_blocks_restart(self):
        script = r'''
docker() {
    case "$*" in
        'compose ps -q celery-worker poller') echo worker ;;
        'top worker -eo pid,cmd')
            if [[ "${built:-0}" == 1 ]]; then echo '123 ffmpeg'; else echo 'PID CMD'; fi ;;
        'compose build poller celery-worker dashboard fbns-listener ipc-server') built=1 ;;
        'compose up '*) echo 'Unexpected restart'; return 99 ;;
        *) return 99 ;;
    esac
}
source ./safe-deploy.sh
'''
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", script],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 75, result.stdout + result.stderr)
        self.assertNotIn("Unexpected restart", result.stdout)
