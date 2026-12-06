import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import live_archive.monitor as monitor


class SessionFingerprintRestoreTests(unittest.TestCase):
    def test_complete_saved_fingerprint_is_not_partially_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            client = Mock()
            saved = {"device_settings": {"device_id": "saved-device"}, "uuids": {"uuid": "saved-uuid"}}
            client.get_settings.return_value = saved
            account = SimpleNamespace(label="restore", session_file=path, proxy="")
            with patch.object(monitor, "_new_client", return_value=client):
                result = monitor._login_with_session_file(account)
            self.assertIs(result, client)
            client.load_settings.assert_called_once_with(str(path))
            client.account_info.assert_not_called()
            client.set_device.assert_not_called()
            client.set_uuids.assert_not_called()
            self.assertNotIn("challenge_code_handler", client.__dict__)


if __name__ == "__main__":
    unittest.main()
