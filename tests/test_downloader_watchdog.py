import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.downloader as downloader


class _CompletingProcess:
    def __init__(self):
        self.poll_count = 0
        self.returncode = None
        self.terminated = False

    def poll(self):
        self.poll_count += 1
        if self.poll_count >= 4:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class RecorderWatchdogTests(unittest.TestCase):
    def test_advancing_media_time_prevents_kill_without_file_growth(self):
        process = _CompletingProcess()
        media_times = iter([100, 200, 300])

        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "ffmpeg-progress.txt"
            with (
                patch.object(downloader.subprocess, "Popen", return_value=process),
                patch.object(downloader, "_media_progress_snapshot", return_value=(100, 1.0)),
                patch.object(downloader, "_read_ffmpeg_media_time_us", side_effect=lambda *_: next(media_times)),
                patch.object(downloader, "_write_progress_report"),
                patch.object(downloader, "YTDLP_STALL_TIMEOUT_SECONDS", 0.5),
                patch.object(downloader, "YTDLP_STALL_CHECK_SECONDS", 1),
            ):
                completed = downloader._run_recorder_process(
                    ["fake-recorder"],
                    watch_dir=Path(directory),
                    watch_prefix="live_",
                    ffmpeg_progress_path=progress_file,
                )

        self.assertTrue(completed)
        self.assertFalse(process.terminated)

    def test_timestamp_reset_rebases_progress_clock(self):
        process = _CompletingProcess()
        media_times = iter([100, 50, 60, 70])

        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "ffmpeg-progress.txt"
            with (
                patch.object(downloader.subprocess, "Popen", return_value=process),
                patch.object(downloader, "_media_progress_snapshot", return_value=(100, 1.0)),
                patch.object(downloader, "_read_ffmpeg_media_time_us", side_effect=lambda *_: next(media_times)),
                patch.object(downloader, "_write_progress_report"),
                patch.object(downloader, "YTDLP_STALL_TIMEOUT_SECONDS", 0.5),
                patch.object(downloader, "YTDLP_STALL_CHECK_SECONDS", 1),
            ):
                completed = downloader._run_recorder_process(
                    ["fake-recorder"],
                    watch_dir=Path(directory),
                    watch_prefix="live_",
                    ffmpeg_progress_path=progress_file,
                )

        self.assertTrue(completed)
        self.assertFalse(process.terminated)

    def test_stalled_ffmpeg_media_time_does_not_kill_while_file_grows(self):
        process = _CompletingProcess()
        snapshots = iter([(100, 1.0), (200, 2.0), (300, 3.0)])

        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "ffmpeg-progress.txt"
            with (
                patch.object(downloader.subprocess, "Popen", return_value=process),
                patch.object(downloader, "_media_progress_snapshot", side_effect=lambda *_: next(snapshots)),
                patch.object(downloader, "_read_ffmpeg_media_time_us", return_value=100),
                patch.object(downloader, "_write_progress_report"),
                patch.object(downloader.log, "warning") as warning,
                patch.object(downloader, "YTDLP_STALL_TIMEOUT_SECONDS", 0.5),
                patch.object(downloader, "YTDLP_STALL_CHECK_SECONDS", 1),
            ):
                completed = downloader._run_recorder_process(
                    ["fake-recorder"],
                    watch_dir=Path(directory),
                    watch_prefix="live_",
                    ffmpeg_progress_path=progress_file,
                )

        self.assertTrue(completed)
        self.assertFalse(process.terminated)
        self.assertTrue(any("arquivo continua crescendo" in str(call) for call in warning.call_args_list))

    def test_file_growth_keeps_capture_alive_before_media_time_is_reported(self):
        process = _CompletingProcess()
        snapshots = iter([(100, 1.0), (200, 2.0), (300, 3.0)])

        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "ffmpeg-progress.txt"
            with (
                patch.object(downloader.subprocess, "Popen", return_value=process),
                patch.object(downloader, "_media_progress_snapshot", side_effect=lambda *_: next(snapshots)),
                patch.object(downloader, "_read_ffmpeg_media_time_us", return_value=None),
                patch.object(downloader, "_write_progress_report"),
                patch.object(downloader, "YTDLP_STALL_TIMEOUT_SECONDS", 0.5),
                patch.object(downloader, "YTDLP_STALL_CHECK_SECONDS", 1),
            ):
                completed = downloader._run_recorder_process(
                    ["fake-recorder"],
                    watch_dir=Path(directory),
                    watch_prefix="live_",
                    ffmpeg_progress_path=progress_file,
                )

        self.assertTrue(completed)
        self.assertFalse(process.terminated)
        self.assertEqual(process.returncode, 0)

    def test_watchdog_still_stops_when_timestamp_and_file_both_stall(self):
        process = _CompletingProcess()

        with tempfile.TemporaryDirectory() as directory:
            progress_file = Path(directory) / "ffmpeg-progress.txt"
            with (
                patch.object(downloader.subprocess, "Popen", return_value=process),
                patch.object(downloader, "_media_progress_snapshot", return_value=(100, 1.0)),
                patch.object(downloader, "_read_ffmpeg_media_time_us", return_value=100),
                patch.object(downloader, "_write_progress_report"),
                patch.object(downloader, "YTDLP_STALL_TIMEOUT_SECONDS", 0.5),
                patch.object(downloader, "YTDLP_STALL_CHECK_SECONDS", 1),
            ):
                completed = downloader._run_recorder_process(
                    ["fake-recorder"],
                    watch_dir=Path(directory),
                    watch_prefix="live_",
                    ffmpeg_progress_path=progress_file,
                )

        self.assertFalse(completed)
        self.assertTrue(process.terminated)


if __name__ == "__main__":
    unittest.main()
