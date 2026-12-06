import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import live_archive.media_finalizer as media_finalizer
import live_archive.recording_quality as recording_quality


class RecordingQualityTests(unittest.TestCase):
    def test_media_validation_preserves_video_dimensions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mkv"
            path.write_bytes(b"media")
            payload = {
                "format": {"duration": "10"},
                "streams": [
                    {"codec_type": "video", "width": 1280, "height": 720},
                    {"codec_type": "audio"},
                ],
            }
            with patch.object(
                media_finalizer.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
            ):
                validation = media_finalizer.probe_media_file(path)

        self.assertTrue(validation.valid)
        self.assertEqual((validation.video_width, validation.video_height), (1280, 720))
        self.assertTrue(validation.has_audio)

    def test_report_compares_resolution_to_highest_bandwidth_representation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mkv"
            path.write_bytes(b"media")
            path.with_suffix(".mpd.analysis.json").write_text(
                json.dumps({"best_video": {"width": 1280, "height": 720, "bandwidth_kbps": 1600}}),
                encoding="utf-8",
            )
            quality = SimpleNamespace(
                validation=SimpleNamespace(
                    valid=True,
                    duration=20.0,
                    issues=[],
                    video_width=640,
                    video_height=360,
                ),
                bitrate_kbps=900.0,
                video_gap_count=0,
                video_max_gap_seconds=0.0,
            )
            with patch.object(recording_quality, "analyze_media_quality", return_value=quality):
                report = recording_quality.build_recording_quality_report(path)

        self.assertTrue(report.suspicious)
        self.assertEqual((report.video_width, report.video_height), (640, 360))
        self.assertEqual((report.manifest_best_video_width, report.manifest_best_video_height), (1280, 720))
        self.assertTrue(any("representacao de maior banda" in issue for issue in report.issues))
        text = report.telegram_text("example")
        self.assertIn("Resolucao final: 640x360", text)
        self.assertIn("Representacao de maior banda no MPD: 1280x720", text)

    def test_audio_timestamp_gap_is_in_quality_report_and_telegram(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mkv"
            path.write_bytes(b"media")
            Path(str(path) + ".health.json").write_text(
                json.dumps({
                    "timestamp_gaps": [
                        {"stream": "a:0", "threshold_seconds": 1.0, "gap_count": 1, "max_gap_seconds": 1.4}
                    ]
                }),
                encoding="utf-8",
            )
            quality = SimpleNamespace(
                validation=SimpleNamespace(valid=True, duration=20.0, issues=[], has_audio=True),
                bitrate_kbps=900.0,
                video_gap_count=0,
                video_max_gap_seconds=0.0,
                audio_gap_count=0,
                audio_max_gap_seconds=0.0,
            )
            with patch.object(recording_quality, "analyze_media_quality", return_value=quality):
                report = recording_quality.build_recording_quality_report(path)

        self.assertTrue(report.suspicious)
        self.assertEqual((report.audio_gap_count, report.audio_max_gap_seconds), (1, 1.4))
        self.assertTrue(any("gap de audio alto" in issue for issue in report.issues))
        self.assertIn("Gaps audio: 1 (maior 1.4s)", report.telegram_text("example"))

    def test_manifest_video_bandwidth_compares_against_video_track_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mkv"
            path.write_bytes(b"media")
            path.with_suffix(".mpd.analysis.json").write_text(
                json.dumps({"best_video": {"width": 1920, "height": 1080, "bandwidth_kbps": 1200}}),
                encoding="utf-8",
            )
            quality = SimpleNamespace(
                validation=SimpleNamespace(
                    valid=True,
                    duration=20.0,
                    issues=[],
                    video_width=1920,
                    video_height=1080,
                    has_audio=True,
                ),
                bitrate_kbps=500.0,
                video_bitrate_kbps=250.0,
                audio_bitrate_kbps=128.0,
                video_gap_count=0,
                video_max_gap_seconds=0.0,
                audio_gap_count=0,
                audio_max_gap_seconds=0.0,
            )
            with patch.object(recording_quality, "analyze_media_quality", return_value=quality):
                report = recording_quality.build_recording_quality_report(path)

        self.assertTrue(report.suspicious)
        self.assertEqual(report.video_bitrate_kbps, 250.0)
        self.assertTrue(any("bitrate de video" in issue for issue in report.issues))
        self.assertIn("Bitrate total: 500 kbps", report.telegram_text("example"))
        self.assertIn("Bitrate de video: 250 kbps", report.telegram_text("example"))
        self.assertIn("Bitrate de audio: 128 kbps", report.telegram_text("example"))

    def test_total_bitrate_is_not_used_as_video_bitrate_when_track_rate_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mkv"
            path.write_bytes(b"media")
            path.with_suffix(".mpd.analysis.json").write_text(
                json.dumps({"best_video": {"width": 640, "height": 360, "bandwidth_kbps": 1200}}),
                encoding="utf-8",
            )
            quality = SimpleNamespace(
                validation=SimpleNamespace(valid=True, duration=20.0, issues=[]),
                bitrate_kbps=500.0,
                video_gap_count=0,
                video_max_gap_seconds=0.0,
            )
            with patch.object(recording_quality, "analyze_media_quality", return_value=quality):
                report = recording_quality.build_recording_quality_report(path)

        self.assertFalse(any("bitrate de video" in issue for issue in report.issues))


if __name__ == "__main__":
    unittest.main()
