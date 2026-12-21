import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from live_archive import direct_settings as ds


class DirectSettingsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, DIRECT_SETTINGS_FILE=str(root / "config.json")))
        self.enterContext(patch.object(ds, "HEARTBEAT_PATH", root / "heartbeat.json"))
        self.path = root / "realtime.json"
        self.details = dict(control_target="example", candidate="a"*20, candidate_at=int(time.time()))
        self.body = dict(target="example", tag="a"*20, forward=True, seen=self.details["candidate_at"])

    def heartbeat(self, age=0):
        self.path.write_text(json.dumps(dict(status="connected", timestamp=(time.time()-age)*1000,
                                             details=self.details)))

    def test_scoped_and_reversible(self):
        self.heartbeat()
        ds.save(["example"], self.body)
        self.assertEqual(ds.selection(["example"]), ("a"*20, True))
        self.assertEqual(ds.selection(["other"]), ("", False))
        self.path.unlink()
        ds.save(["example"], dict(forward=False))
        self.assertEqual(ds.selection(["example"], "123", True), ("", False))

    def test_reject_unconfirmed_or_stale(self):
        self.heartbeat()
        for invalid in (dict(tag="b"*20), dict(target="other"), dict(forward="false"), dict(seen=0)):
            with self.assertRaises(ValueError):
                ds.save(["example"], {**self.body, **invalid})
        self.heartbeat(90)
        with self.assertRaises(ValueError):
            ds.save(["example"], self.body)
        self.details["candidate_at"] -= 90000
        self.heartbeat()
        with self.assertRaises(ValueError):
            ds.save(["example"], self.body)
