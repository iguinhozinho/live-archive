import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.media_finalizer as media_finalizer


class MediaQualityAudioTests(unittest.TestCase):
    def test_health_audio_gaps_are_reused_and_lower_candidate_score(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad = root / "audio-gaps.mkv"
            good = root / "clean-audio.mkv"
            bad.write_bytes(b"same-size")
            good.write_bytes(b"same-size")
            for path, count, max_gap in ((bad, 2, 1.8), (good, 0, 0.0)):
                Path(str(path) + ".health.json").write_text(
                    json.dumps({
                        "timestamp_gaps": [
                            {
                                "stream": "v:0",
                                "threshold_seconds": 1.0,
                                "gap_count": 0,
                                "max_gap_seconds": 0,
                                "bitrate_kbps": 450.0,
                            },
                            {
                                "stream": "a:0",
                                "threshold_seconds": 1.0,
                                "gap_count": count,
                                "max_gap_seconds": max_gap,
                                "bitrate_kbps": 128.0,
                            },
                        ]
                    }),
                    encoding="utf-8",
                )

            def validation(path):
                return media_finalizer.MediaValidation(
                    path=Path(path), valid=True, duration=30.0, has_video=True, has_audio=True
                )

            with patch.object(media_finalizer, "probe_media_file", side_effect=validation), \
                 patch.object(media_finalizer, "_timestamp_gap_summary") as scan:
                bad_quality = media_finalizer.analyze_media_quality(bad)
                good_quality = media_finalizer.analyze_media_quality(good)
                selected = media_finalizer.choose_best_media_file([bad, good])

        self.assertEqual((bad_quality.audio_gap_count, bad_quality.audio_max_gap_seconds), (2, 1.8))
        self.assertEqual((good_quality.audio_gap_count, good_quality.audio_max_gap_seconds), (0, 0.0))
        self.assertLess(bad_quality.score, good_quality.score)
        self.assertEqual(selected, good)
        scan.assert_not_called()

    def test_health_scan_error_falls_back_to_ffprobe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.mkv"
            path.write_bytes(b"media")
            Path(str(path) + ".health.json").write_text(
                json.dumps({
                    "timestamp_gaps": [
                        {"stream": "v:0", "threshold_seconds": 1.0, "gap_count": 0, "max_gap_seconds": 0},
                        {"stream": "a:0", "threshold_seconds": 1.0, "error": "ffprobe timeout"},
                    ]
                }),
                encoding="utf-8",
            )
            validation = media_finalizer.MediaValidation(
                path=path, valid=True, duration=12.0, has_video=True, has_audio=True
            )

            def scan(_path, stream, threshold_seconds=1.0, duration_seconds=None):
                if stream == "a:0":
                    return {"gap_count": 1, "max_gap_seconds": 1.2}
                return {"gap_count": 0, "max_gap_seconds": 0}

            with patch.object(media_finalizer, "probe_media_file", return_value=validation), \
                 patch.object(media_finalizer, "_timestamp_gap_summary", side_effect=scan) as probe_packets:
                quality = media_finalizer.analyze_media_quality(path)

        self.assertEqual((quality.audio_gap_count, quality.audio_max_gap_seconds), (1, 1.2))
        self.assertTrue(any(call.args[1] == "a:0" for call in probe_packets.call_args_list))

    def test_packet_scan_estimates_per_stream_bitrate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capture.mkv"
            path.write_bytes(b"media")
            ffprobe = type(
                "Result",
                (),
                {"returncode": 0, "stdout": "0.0,1000\n1.0,1000\n", "stderr": ""},
            )()
            with patch.object(media_finalizer.subprocess, "run", return_value=ffprobe) as run:
                summary = media_finalizer._timestamp_gap_summary(
                    path, "v:0", duration_seconds=2.0
                )

        self.assertEqual(summary["packet_bytes"], 2000)
        self.assertEqual(summary["bitrate_kbps"], 8.0)
        self.assertIn("packet=pts_time,size", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
