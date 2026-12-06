import json
import tempfile
import unittest
from pathlib import Path

from live_archive.refresh_notification_session import _replace_session_id


class RefreshNotificationSessionTests(unittest.TestCase):
    def test_replaces_cookie_locally_and_preserves_session_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "notify.json"
            original = {
                "cookies": {"sessionid": "12345:old-session"},
                "authorization_data": {"sessionid": "12345:old-session", "ds_user_id": "12345"},
                "uuids": {"phone_id": "keep-device"},
            }
            session_file.write_text(json.dumps(original), encoding="utf-8")
            config_path = root / "accounts.json"
            config_path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "label": "notify",
                                "username": "notification_account",
                                "role": "notification_only",
                                "enabled": True,
                                "session_file": str(session_file),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            new_session = "12345:" + "n" * 48

            label = _replace_session_id(new_session, config_path, root)

            updated = json.loads(session_file.read_text(encoding="utf-8"))
            self.assertEqual(label, "notify")
            self.assertEqual(updated["cookies"]["sessionid"], new_session)
            self.assertEqual(updated["authorization_data"]["sessionid"], new_session)
            self.assertEqual(updated["authorization_data"]["ds_user_id"], "12345")
            self.assertEqual(updated["uuids"], {"phone_id": "keep-device"})

    def test_rejects_different_account_without_modifying_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session_file = root / "notify.json"
            original = {"cookies": {"sessionid": "12345:old-session"}}
            session_file.write_text(json.dumps(original), encoding="utf-8")
            config_path = root / "accounts.json"
            config_path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "label": "notify",
                                "role": "notification_only",
                                "session_file": str(session_file),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            before = session_file.read_bytes()

            with self.assertRaisesRegex(ValueError, "mesma conta"):
                _replace_session_id("67890:" + "n" * 48, config_path, root)

            self.assertEqual(session_file.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
