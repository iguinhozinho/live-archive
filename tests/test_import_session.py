import json
import tempfile
import unittest
from pathlib import Path

from live_archive.fbns_listener.import_session import install


class ImportTests(unittest.TestCase):
    def test_import_is_explicit_and_preserves_old_session(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            original = root / "old.json"
            original.write_text('{"cookies":{"sessionid":"123:old"}}')
            config = root / "accounts.json"
            config.write_text(json.dumps([dict(role="notification_only", session_file=str(original))]))
            profile = dict(authorization_data=dict(sessionid="999:new"), device_settings={"model":"test"},
                           uuids=dict(phone_id="a", uuid="b", android_device_id="c"))
            before = config.read_bytes()
            with self.assertRaises(ValueError):
                install(profile, config, root)
            self.assertEqual(before, config.read_bytes())
            profile["authorization_data"]["sessionid"] = "123:new"
            install(profile, config, root)
            self.assertNotEqual(before, config.read_bytes())
            self.assertNotIn("123:new", config.read_text())
            self.assertEqual(original.read_text(), '{"cookies":{"sessionid":"123:old"}}')
            self.assertEqual(json.loads(next((root / "sessions").glob("*.json")).read_text()), profile)
