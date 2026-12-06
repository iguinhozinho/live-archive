from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.downloader as downloader
from live_archive.redaction import SensitiveDataFilter, sanitize_sensitive_text


SIGNED_MANIFEST = (
    "https://scontent-ord5-2.cdninstagram.com/hvideo/live-dash/dash-hd/"
    "18014327216719406.mpd?oh=signature-secret&oe=expiry-secret"
)


class SensitiveTextRedactionTests(unittest.TestCase):
    def test_signed_manifest_hides_path_and_query(self):
        sanitized = sanitize_sensitive_text(f"ffmpeg -i {SIGNED_MANIFEST}")

        self.assertIn("https://scontent-ord5-2.cdninstagram.com/redacted-media-url", sanitized)
        self.assertEqual(sanitize_sensitive_text(sanitized), sanitized)
        self.assertNotIn("18014327216719406", sanitized)
        self.assertNotIn("signature-secret", sanitized)
        self.assertNotIn("expiry-secret", sanitized)

    def test_generic_url_drops_credentials_and_query(self):
        sanitized = sanitize_sensitive_text(
            "https://alice:password@example.test/archive?access_token=secret-value"
        )

        self.assertEqual(sanitized, "https://example.test/archive")
        self.assertNotIn("alice", sanitized)
        self.assertNotIn("secret-value", sanitized)

    def test_telegram_bot_token_in_url_path_is_redacted(self):
        bot_url = "https://api.telegram.org/bot123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA/sendMessage"
        sanitized = sanitize_sensitive_text(bot_url)

        self.assertEqual(sanitized, "https://api.telegram.org/bot-redacted/sendMessage")
        self.assertNotIn("AAAAAAAA", sanitized)

    def test_sensitive_key_values_are_redacted_outside_urls(self):
        sanitized = sanitize_sensitive_text(
            "Cookie: sessionid=private-session; access_token: bearer-secret password=hunter2 "
            "TELEGRAM_BOT_TOKEN=telegram-secret IG_SESSION_ID=instagram-secret"
        )

        for secret in (
            "private-session", "bearer-secret", "hunter2", "telegram-secret", "instagram-secret"
        ):
            self.assertNotIn(secret, sanitized)
        self.assertIn("sessionid=<redacted>", sanitized)

    def test_logging_filter_redacts_formatted_message_and_traceback(self):
        try:
            raise RuntimeError(f"capture failed for {SIGNED_MANIFEST}")
        except RuntimeError as exc:
            record = logging.LogRecord(
                "test", logging.ERROR, __file__, 1, "Task failed: %s", (SIGNED_MANIFEST,), None
            )
            record.exc_info = (type(exc), exc, exc.__traceback__)

        SensitiveDataFilter().filter(record)
        rendered = logging.Formatter().format(record)
        self.assertNotIn("signature-secret", rendered)
        self.assertNotIn("18014327216719406", rendered)
        self.assertIn("redacted-media-url", rendered)

    def test_recorder_command_and_progress_report_never_persist_signed_url(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            log_path = root / "capture.ffmpeg.log"
            progress_path = root / "capture.progress.json"

            class FinishedProcess:
                returncode = 0

                @staticmethod
                def poll():
                    return 0

            with patch.object(downloader.subprocess, "Popen", return_value=FinishedProcess()):
                self.assertTrue(
                    downloader._run_recorder_process(
                        ["ffmpeg", "-i", SIGNED_MANIFEST],
                        debug_log_path=log_path,
                        progress_path=progress_path,
                    )
                )

            persisted = log_path.read_text(encoding="utf-8")
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            persisted += json.dumps(progress)
            self.assertNotIn("signature-secret", persisted)
            self.assertNotIn("18014327216719406", persisted)
            self.assertIn("redacted-media-url", persisted)

            with log_path.open("a", encoding="utf-8") as capture_log:
                capture_log.write(f"FFmpeg diagnostic: {SIGNED_MANIFEST}\n")
            downloader._log_file_tail("test capture log", log_path)
            self.assertNotIn("signature-secret", log_path.read_text(encoding="utf-8"))
            self.assertNotIn("18014327216719406", log_path.read_text(encoding="utf-8"))


class RecorderLogOutputTests(unittest.TestCase):
    def test_operational_summary_skips_ffmpeg_progress_and_keeps_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            log_path = Path(temp_dir) / "capture.ffmpeg.log"
            log_path.write_text(
                "frame=25213 fps=854 q=-1.0 size=49664KiB time=00:14:04.32 bitrate=481.9kbits/s\n"
                "[https @ 0x123] HTTP error 403 Forbidden\n"
                "[matroska @ 0x456] Warning: non-monotonically increasing DTS\n"
                "video:123KiB audio:45KiB subtitle:0KiB\n",
                encoding="utf-8",
            )

            with patch.object(downloader.log, "warning") as warning, patch.object(downloader.log, "info"):
                downloader._log_file_tail("ffmpeg direto log", log_path)

        summary = " ".join(str(arg) for call in warning.call_args_list for arg in call.args)
        self.assertIn("HTTP error 403 Forbidden", summary)
        self.assertIn("non-monotonically increasing DTS", summary)
        self.assertIn("capture.ffmpeg.log", summary)
        self.assertNotIn("frame=", summary)
        self.assertNotIn("bitrate=", summary)
        self.assertNotIn("video:123KiB", summary)

    def test_secondary_recorder_command_is_redacted_before_writing_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            log_path = root / "capture.secondary-ffmpeg.log"
            output_path = root / "capture.mkv"

            with patch.object(
                downloader,
                "_ffmpeg_direct_command",
                return_value=["ffmpeg", "-i", SIGNED_MANIFEST, str(output_path)],
            ), patch.object(downloader.subprocess, "Popen", return_value=object()):
                process = downloader._start_secondary_ffmpeg_recorder(
                    SIGNED_MANIFEST, output_path, log_path
                )

            self.assertIsNotNone(process)
            persisted = log_path.read_text(encoding="utf-8")
            self.assertIn("redacted-media-url", persisted)
            self.assertNotIn("18014327216719406", persisted)
            self.assertNotIn("signature-secret", persisted)


if __name__ == "__main__":
    unittest.main()
