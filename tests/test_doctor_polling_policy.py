import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.doctor as doctor


class DoctorPollingPolicyTests(unittest.TestCase):
    def test_recommended_five_minute_intervals_are_healthy(self):
        with patch.object(doctor, "_ok"), patch.object(doctor, "_warn") as warn:
            self.assertTrue(doctor._check_poll_interval("POLL_INTERVAL", 300))
            self.assertTrue(doctor._check_poll_interval("FALLBACK_POLL_INTERVAL", 300))
            warn.assert_not_called()

    def test_aggressive_or_very_slow_intervals_are_flagged(self):
        with patch.object(doctor, "_ok"), patch.object(doctor, "_warn") as warn:
            self.assertFalse(doctor._check_poll_interval("POLL_INTERVAL", 60))
            self.assertFalse(doctor._check_poll_interval("FALLBACK_POLL_INTERVAL", 900))
            self.assertEqual(warn.call_count, 2)

    def test_moderate_jitter_is_healthy_and_invalid_range_is_flagged(self):
        with patch.object(doctor, "_ok"), patch.object(doctor, "_warn") as warn:
            self.assertTrue(doctor._check_poll_jitter("POLL_JITTER", 20, 45))
            self.assertFalse(doctor._check_poll_jitter("POLL_JITTER", 45, 20))
            self.assertFalse(doctor._check_poll_jitter("POLL_JITTER", 0, 91))
            self.assertEqual(warn.call_count, 2)

    def test_legacy_unsupported_live_from_start_value_is_reported(self):
        with patch.object(doctor, "_warn") as warn:
            self.assertFalse(doctor._check_legacy_live_from_start("true"))
            warn.assert_called_once()
        self.assertTrue(doctor._check_legacy_live_from_start("false"))

    def test_instagram_environment_no_longer_exposes_unsupported_flag(self):
        root = Path(__file__).resolve().parents[1]
        for relative_path in (".env.example", "src/live_archive/config.py", "src/live_archive/downloader.py"):
            self.assertNotIn(
                "YTDLP_LIVE_FROM_START",
                (root / relative_path).read_text(encoding="utf-8"),
                relative_path,
            )
        self.assertNotIn("--live-from-start", (root / "src/live_archive/downloader.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
