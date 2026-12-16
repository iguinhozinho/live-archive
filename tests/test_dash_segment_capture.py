import unittest
from fractions import Fraction
import json
import functools
import http.server
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import live_archive.dash_segment_capture as dash_segment_capture
from live_archive.dash_segment_capture import (
    UnsupportedDashManifest,
    _manifest_retry_delay,
    limit_preroll,
    parse_live_mpd,
    record_live_mpd,
)


class DashSegmentParserTests(unittest.TestCase):
    def _mpd(self, *, audio_start="10000", audio_timeline=None, video_timeline=None, video_template=None):
        video_timeline = video_timeline or '<S t="10000" d="2000" r="2" />'
        audio_timeline = audio_timeline or f'<S t="{audio_start}" d="2000" r="2" />'
        video_template = video_template or (
            '<SegmentTemplate timescale="1000" startNumber="90" '
            'initialization="init-$RepresentationID$.mp4?sig=fixture" '
            'media="chunk-$RepresentationID$-$Time$.m4s?sig=fixture">'
            f"<SegmentTimeline>{video_timeline}</SegmentTimeline></SegmentTemplate>"
        )
        return f"""<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
  minimumUpdatePeriod="PT2S" timeShiftBufferDepth="PT30S">
  <BaseURL>https://cdn.example.test/session/</BaseURL>
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="video-low" bandwidth="300000" width="1920" height="1080">
        <SegmentTemplate timescale="1000" startNumber="90"
          initialization="init-$RepresentationID$.mp4?sig=fixture"
          media="chunk-$RepresentationID$-$Time$.m4s?sig=fixture">
          <SegmentTimeline><S t="0" d="2000" /></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
      <Representation id="video-high" bandwidth="500000" width="1280" height="720">
        {video_template}
      </Representation>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4">
      <Representation id="audio" bandwidth="96000">
        <SegmentTemplate timescale="1000" startNumber="90"
          initialization="init-$RepresentationID$.mp4?sig=fixture"
          media="chunk-$RepresentationID$-$Time$.m4s?sig=fixture">
          <SegmentTimeline>{audio_timeline}</SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

    def test_selects_advertised_best_bandwidth_and_pairs_matching_segments(self):
        mpd = self._mpd()
        parsed = parse_live_mpd(mpd, "https://cdn.example.test/manifest.mpd?private=hidden")

        self.assertEqual(parsed.video.representation_id, "video-high")
        self.assertEqual((parsed.video.width, parsed.video.height), (1280, 720))
        self.assertEqual(parsed.video.bandwidth, 500000)
        self.assertEqual(parsed.audio.representation_id, "audio")
        self.assertEqual(len(parsed.pairs), 3)
        self.assertEqual(parsed.pairs[0].position, Fraction(10, 1))
        self.assertEqual(
            parsed.video.segment_url(parsed.pairs[0].video),
            "https://cdn.example.test/session/chunk-video-high-10000.m4s?sig=fixture",
        )
        self.assertEqual(
            parsed.video.initialization_url,
            "https://cdn.example.test/session/init-video-high.mp4?sig=fixture",
        )

    def test_preroll_limit_keeps_whole_segments_inside_the_requested_window(self):
        parsed = parse_live_mpd(self._mpd(), "https://cdn.example.test/manifest.mpd")

        selected = limit_preroll(parsed.pairs, 4.0, video_timescale=parsed.video.timescale)

        self.assertEqual([pair.video.timestamp for pair in selected], [12000, 14000])

    def test_bounded_negative_repeat_is_expanded_without_guessing(self):
        timeline = '<S t="10000" d="2000" r="-1" /><S t="16000" d="2000" />'
        parsed = parse_live_mpd(
            self._mpd(
                video_timeline=timeline,
                audio_timeline='<S t="10000" d="2000" r="3" />',
            ),
            "https://cdn.example.test/manifest.mpd",
        )

        self.assertEqual([pair.video.timestamp for pair in parsed.pairs], [10000, 12000, 14000, 16000])

    def test_unbounded_negative_repeat_is_rejected(self):
        with self.assertRaises(UnsupportedDashManifest):
            parse_live_mpd(
                self._mpd(video_timeline='<S t="10000" d="2000" r="-1" />'),
                "https://cdn.example.test/manifest.mpd",
            )

    def test_unaligned_audio_and_video_timestamps_are_rejected(self):
        with self.assertRaises(UnsupportedDashManifest):
            parse_live_mpd(
                self._mpd(audio_start="11000"),
                "https://cdn.example.test/manifest.mpd",
            )

    def test_manifest_retry_backoff_caps_without_polling_faster_than_config(self):
        self.assertEqual(_manifest_retry_delay(1, 2), 2)
        self.assertEqual(_manifest_retry_delay(3, 2), 4)
        self.assertEqual(_manifest_retry_delay(20, 2), 30)
        self.assertEqual(_manifest_retry_delay(1, 5), 5)

    def test_small_audio_video_clock_offset_is_paired_without_reusing_segments(self):
        parsed = parse_live_mpd(
            self._mpd(
                video_timeline='<S t="10000" d="2000" r="2" />',
                audio_timeline='<S t="10015" d="2000" r="2" />',
            ),
            "https://cdn.example.test/manifest.mpd",
        )

        self.assertEqual(len(parsed.pairs), 3)
        self.assertEqual(
            [pair.audio.timestamp for pair in parsed.pairs],
            [10015, 12015, 14015],
        )

    def test_unknown_template_variable_is_rejected(self):
        template = (
            '<SegmentTemplate timescale="1000" initialization="init.mp4" '
            'media="chunk-$SubNumber$.m4s"><SegmentTimeline>'
            '<S t="10000" d="2000" /></SegmentTimeline></SegmentTemplate>'
        )
        with self.assertRaises(UnsupportedDashManifest):
            parse_live_mpd(
                self._mpd(video_template=template),
                "https://cdn.example.test/manifest.mpd",
            )

    def _capture_mpd(self, timeline):
        return f"""<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"
  timeShiftBufferDepth="PT20S" minimumUpdatePeriod="PT2S">
  <BaseURL>https://cdn.example.test/live/</BaseURL>
  <Period>
    <AdaptationSet mimeType="video/mp4"><Representation id="video" bandwidth="800000" width="720" height="1280">
      <SegmentTemplate timescale="1000" initialization="init-video.mp4?sig=demo"
        media="chunk-video-$Time$.m4s?sig=demo"><SegmentTimeline>{timeline}</SegmentTimeline></SegmentTemplate>
    </Representation></AdaptationSet>
    <AdaptationSet mimeType="audio/mp4"><Representation id="audio" bandwidth="128000">
      <SegmentTemplate timescale="1000" initialization="init-audio.mp4?sig=demo"
        media="chunk-audio-$Time$.m4s?sig=demo"><SegmentTimeline>{timeline}</SegmentTimeline></SegmentTemplate>
    </Representation></AdaptationSet>
  </Period>
</MPD>"""

    def test_live_capture_downloads_initial_window_and_only_new_pairs(self):
        initial = self._capture_mpd('<S t="10000" d="2000" r="1" />')
        updated = self._capture_mpd('<S t="12000" d="2000" r="1" />')
        manifest_responses = [(initial, False, None), (updated, True, None)]

        def fake_fetch(url, **_kwargs):
            path = url.split("?", 1)[0]
            if path.endswith("init-video.mp4"):
                return b"video-init", None
            if path.endswith("init-audio.mp4"):
                return b"audio-init", None
            kind = "video" if "chunk-video-" in path else "audio"
            timestamp = path.rsplit("-", 1)[-1].split(".", 1)[0]
            return f"{kind}-{timestamp}".encode(), None

        def fake_mux(video_path, audio_path, output_path):
            self.assertEqual(video_path.read_bytes(), b"video-initvideo-10000video-12000video-14000")
            self.assertEqual(audio_path.read_bytes(), b"audio-initaudio-10000audio-12000audio-14000")
            output_path.write_bytes(b"synthetic mkv")
            return True, "ok"

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(dash_segment_capture, "_fetch_manifest", side_effect=manifest_responses) as fetch_manifest, \
             patch.object(dash_segment_capture, "_fetch_bytes", side_effect=fake_fetch), \
             patch.object(dash_segment_capture, "_mux_tracks", side_effect=fake_mux):
            output = Path(directory) / "capture.raw.mkv"
            result = record_live_mpd(
                "https://cdn.example.test/live/manifest.mpd?sig=demo",
                output,
                poll_interval_seconds=0.01,
                end_idle_seconds=30,
            )

            self.assertTrue(result.supported)
            self.assertTrue(result.started)
            self.assertEqual(result.path, output)
            self.assertEqual(fetch_manifest.call_count, 2)
            report = json.loads(result.report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["pairs_written"], 3)
            self.assertEqual(report["pairs_attempted"], 3)
            self.assertEqual(report["stop_reason"], "broadcast_ended_header")

    def test_retried_pair_is_removed_from_missing_report_after_success(self):
        initial = self._capture_mpd('<S t="10000" d="2000" r="2" />')
        updated = self._capture_mpd('<S t="10000" d="2000" r="2" />')
        manifest_responses = [(initial, False, None), (updated, True, None)]
        attempts = {}

        def fake_fetch(url, **_kwargs):
            path = url.split("?", 1)[0]
            if path.endswith("init-video.mp4"):
                return b"video-init", None
            if path.endswith("init-audio.mp4"):
                return b"audio-init", None
            attempts[path] = attempts.get(path, 0) + 1
            if path.endswith("chunk-video-12000.m4s") and attempts[path] == 1:
                return None, "http_404"
            kind = "video" if "chunk-video-" in path else "audio"
            timestamp = path.rsplit("-", 1)[-1].split(".", 1)[0]
            return f"{kind}-{timestamp}".encode(), None

        def fake_mux(_video_path, _audio_path, output_path):
            for kind, track in (("video", _video_path), ("audio", _audio_path)):
                expected = f"{kind}-init{kind}-10000{kind}-12000{kind}-14000"
                self.assertEqual(track.read_bytes(), expected.encode())
            output_path.write_bytes(b"synthetic mkv")
            return True, "ok"

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(dash_segment_capture, "_fetch_manifest", side_effect=manifest_responses), \
             patch.object(dash_segment_capture, "_fetch_bytes", side_effect=fake_fetch), \
             patch.object(dash_segment_capture, "_mux_tracks", side_effect=fake_mux):
            output = Path(directory) / "capture.raw.mkv"
            result = record_live_mpd(
                "https://cdn.example.test/live/manifest.mpd?sig=demo",
                output,
                poll_interval_seconds=0.01,
                end_idle_seconds=30,
            )

            report = json.loads(result.report_path.read_text(encoding="utf-8"))

        self.assertEqual(result.path, output)
        self.assertEqual(attempts["https://cdn.example.test/live/chunk-video-12000.m4s"], 2)
        self.assertEqual(report["pairs_written"], 3)
        self.assertEqual(report["missing_positions"], [])

    def test_initialization_failure_does_not_start_segment_capture(self):
        mpd = self._capture_mpd('<S t="10000" d="2000" />')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(dash_segment_capture, "_fetch_manifest", return_value=(mpd, False, None)), \
             patch.object(dash_segment_capture, "_fetch_bytes", return_value=(None, "http_403")):
            output = Path(directory) / "capture.raw.mkv"
            result = record_live_mpd("https://cdn.example.test/manifest.mpd", output)

        self.assertFalse(result.supported)
        self.assertFalse(result.started)
        self.assertFalse(output.with_suffix(output.suffix + ".segments").exists())

    def test_mux_failure_preserves_downloaded_fmp4_tracks_for_recovery(self):
        mpd = self._capture_mpd('<S t="10000" d="2000" />')

        def fake_fetch(url, **_kwargs):
            return (b"init" if "init-" in url else b"fragment"), None

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(dash_segment_capture, "_fetch_manifest", return_value=(mpd, True, None)), \
             patch.object(dash_segment_capture, "_fetch_bytes", side_effect=fake_fetch), \
             patch.object(dash_segment_capture, "_mux_tracks", return_value=(False, "synthetic failure")):
            output = Path(directory) / "capture.raw.mkv"
            result = record_live_mpd("https://cdn.example.test/manifest.mpd", output)
            video_bytes = (result.work_dir / "video.track.mp4").read_bytes()
            audio_bytes = (result.work_dir / "audio.track.mp4").read_bytes()

        self.assertTrue(result.supported)
        self.assertTrue(result.started)
        self.assertIsNone(result.path)
        self.assertEqual(video_bytes, b"initfragment")
        self.assertEqual(audio_bytes, b"initfragment")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe ausentes")
    def test_real_fmp4_dash_segments_mux_with_audio_video_and_valid_duration(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as output_dir:
            source = Path(source_dir)
            output = Path(output_dir) / "capture.raw.mkv"
            command = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10",
                "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=44100",
                "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "10", "-c:a", "aac", "-b:a", "64k",
                "-adaptation_sets", "id=0,streams=v id=1,streams=a",
                "-seg_duration", "1", "-use_template", "1", "-use_timeline", "1",
                "-f", "dash", "manifest.mpd",
            ]
            generated = subprocess.run(
                command, cwd=source, capture_output=True, text=True, timeout=60
            )
            if generated.returncode:
                self.skipTest("FFmpeg nao conseguiu gerar fixture DASH com codecs disponiveis")

            manifest_path = source / "manifest.mpd"
            manifest_text = manifest_path.read_text(encoding="utf-8")
            self.assertIn('type="static"', manifest_text)
            manifest_path.write_text(
                manifest_text.replace('type="static"', 'type="dynamic"', 1),
                encoding="utf-8",
            )

            class EndedManifestHandler(http.server.SimpleHTTPRequestHandler):
                def end_headers(self):
                    if urlsplit(self.path).path.endswith("/manifest.mpd"):
                        self.send_header("x-fb-video-broadcast-ended", "1")
                    super().end_headers()

                def log_message(self, _format, *_args):
                    return

            handler = functools.partial(EndedManifestHandler, directory=source_dir)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                outcome = record_live_mpd(
                    f"http://127.0.0.1:{server.server_port}/manifest.mpd",
                    output,
                    max_preroll_seconds=10,
                )
            finally:
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()

            self.assertTrue(outcome.supported)
            self.assertTrue(outcome.started)
            self.assertEqual(outcome.path, output)
            self.assertTrue(output.is_file())
            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                    "-of", "json", str(output),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            media = json.loads(probe.stdout)
            self.assertEqual(
                {stream["codec_type"] for stream in media["streams"]},
                {"video", "audio"},
            )
            self.assertAlmostEqual(float(media["format"]["duration"]), 4.0, delta=0.6)
            report = json.loads(outcome.report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["pairs_written"], 4)
            self.assertEqual(report["stop_reason"], "broadcast_ended_header")


if __name__ == "__main__":
    unittest.main()
