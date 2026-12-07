from contextlib import redirect_stderr
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import export_public


ROOT = Path(__file__).resolve().parents[1]


class PublicExportTests(unittest.TestCase):
    def test_allowlisted_repository_files_contain_no_private_archive_identifiers(self):
        private_identifiers = (
            "has" + "bulla",
            "hushets" + "kiy",
            "vcee" + "ucorporacoes",
            "pas" + "coa",
            "levijoseph" + "1999",
            "adriankirk" + "noah",
        )
        exported_text = "\n".join(
            path.read_text(encoding="utf-8", errors="ignore")
            for path in export_public.ROOT.rglob("*")
            if path.is_file() and export_public.allowed(path.relative_to(export_public.ROOT))
        ).casefold()

        for identifier in private_identifiers:
            with self.subTest(identifier="redacted identifier"):
                self.assertNotIn(identifier.casefold(), exported_text)

    def test_export_includes_untracked_allowlisted_files_without_ignored_data(self):
        with tempfile.TemporaryDirectory(prefix="live-archive-export-test-") as temp_dir:
            temp = Path(temp_dir)
            source = temp / "source"
            destination = temp / "export"
            scripts_dir = source / "scripts"
            scripts_dir.mkdir(parents=True)
            shutil.copy2(ROOT / "scripts" / "export_public.py", scripts_dir / "export_public.py")
            (source / "README.md").write_text("# Public export test\n", encoding="utf-8")
            (source / "docs").mkdir()
            (source / "docs/upstreams.md").write_text("# Upstream research\n", encoding="utf-8")
            (source / "compose.fbns-pilot.yml").write_text("services: {}\n", encoding="utf-8")
            (source / "requirements-direct.txt").write_text("yt-dlp>=2026.11.23\n", encoding="utf-8")
            (source / "src" / "live_archive").mkdir(parents=True)
            (source / "src" / "live_archive" / "main.py").write_text("# application\n", encoding="utf-8")
            (source / "src" / "live_archive" / "config.py").write_text(
                'DASHBOARD_ADMIN_PASSWORD = os.getenv("DASHBOARD_ADMIN_PASSWORD", "")\n'
                'IG_PASSWORD = os.getenv("IG_PASSWORD", "")\n',
                encoding="utf-8",
            )
            (source / "scratch.py").write_text("# not part of the application\n", encoding="utf-8")
            (source / "frontend" / "src").mkdir(parents=True)
            (source / "frontend" / "src" / "status_labels.js").write_text("export {};\n", encoding="utf-8")
            (source / "frontend" / "tests").mkdir(parents=True)
            (source / "frontend" / "tests" / "status_labels.test.js").write_text("// test\n", encoding="utf-8")
            (source / ".env").write_text("TOKEN=not-for-export\n", encoding="utf-8")
            pilot_data = source / "data-fbns-pilot" / "config"
            pilot_data.mkdir(parents=True)
            (pilot_data / "instagram_accounts.json").write_text(
                '{"accounts":[{"session_id":"private-session-value"}]}\n', encoding="utf-8"
            )
            (source / "node_modules").mkdir()
            (source / "node_modules" / "private.txt").write_text("ignored\n", encoding="utf-8")

            with (
                patch.object(export_public, "ROOT", source),
                patch.object(sys, "argv", ["export_public.py", str(destination)]),
                patch.object(
                    export_public.subprocess,
                    "check_output",
                    return_value=(
                        b"README.md\0docs/upstreams.md\0requirements-direct.txt\0"
                        b"compose.fbns-pilot.yml\0data-fbns-pilot/config/instagram_accounts.json\0"
                        b"src/live_archive/main.py\0src/live_archive/config.py\0scratch.py\0"
                        b"frontend/src/status_labels.js\0frontend/tests/status_labels.test.js\0"
                        b"scripts/export_public.py\0"
                    ),
                ) as list_files,
            ):
                export_public.main()

            self.assertIn("--others", list_files.call_args.args[0])
            self.assertIn("--exclude-standard", list_files.call_args.args[0])
            self.assertTrue((destination / "requirements-direct.txt").is_file())
            self.assertTrue((destination / "compose.fbns-pilot.yml").is_file())
            self.assertTrue((destination / "README.md").is_file())
            self.assertTrue((destination / "docs/upstreams.md").is_file())
            self.assertTrue((destination / "src" / "live_archive" / "main.py").is_file())
            self.assertTrue((destination / "src" / "live_archive" / "config.py").is_file())
            self.assertFalse((destination / "scratch.py").exists())
            self.assertTrue((destination / "frontend" / "src" / "status_labels.js").is_file())
            self.assertTrue((destination / "frontend" / "tests" / "status_labels.test.js").is_file())
            self.assertFalse((destination / ".env").exists())
            self.assertFalse((destination / "data-fbns-pilot").exists())
            self.assertFalse((destination / "node_modules").exists())
            self.assertFalse((destination / ".git").exists())

    def test_export_rejects_embedded_credentials_without_printing_values(self):
        private_key = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
        samples = {
            "private_key": private_key,
            "github_token": "ghp_" + "A" * 36,
            "telegram_token": "123456789:AA" + "B" * 35,
            "aws_key": "AKIA" + "C" * 16,
            "instagram_session": "sessionid=" + "d" * 40,
            "instagram_env_session": "IG_SESSION_ID=" + "test-session-token-value-" + "e" * 30,
            "instagram_password": "IG_PASSWORD=" + "not-for-public-release",
            "hardcoded_dashboard_password": 'DASHBOARD_ADMIN_PASSWORD = "not-for-public-release"',
        }

        for label, secret in samples.items():
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as temp_dir:
                temp = Path(temp_dir)
                source = temp / "source"
                destination = temp / "export"
                scripts_dir = source / "scripts"
                scripts_dir.mkdir(parents=True)
                shutil.copy2(ROOT / "scripts" / "export_public.py", scripts_dir / "export_public.py")
                (source / "README.md").write_text(secret, encoding="utf-8")
                error_output = io.StringIO()

                with (
                    patch.object(export_public, "ROOT", source),
                    patch.object(sys, "argv", ["export_public.py", str(destination)]),
                    patch.object(export_public.subprocess, "check_output", return_value=b"README.md\0"),
                    redirect_stderr(error_output),
                    self.assertRaises(SystemExit) as error,
                ):
                    export_public.main()

                self.assertEqual(error.exception.code, 2)
                self.assertNotIn(secret, error_output.getvalue())
                self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
