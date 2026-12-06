import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live_archive.recording_retention import _is_final_recording
from live_archive.recording_retention import mark_upload_confirmed, upload_is_confirmed, upload_metadata_path


class UploadReceiptTests(unittest.TestCase):
    def test_failed_receipt_replace_preserves_previous_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recording.mkv"
            path.write_bytes(b"original")
            receipt = mark_upload_confirmed(path, "test:archive")
            previous = receipt.read_bytes()
            with patch.object(Path, "replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    mark_upload_confirmed(path, "test:other")
            self.assertEqual(receipt.read_bytes(), previous)
            self.assertEqual(list(path.parent.glob(".upload-*")), [])

    def test_symlinks_are_not_retention_candidates(self):
        with patch.object(Path, "is_symlink", return_value=True), patch.object(
            Path, "is_file", return_value=True
        ):
            self.assertFalse(_is_final_recording(Path("linked.mkv")))

    def test_replaced_recording_requires_new_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recording.mkv"
            path.write_bytes(b"original")
            mark_upload_confirmed(path, "test:archive")
            self.assertTrue(upload_is_confirmed(path))
            path.write_bytes(b"replacement")
            self.assertFalse(upload_is_confirmed(path))

    def test_legacy_receipt_is_not_enough(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recording.mkv"
            path.write_bytes(b"original")
            upload_metadata_path(path).write_text('{"version":1,"verified":true}', encoding="utf-8")
            self.assertFalse(upload_is_confirmed(path))
