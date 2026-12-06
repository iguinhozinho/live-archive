import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

import live_archive.recovery as recovery


class RecoveryUploadTests(unittest.TestCase):
    def test_scan_probes_each_final_recording_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("valid.mkv", "broken.mkv", "capture.raw.mkv"):
                (root / name).touch()
            with patch.object(recovery, "DOWNLOAD_DIR", root), patch.object(
                recovery, "ensure_directories"
            ), patch.object(recovery, "upload_is_confirmed", return_value=False), patch.object(
                recovery, "is_valid_media_file", side_effect=lambda path: path.name == "valid.mkv"
            ) as probe:
                pending, invalid = recovery.scan_recordings()
            self.assertEqual(pending, [root / "valid.mkv"])
            self.assertEqual(invalid, [root / "broken.mkv"])
            self.assertCountEqual(probe.call_args_list, [call(pending[0]), call(invalid[0])])

    def test_pending_scan_does_not_probe_symlinks(self):
        link = Path("linked.mkv")
        with patch.object(recovery, "ensure_directories"), patch.object(
            Path, "exists", return_value=True
        ), patch.object(Path, "iterdir", return_value=[link]), patch.object(
            Path, "is_symlink", return_value=True
        ), patch.object(recovery, "is_valid_media_file") as probe:
            self.assertEqual(recovery.iter_pending_recordings(), [])
        probe.assert_not_called()

    def test_dry_run_does_not_upload(self):
        with patch.object(
            recovery, "scan_recordings", return_value=([Path("a.mkv")], [Path("broken.mkv")])
        ), patch.object(
            recovery, "_upload_recordings"
        ) as upload, patch("builtins.print") as output:
            self.assertEqual(recovery.main(["--dry-run"]), 0)
        upload.assert_not_called()
        self.assertEqual(output.call_args_list[0], call("a.mkv"))
        self.assertIn(call("broken.mkv"), output.call_args_list)

    def test_cli_reports_partial_failure(self):
        with patch.object(
            recovery, "iter_pending_recordings", return_value=[Path("a.mkv"), Path("b.mkv")]
        ), patch.object(recovery, "_upload_recordings", return_value=1), patch(
            "builtins.print"
        ) as output:
            self.assertEqual(recovery.main([]), 1)
        output.assert_called_once_with("Uploads pendentes enviados: 1/2")

    def test_upload_error_does_not_stop_remaining_recordings(self):
        files = [Path("first.mkv"), Path("second.mkv")]
        with patch.object(recovery, "iter_pending_recordings", return_value=files), patch.object(
            recovery, "upload_to_drive", side_effect=[TimeoutError("sensitive detail"), True]
        ) as upload, patch.object(recovery, "notify_upload_failed") as failed, patch.object(
            recovery, "notify_upload_succeeded"
        ) as succeeded, self.assertLogs("recovery", level="ERROR") as logs:
            self.assertEqual(recovery.upload_pending_recordings(notify=True), 1)

        self.assertEqual(upload.call_args_list, [call(str(path)) for path in files])
        failed.assert_called_once_with("first")
        succeeded.assert_called_once_with("second")
        self.assertNotIn("sensitive detail", "\n".join(logs.output))
