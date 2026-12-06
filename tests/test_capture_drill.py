import io
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from live_archive.capture_drill import _verify_capture
from live_archive.media_finalizer import MediaQuality, MediaValidation


class CaptureDrillTests(unittest.TestCase):
    def test_capture_verdict(self):
        path = Path("synthetic.mkv")
        cases = (
            ("complete", True, 12.1, 0, "video\naudio\n", True),
            ("truncated", True, 9.0, 0, "video\naudio\n", False),
            ("invalid", False, 12.0, 0, "video\naudio\n", False),
            ("no_audio", True, 12.0, 0, "video\n", False),
            ("probe_error", True, 12.0, 1, "video\naudio\n", False),
        )
        for name, valid, duration, code, streams, expected in cases:
            quality = MediaQuality(path, MediaValidation(path, valid, duration))
            probe_result = subprocess.CompletedProcess(["ffprobe"], code, stdout=streams)
            with self.subTest(name=name), redirect_stdout(io.StringIO()), patch(
                "live_archive.capture_drill.analyze_media_quality", return_value=quality
            ), patch("live_archive.capture_drill.subprocess.run", return_value=probe_result) as probe:
                self.assertEqual(_verify_capture(path, 12), expected)
                self.assertEqual(probe.called, valid and abs(duration - 12) <= 1)

    def test_probe_timeout_reports_failure(self):
        path = Path("synthetic.mkv")
        quality = MediaQuality(path, MediaValidation(path, True, 12.0))
        with redirect_stdout(io.StringIO()) as output, patch(
            "live_archive.capture_drill.analyze_media_quality", return_value=quality
        ), patch("live_archive.capture_drill.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 15)):
            self.assertFalse(_verify_capture(path, 12))
        self.assertIn("[FAIL]", output.getvalue())
        self.assertIn("TimeoutExpired", output.getvalue())

    def test_gap_fails_even_at_expected_duration(self):
        path = Path("synthetic.mkv")
        quality = MediaQuality(path, MediaValidation(path, True, 12.0), video_gap_count=1)
        with redirect_stdout(io.StringIO()), patch(
            "live_archive.capture_drill.analyze_media_quality", return_value=quality
        ), patch("live_archive.capture_drill.subprocess.run") as probe:
            self.assertFalse(_verify_capture(path, 12))
            probe.assert_not_called()
