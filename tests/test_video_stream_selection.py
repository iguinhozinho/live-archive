import json
import functools
import http.server
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import live_archive.downloader as downloader


class VideoSelectionTests(unittest.TestCase):
    def test_selects_highest_bandwidth_with_actual_stream_indexes(self):
        streams = [
            {"index": 1, "codec_type": "video", "width": 360, "height": 640, "bit_rate": "180000"},
            {"index": 4, "codec_type": "video", "width": 720, "height": 1280, "bit_rate": "700000"},
            {"index": 8, "codec_type": "audio", "bit_rate": "96000"},
            {"index": 10, "codec_type": "audio", "bit_rate": "160000"},
        ]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))):
            selected = downloader._select_manifest_streams("https://example.invalid/live.mpd")
        self.assertEqual(selected, (4, 10))
        cmd = downloader._ffmpeg_direct_command(
            "https://example.invalid/live.mpd", Path("out.mkv"), selected[0], audio_index=selected[1]
        )
        self.assertIn("0:4", cmd)
        self.assertIn("0:10?", cmd)

    def test_higher_bandwidth_can_beat_larger_resolution(self):
        streams = [
            {"index": 2, "codec_type": "video", "width": 1920, "height": 1080,
             "tags": {"variant_bitrate": "350000"}},
            {"index": 5, "codec_type": "video", "width": 1280, "height": 720,
             "tags": {"variant_bitrate": "1600000"}},
        ]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))):
            selected = downloader._select_manifest_streams("https://example.invalid/live.mpd")
        self.assertEqual(selected[0], 5)

    def test_resolution_is_fallback_when_manifest_has_no_bitrate(self):
        streams = [
            {"index": 1, "codec_type": "video", "width": 640, "height": 360},
            {"index": 6, "codec_type": "video", "width": 1280, "height": 720},
        ]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))):
            selected = downloader._select_manifest_streams("https://example.invalid/live.mpd")
        self.assertEqual(selected[0], 6)

    def test_audio_prefers_advertised_mpd_bandwidth_and_logs_representation(self):
        streams = [
            {"index": 3, "codec_type": "audio", "bit_rate": "128000",
             "tags": {"id": "audio-low", "variant_bitrate": "128000", "language": "eng"}},
            {"index": 7, "codec_type": "audio", "bit_rate": "64000",
             "tags": {"id": "audio-high", "variant_bitrate": "192000", "language": "eng"}},
        ]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))), \
             patch.object(downloader.log, "info") as info:
            selected = downloader._select_manifest_streams("https://example.invalid/live.mpd")
        self.assertEqual(selected, (None, 7))
        self.assertTrue(any("audio-high" in str(call) for call in info.call_args_list))

    def test_same_resolution_prefers_highest_advertised_bitrate(self):
        streams = [
            {"index": 2, "codec_type": "video", "width": 432, "height": 768,
             "bit_rate": "900000", "tags": {"id": "low", "variant_bitrate": "310000"}},
            {"index": 5, "codec_type": "video", "width": 432, "height": 768,
             "bit_rate": "100000", "tags": {"id": "high", "variant_bitrate": "800000"}},
        ]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))):
            selected = downloader._select_video_stream("https://example.invalid/live.mpd")
        self.assertEqual(selected, 5)

    def test_probe_requests_dash_variant_metadata(self):
        streams = [{"index": 3, "codec_type": "video", "width": 720, "height": 1280,
                    "tags": {"id": "best", "variant_bitrate": "900000"}}]
        with patch.object(downloader.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"streams": streams}))) as run:
            downloader._select_video_stream("https://example.invalid/live.mpd")
        cmd = run.call_args.args[0]
        show_entries = cmd[cmd.index("-show_entries") + 1]
        self.assertIn("stream_tags=id,variant_bitrate,language", show_entries)
        self.assertIn("stream_disposition=default", show_entries)

    def test_probe_timeout_preserves_existing_fallback(self):
        with patch.object(downloader.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffprobe", 12)):
            selected = downloader._select_video_stream("https://example.invalid/live.mpd")
        self.assertIsNone(selected)
        cmd = downloader._ffmpeg_direct_command("https://example.invalid/live.mpd", Path("out.mkv"), selected)
        self.assertIn("0:v:0", cmd)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe ausentes")
    def test_real_dash_over_http_selects_highest_bandwidth_video_and_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=360x640:rate=5",
                "-f", "lavfi", "-i", "color=size=720x1280:rate=5", "-f", "lavfi", "-i",
                "sine=frequency=440", "-f", "lavfi", "-i", "sine=frequency=880",
                "-t", "2", "-map", "0:v", "-map", "1:v", "-map", "2:a", "-map", "3:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-b:v:0", "800k", "-b:v:1", "300k",
                "-c:a", "aac", "-b:a:0", "64k", "-b:a:1", "128k",
                "-adaptation_sets", "id=0,streams=v id=1,streams=a",
                "-f", "dash", str(root / "test.mpd"),
            ], capture_output=True, text=True, timeout=30, cwd=directory)
            if result.returncode:
                self.skipTest("FFmpeg sem suporte aos codecs necessarios")
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/test.mpd"
                selected, audio = downloader._select_manifest_streams(url)
                self.assertEqual(selected, 0)
                self.assertIsNotNone(audio)
                manifest_probe = subprocess.run([
                    "ffprobe", "-v", "error", "-show_entries",
                    "stream=index,codec_type,bit_rate:stream_tags=variant_bitrate", "-of", "json", url,
                ], check=True, capture_output=True, text=True, timeout=20)
                probed_streams = json.loads(manifest_probe.stdout)["streams"]
                selected_stream = next(stream for stream in probed_streams if stream["index"] == selected)
                self.assertEqual(selected_stream["tags"]["variant_bitrate"], "800000")
                audio_stream = next(stream for stream in probed_streams if stream["index"] == audio)
                other_audio = max(
                    (stream for stream in probed_streams
                     if stream["codec_type"] == "audio" and stream["index"] != audio),
                    key=lambda stream: int(stream.get("tags", {}).get("variant_bitrate", 0)),
                )
                self.assertGreater(
                    int(audio_stream.get("tags", {}).get("variant_bitrate", 0)),
                    int(other_audio.get("tags", {}).get("variant_bitrate", 0)),
                )
                output = root / "output.mkv"
                direct_cmd = downloader._ffmpeg_direct_command(url, output, selected, audio_index=audio)
                self.assertIn("0:0", direct_cmd)
                self.assertIn(f"0:{audio}?", direct_cmd)
                subprocess.run(direct_cmd,
                               check=True, capture_output=True, timeout=30)
                probed = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                         "stream=codec_type,width,height", "-of", "json", str(output)],
                                        check=True, capture_output=True, text=True, timeout=20)
                streams = json.loads(probed.stdout)["streams"]
                video = next(s for s in streams if s["codec_type"] == "video")
                self.assertEqual((video["width"], video["height"]), (360, 640))
                self.assertEqual(sum(s["codec_type"] == "audio" for s in streams), 1)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()


if __name__ == "__main__":
    unittest.main()
