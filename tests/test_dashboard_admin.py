import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.dashboard_accounts as dashboard_accounts


class DashboardAdminTests(unittest.TestCase):
    def test_save_account_updates_session_file_without_returning_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts_file = root / "accounts.json"
            state_file = root / "state.json"
            session_file = root / "sessions" / "capture-account.json"
            accounts_file.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "label": "capture-account",
                                "username": "old_user",
                                "session_file": str(session_file),
                                "enabled": True,
                                "private_api_enabled": False,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(dashboard_accounts, "INSTAGRAM_ACCOUNTS_FILE", accounts_file), patch.object(
                dashboard_accounts, "STATE_FILE", state_file
            ):
                account = dashboard_accounts.save_account(
                    {
                        "label": "capture-account",
                        "username": "new_user",
                        "session_id": "123:secret-session",
                        "enabled": True,
                        "private_api_enabled": False,
                    }
                )

                self.assertTrue(account["has_session_id"])
                self.assertNotIn("session_id", account)
                self.assertNotIn("password", account)
                self.assertEqual(
                    json.loads(session_file.read_text(encoding="utf-8"))["cookies"]["sessionid"],
                    "123:secret-session",
                )

    def test_list_accounts_exposes_health_but_not_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts_file = root / "accounts.json"
            accounts_file.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "label": "sample-account",
                                "username": "viewer",
                                "password": "secret-password",
                                "session_id": "123:secret-session",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(dashboard_accounts, "INSTAGRAM_ACCOUNTS_FILE", accounts_file), patch.object(
                dashboard_accounts, "STATE_FILE", root / "state.json"
            ):
                account = dashboard_accounts.list_accounts()[0]
                self.assertEqual(account["username"], "viewer")
                self.assertTrue(account["has_password"])
                self.assertTrue(account["has_session_id"])
                self.assertNotIn("password", account)
                self.assertNotIn("session_id", account)

    def test_session_kind_and_invalid_file_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            self.assertEqual(dashboard_accounts._session_kind(path), "missing")
            path.write_text("{")
            with self.assertRaises(dashboard_accounts.AccountAdminError):
                dashboard_accounts._write_session_cookie(path, "123:test")
            self.assertEqual(path.read_text(), "{")
            path.write_text("{}")
            self.assertEqual(dashboard_accounts._session_kind(path), "invalid")
            dashboard_accounts._write_session_cookie(path, "123:test")
            self.assertEqual(dashboard_accounts._session_kind(path), "cookie")

    def test_global_instagram_rate_limit_is_visible_only_on_capture_accounts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts_file = root / "accounts.json"
            accounts_file.write_text(json.dumps({"accounts": [
                {"label": "capture", "username": "capture_user", "session_file": str(root / "capture.json")},
                {"label": "observer", "username": "observer_user", "role": "notification_only", "session_file": str(root / "observer.json")},
            ]}), encoding="utf-8")
            state_file = root / "state.json"
            state_file.write_text(json.dumps({"egress_cooldowns": {
                "instagram": "2099-01-01T00:00:00+00:00",
            }}), encoding="utf-8")

            with patch.object(dashboard_accounts, "INSTAGRAM_ACCOUNTS_FILE", accounts_file), patch.object(
                dashboard_accounts, "STATE_FILE", state_file
            ):
                accounts = {item["label"]: item for item in dashboard_accounts.list_accounts()}
                self.assertEqual(accounts["capture"]["health"]["status"], "cooldown")
                self.assertEqual(accounts["observer"]["health"]["status"], "configured")

    def test_capture_role_enables_monitoring_without_exposing_transport_toggle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            accounts_file = root / "accounts.json"
            with patch.object(dashboard_accounts, "INSTAGRAM_ACCOUNTS_FILE", accounts_file), patch.object(
                dashboard_accounts, "STATE_FILE", root / "state.json"
            ):
                account = dashboard_accounts.save_account({
                    "label": "capture",
                    "username": "viewer",
                    "session_id": "123:session",
                    "enabled": True,
                    "role": "capture",
                    # Legacy client field must not change the role's behavior.
                    "private_api_enabled": False,
                })
                self.assertTrue(account["private_api_enabled"])
                saved = json.loads(accounts_file.read_text(encoding="utf-8"))
                self.assertTrue(saved["accounts"][0]["private_api_enabled"])


if __name__ == "__main__":
    unittest.main()
