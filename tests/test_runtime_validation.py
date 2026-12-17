import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from live_archive import config


class RuntimeValidationTests(unittest.TestCase):
    def _patch_common_runtime(self, accounts):
        return (
            patch.object(config, "TARGETS", ["test_profile"]),
            patch.object(config.shutil, "which", return_value="/usr/bin/tool"),
            patch(
                "live_archive.instagram_accounts.load_instagram_accounts",
                return_value=accounts,
            ),
        )

    def test_missing_ytdlp_cookies_do_not_block_manifest_capture(self):
        account = SimpleNamespace(
            role="capture",
            is_capture_account=lambda: True,
            is_usable=lambda: True,
        )
        patches = self._patch_common_runtime([account])
        with patches[0], patches[1], patches[2], patch.object(config, "FBNS_ONLY", False):
            issues = config.validate_runtime_configuration()
        self.assertFalse(any("cookie" in issue.lower() for issue in issues), issues)
        self.assertEqual(issues, [])

    def test_fbns_only_requires_one_notification_account_with_saved_session(self):
        with TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.json"
            capture.write_text("{}")
            session = Path(directory) / "observer.json"
            session.write_text("{}", encoding="utf-8")
            account = SimpleNamespace(role="notification_only", session_file=session)
            patches = self._patch_common_runtime([account, SimpleNamespace(role="capture", session_file=capture)])
            with patches[0], patches[1], patches[2], patch.object(config, "FBNS_ONLY", True):
                issues = config.validate_runtime_configuration()
        self.assertEqual(issues, [])

    def test_fbns_only_rejects_notification_account_without_session_file(self):
        account = SimpleNamespace(
            role="notification_only",
            session_file=Path("missing-notification-session.json"),
        )
        patches = self._patch_common_runtime([account])
        with patches[0], patches[1], patches[2], patch.object(config, "FBNS_ONLY", True):
            issues = config.validate_runtime_configuration()
        self.assertTrue(any("arquivo de sessao" in issue.lower() for issue in issues), issues)

    def test_polling_requires_capture_account_not_only_notification_account(self):
        account = SimpleNamespace(
            role="notification_only",
            is_capture_account=lambda: False,
            is_usable=lambda: True,
        )
        patches = self._patch_common_runtime([account])
        with patches[0], patches[1], patches[2], patch.object(config, "FBNS_ONLY", False):
            issues = config.validate_runtime_configuration()
        self.assertTrue(any("role=capture" in issue for issue in issues), issues)


if __name__ == "__main__":
    unittest.main()
