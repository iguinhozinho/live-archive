import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.uploader as uploader
from live_archive.recording_retention import upload_is_confirmed


class CaptureArchiveTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("RUN_CAPTURE_ARCHIVE_TEST") == "1", "opt-in media integration test")
    def test_synthetic_capture_reaches_verified_archive(self):
        self.assertIsNotNone(shutil.which("rclone"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            archive = root / "archive"
            archive.mkdir()
            config = root / "rclone.conf"
            config.touch()
            subprocess.run(
                [sys.executable, "-m", "live_archive.capture_drill", "--keep-output"],
                env={**os.environ, "DOWNLOAD_DIR": str(downloads)},
                check=True,
                timeout=120,
            )
            recordings = [
                path for path in downloads.glob("capture_drill_live_*.mkv")
                if ".raw." not in path.name
            ]
            self.assertEqual(len(recordings), 1)
            recording = recordings[0]
            with patch.object(uploader, "RCLONE_CONFIG_FILE", config), patch.object(
                uploader, "_drive_destination", return_value=str(archive)
            ), patch.dict(os.environ, {"UPLOAD_DIAGNOSTICS": "false"}):
                self.assertTrue(uploader.upload_to_drive(str(recording)))
            self.assertTrue(upload_is_confirmed(recording))
            self.assertEqual(recording.read_bytes(), (archive / recording.name).read_bytes())
