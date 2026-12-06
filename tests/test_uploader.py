import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.uploader as uploader
from live_archive.recording_retention import upload_is_confirmed


class UploadVerificationTests(unittest.TestCase):
    def test_diagnostics_are_local_by_default(self):
        with patch.dict(uploader.os.environ, {"UPLOAD_DIAGNOSTICS": ""}), patch.object(
            uploader, "related_diagnostic_files"
        ) as discover:
            self.assertEqual(uploader.upload_diagnostic_files("recording.mkv"), 0)
        discover.assert_not_called()

    def test_local_change_after_remote_verification_blocks_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "recording.mkv"
            source.write_bytes(b"original")
            with patch.object(uploader, "_remote_file_matches", return_value=True), patch.object(
                uploader, "upload_diagnostic_files", side_effect=lambda _: source.write_bytes(b"replacement")
            ), patch.object(uploader, "mark_upload_confirmed") as mark:
                self.assertFalse(uploader.upload_to_drive(str(source)))
            mark.assert_not_called()

    @unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
    def test_local_rclone_verifies_upload_and_preserves_conflicts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "recording.mkv"
            destination = root / "archive"
            destination.mkdir()
            config = root / "rclone.conf"
            config.touch()
            source.write_bytes(b"first version")
            with patch.object(uploader, "RCLONE_CONFIG_FILE", config), patch.object(
                uploader, "_drive_destination", return_value=str(destination)
            ):
                self.assertTrue(uploader.upload_to_drive(str(source)))
                self.assertTrue(upload_is_confirmed(source))
                source.write_bytes(b"replacement version")
                self.assertFalse(uploader.upload_to_drive(str(source)))
                self.assertFalse(upload_is_confirmed(source))
            self.assertEqual((destination / source.name).read_bytes(), b"first version")
            self.assertEqual(source.read_bytes(), b"replacement version")

    def test_unverified_copy_never_gets_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recording.mkv"
            path.write_bytes(b"media")
            with patch.object(uploader, "_remote_file_matches", return_value=False), patch.object(
                uploader, "_rclone_copy", return_value=True
            ) as copy, patch.object(uploader, "mark_upload_confirmed") as mark:
                self.assertFalse(uploader.upload_to_drive(str(path)))
            self.assertTrue(copy.call_args.kwargs["immutable"])
            mark.assert_not_called()
            self.assertTrue(path.exists())
