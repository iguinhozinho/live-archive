import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import live_archive.downloader as downloader


class DirectCaptureFallbackTests(unittest.TestCase):
    def _run_capture(self, *, fallback_succeeds: bool, direct_succeeds: bool = False):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        download_dir = Path(temp_dir.name)
        paths = {}

        def make_direct_command(_manifest, output_path, *_args, **_kwargs):
            paths["direct_raw"] = Path(output_path)
            return ["ffmpeg", str(output_path)]

        def run_direct(command, *_args, **_kwargs):
            Path(command[-1]).write_bytes(b"direct raw")
            return direct_succeeds

        def run_ytdlp(command, *_args, **_kwargs):
            if fallback_succeeds:
                template = command[command.index("-o") + 1]
                raw_path = Path(template.replace("%(ext)s", "mkv"))
                raw_path.write_bytes(b"fallback raw")
            return fallback_succeeds

        def finalize(source, output):
            output_path = Path(output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if ".direct-partial" in output_path.name:
                output_path.write_bytes(b"direct partial finalized")
            else:
                output_path.write_bytes(b"fallback finalized")
            return output_path

        with (
            patch.object(downloader, "DOWNLOAD_DIR", download_dir),
            patch.object(downloader, "DASH_SEGMENT_CAPTURE_ENABLED", False),
            patch.object(downloader, "ensure_directories"),
            patch.object(downloader, "_save_manifest_snapshot"),
            patch.object(downloader, "_select_manifest_streams", return_value=(None, None)),
            patch.object(downloader, "_ffmpeg_direct_command", side_effect=make_direct_command),
            patch.object(downloader, "_run_ffmpeg_direct", side_effect=run_direct),
            patch.object(downloader, "_run_ytdlp", side_effect=run_ytdlp) as ytdlp,
            patch.object(downloader, "_is_valid_media_file", return_value=False),
            patch.object(downloader, "finalize_recording", side_effect=finalize),
            patch.object(
                downloader,
                "choose_best_media_file",
                side_effect=lambda candidates: next(
                    path for path in candidates if path.parent == download_dir
                ),
            ),
        ):
            result = downloader.download_live(
                username="example_creator",
                manifest_url="https://cdninstagram.com/live/test.mpd?token=test",
                allow_profile_fallback=False,
            )

        return download_dir, paths, Path(result) if result else None, ytdlp

    def test_failed_direct_recording_tries_ytdlp_then_keeps_fallback(self):
        download_dir, paths, result, ytdlp = self._run_capture(fallback_succeeds=True)

        self.assertEqual(ytdlp.call_count, 1)
        self.assertIsNotNone(result)
        self.assertEqual(result.read_bytes(), b"fallback finalized")
        self.assertFalse(paths["direct_raw"].exists())
        alternates = list((download_dir / "alternates").glob("*.mkv"))
        self.assertEqual(len(alternates), 1)
        self.assertEqual(alternates[0].read_bytes(), b"direct partial finalized")

    def test_failed_fallback_promotes_preserved_partial(self):
        _download_dir, paths, result, ytdlp = self._run_capture(fallback_succeeds=False)

        self.assertEqual(ytdlp.call_count, 1)
        self.assertIsNotNone(result)
        self.assertEqual(result.read_bytes(), b"direct partial finalized")
        self.assertFalse(paths["direct_raw"].exists())

    def test_successful_direct_recording_skips_fallback_and_removes_raw(self):
        _download_dir, paths, result, ytdlp = self._run_capture(
            fallback_succeeds=False,
            direct_succeeds=True,
        )

        self.assertEqual(ytdlp.call_count, 0)
        self.assertIsNotNone(result)
        self.assertEqual(result.read_bytes(), b"fallback finalized")
        self.assertFalse(paths["direct_raw"].exists())

    def test_successful_segment_capture_is_finalized_without_duplicate_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            segment_raw = root / "segments" / "capture.raw.mkv"
            segment_raw.parent.mkdir()
            segment_raw.write_bytes(b"segment capture")
            report_path = segment_raw.with_suffix(".mkv.segments.json")
            report_path.write_text("{}", encoding="utf-8")
            outcome = SimpleNamespace(
                supported=True,
                started=True,
                path=segment_raw,
                report_path=report_path,
                work_dir=None,
                reason="broadcast_ended_header",
            )
            ffmpeg = []
            ytdlp = []

            def finalize(_source, destination):
                output = Path(destination)
                output.write_bytes(b"validated final")
                return output

            with (
                patch.object(downloader, "DOWNLOAD_DIR", root),
                patch.object(downloader, "ensure_directories"),
                patch.object(downloader, "_save_manifest_snapshot"),
                patch.object(downloader, "record_live_mpd", return_value=outcome) as capture,
                patch.object(downloader, "_run_ffmpeg_direct", side_effect=lambda *a, **k: ffmpeg.append(a)),
                patch.object(downloader, "_run_ytdlp", side_effect=lambda *a, **k: ytdlp.append(a)),
                patch.object(downloader, "finalize_recording", side_effect=finalize),
            ):
                result = downloader.download_live(
                    "example_creator",
                    manifest_url="https://cdn.example.test/live.mpd",
                    allow_profile_fallback=False,
                )

            self.assertEqual(capture.call_count, 1)
            self.assertEqual(ffmpeg, [])
            self.assertEqual(ytdlp, [])
            self.assertTrue(result)
            self.assertEqual(Path(result).read_bytes(), b"validated final")
            self.assertFalse(segment_raw.exists())
            self.assertTrue(report_path.exists())

    def test_unsupported_segment_manifest_uses_existing_direct_recorder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw_paths = []

            def direct_command(_manifest, output_path, *_args, **_kwargs):
                raw_paths.append(Path(output_path))
                return ["ffmpeg", str(output_path)]

            def run_direct(command, *_args, **_kwargs):
                Path(command[-1]).write_bytes(b"legacy direct capture")
                return True

            def finalize(_source, destination):
                output = Path(destination)
                output.write_bytes(b"legacy final")
                return output

            with (
                patch.object(downloader, "DOWNLOAD_DIR", root),
                patch.object(downloader, "ensure_directories"),
                patch.object(downloader, "_save_manifest_snapshot"),
                patch.object(
                    downloader,
                    "record_live_mpd",
                    return_value=SimpleNamespace(
                        supported=False, started=False, path=None, report_path=None,
                        work_dir=None, reason="unsupported_template",
                    ),
                ),
                patch.object(downloader, "_select_manifest_streams", return_value=(None, None)),
                patch.object(downloader, "_ffmpeg_direct_command", side_effect=direct_command),
                patch.object(downloader, "_run_ffmpeg_direct", side_effect=run_direct),
                patch.object(downloader, "finalize_recording", side_effect=finalize),
            ):
                result = downloader.download_live(
                    "example_creator",
                    manifest_url="https://cdn.example.test/live.mpd",
                    allow_profile_fallback=False,
                )

            self.assertEqual(len(raw_paths), 1)
            self.assertTrue(result)
            self.assertEqual(Path(result).read_bytes(), b"legacy final")


if __name__ == "__main__":
    unittest.main()
