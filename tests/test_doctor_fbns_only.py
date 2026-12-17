import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from live_archive import config, doctor


class DoctorFbnsOnlyTests(unittest.TestCase):
    def test_absent_heartbeat_is_failure_without_polling(self):
        with patch.object(config, "FBNS_ONLY", True), patch.object(
            doctor.os, "name", "posix"
        ), patch.object(doctor.os.path, "exists", return_value=False), patch.object(
            doctor, "_fail"
        ) as fail:
            self.assertFalse(doctor._check_ipc_socket())
        self.assertIn("heartbeat FBNS ausente", fail.call_args.args[0])

    def test_account_check_requires_exactly_one_persistent_notification_session(self):
        with TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.json"
            capture.write_text("{}")
            session = Path(directory) / "notification.json"
            session.write_text("{}", encoding="utf-8")
            account = SimpleNamespace(
                label="observer",
                role="notification_only",
                session_file=session,
            )
            with patch.object(doctor, "FBNS_ONLY", True), patch.object(
                doctor, "load_instagram_accounts", return_value=[account, SimpleNamespace(role="capture", session_file=capture)]
            ), patch.object(doctor, "_ok") as ok:
                self.assertTrue(doctor._check_accounts())
            self.assertIn("notificacoes", ok.call_args.args[0])

    def test_notification_account_is_not_a_polling_capture_account(self):
        account = SimpleNamespace(
            label="observer",
            role="notification_only",
            is_capture_account=lambda: False,
            is_usable=lambda: True,
        )
        with patch.object(doctor, "FBNS_ONLY", False), patch.object(
            doctor, "load_instagram_accounts", return_value=[account]
        ), patch.object(doctor, "_fail") as fail:
            self.assertFalse(doctor._check_accounts())
        self.assertIn("nao fazem polling", fail.call_args.args[0])

    def test_capture_profile_failure_affects_doctor_exit_status(self):
        with patch("sys.argv", ["doctor"]), patch.object(doctor, "ensure_directories"), patch.object(
            doctor, "_check_capture_profile", return_value=False
        ), patch.object(doctor, "validate_configuration", return_value=[]), patch.object(
            doctor, "_check_accounts", return_value=True
        ), patch.object(doctor, "_check_binary", return_value=True), patch.object(
            doctor, "_check_redis", return_value=True
        ), patch.object(doctor, "_check_celery_workers", return_value=True), patch.object(
            doctor, "_check_ipc_socket", return_value=True
        ), patch.object(doctor, "_check_pending_recordings"), patch.object(
            doctor.shutil, "which", return_value="/usr/bin/yt-dlp"
        ), redirect_stdout(StringIO()):
            result = doctor.main()
        self.assertEqual(result, 1)
